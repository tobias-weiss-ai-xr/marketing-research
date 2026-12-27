#!/usr/bin/env python3
"""Bulk-fetch papers from OpenAlex, one request per category (config-driven).

Categories and search terms come from config/taxonomy.yaml (openalex_queries).
Uses OpenAlex cursor pagination with a precise `title_and_abstract.search`
filter (AND semantics) and relevance sorting.

Usage:
    python3 scripts/fetch/fetch_openalex_bulk.py --per-category 100 --months 36
"""

import argparse
import hashlib
import pickle
import re
import time
from datetime import datetime, timedelta, timezone, date
from pathlib import Path
import sys

import requests
import hashlib
import os
import pickle

import yaml
try:
    from yaml import CSafeLoader as _LOADER
except ImportError:
    _LOADER = yaml.SafeLoader


class RateLimitExhausted(Exception):
    """Raised when OpenAlex returns 429 with an exhausted onetime budget
    (reset is far in the future), so retrying within this run is futile."""
    pass


def _budget_exhausted(resp):
    """True if a 429 indicates the rate-limit budget is spent (reset far away)."""
    if getattr(resp, "status_code", None) != 429:
        return False
    try:
        remaining = int(resp.headers.get("x-ratelimit-remaining", "1"))
    except (TypeError, ValueError):
        remaining = 1
    if remaining <= 0:
        return True
    try:
        ra = int(resp.headers.get("retry-after", "0"))
    except (TypeError, ValueError):
        ra = 0
    # Reset > 60s away ⇒ the onetime budget is spent for this window.
    return ra >= 60

# Cache configuration
CACHE_DIR = Path.home() / ".cache" / "research-runner" / "openalex"
CACHE_TTL = 86400  # 24 hours

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import research_config

OPENALEX_API = "https://api.openalex.org/works"

ARXIV_ID_PATTERN = re.compile(r"(\d{4}\.\d{4,5})(v\d+)?")

def load_category_terms(cfg):
    """Load (category, search term) pairs from config/taxonomy.yaml."""
    terms = []
    for item in cfg.get("openalex_queries", []):
        terms.append((item.get("category", "method"), item.get("query", "")))
    if not terms:
        short = cfg.get("topic", {}).get("short", "research")
        terms = [("method", short)]
    return terms


def load_subcat_keywords(cfg):
    """Subcategory keyword rules from config (via research_config).

    Returns a list of (subcat_id, [keywords]).  Falls back to an empty
    list; the caller then uses the heuristic classify_subcategory.
    """
    return research_config.get_subcategory_keywords(cfg)


# ── Dedup cache ────────────────────────────────────────────────────────
_DEDUP_DIR = Path(os.path.expanduser(os.environ.get("XDG_CACHE_HOME", "~/.cache"))) / "research-runner/dedup"


def _cache_path(yaml_path):
    """Return pickle cache path keyed to yaml_path + mtime + size."""
    st = yaml_path.stat()
    h = f"{yaml_path}_{st.st_mtime:.0f}_{st.st_size}"
    return _DEDUP_DIR / f"{hashlib.md5(h.encode()).hexdigest()}.pkl"


def load_existing_papers(yaml_path):
    """Load existing papers and build lookup structures.

    Uses a pickle cache keyed to papers.yaml mtime+size so that
    subsequent runs on unchanged files skip the YAML parse entirely.
    """
    if not yaml_path.exists():
        return {}, []
    cp = _cache_path(yaml_path)
    if cp.exists():
        with open(cp, "rb") as f:
            return pickle.load(f)
    # Cold path: parse YAML + build dedup structures
    with open(yaml_path, "r", encoding="utf-8") as f:
        data = yaml.load(f, Loader=_LOADER) or {}
    papers = data.get("papers", [])
    by_id = {}
    titles_lower = []
    for p in papers:
        url = p.get("url", "")
        match = ARXIV_ID_PATTERN.search(url)
        if match:
            by_id[match.group(1)] = p
        else:
            by_id.setdefault(url, p)
        titles_lower.append((p.get("title") or "").lower().strip())
    # Cache for next run
    _DEDUP_DIR.mkdir(parents=True, exist_ok=True)
    with open(cp, "wb") as f:
        pickle.dump((by_id, titles_lower), f, protocol=pickle.HIGHEST_PROTOCOL)
    return by_id, titles_lower


def classify_subcategory(title, abstract, keywords_rules=None):
    """Assign a subcategory using config keyword rules against title + abstract.

    keywords_rules: list of (subcat_id, [keywords]) from config. If not
    provided, returns the first configured subcategory as a safe default.
    """
    if keywords_rules:
        text = f"{title} {abstract}".lower()
        for subcat, keywords in keywords_rules:
            if any(k.lower() in text for k in keywords):
                return subcat
        # Fall back to first configured subcategory
        return keywords_rules[0][0] if keywords_rules else ""
    # No keyword rules configured: fall back to the first declared
    # subcategory id.  Never return "" here — validate_papers rejects
    # empty subcategories (2026-12-18/21 incidents).
    subs = research_config.get_subcategories(research_config.load_config())
    if subs:
        return subs[0]["id"] if isinstance(subs[0], dict) else subs[0]
    return ""


def sanitize_date(date_str):
    """Normalize a date to YYYY-MM, clamping future dates to today."""
    if not date_str:
        return ""
    y = date_str[:4]
    m = date_str[5:7] if len(date_str) >= 7 else "01"
    if not y.isdigit() or not m.isdigit():
        return ""
    now = datetime.now(timezone.utc)
    if (int(y), int(m)) > (now.year, now.month):
        return now.strftime("%Y-%m")
    return f"{y}-{m}"


def date_filter(months):
    cutoff = datetime.now(timezone.utc) - timedelta(days=months * 30)
    return cutoff.strftime("%Y-%m-%d")


def reconstruct_abstract(inverted):
    if not inverted:
        return ""
    pos = {}
    for word, positions in inverted.items():
        for p in positions:
            pos[p] = word
    return " ".join(pos[i] for i in sorted(pos))


def get_cache_key(query, params):
    """Generate cache key for a query."""
    key_str = f"{query}:{params.get('filter', '')}:{params.get('per-page', '')}"
    return hashlib.md5(key_str.encode()).hexdigest()

def get_cached(query, params):
    """Get cached response if valid."""
    cache_file = CACHE_DIR / f"{get_cache_key(query, params)}.pkl"
    if cache_file.exists():
        mtime = cache_file.stat().st_mtime
        if time.time() - mtime < CACHE_TTL:
            try:
                with open(cache_file, 'rb') as f:
                    return pickle.load(f)
            except Exception:
                pass
    return None

def cache_response(query, params, data):
    """Cache API response."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE_DIR / f"{get_cache_key(query, params)}.pkl"
    with open(cache_file, 'wb') as f:
        pickle.dump(data, f)


def norm_arxiv_url(url):
    """Canonicalize an arXiv URL to https://arxiv.org/abs/<id> (pdf/ -> abs/,
    strip version suffix). Non-arXiv URLs are returned unchanged."""
    if not url:
        return url
    m = re.search(r"arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5}(?:v\d+)?)", url, re.IGNORECASE)
    if m:
        return f"https://arxiv.org/abs/{m.group(1)}"
    m2 = re.match(r"https?://doi\.org/10\.48550/arxiv\.(\d{4}\.\d{4,5})", url, re.IGNORECASE)
    if m2:
        return f"https://arxiv.org/abs/{m2.group(1)}"
    return url


def fetch_category(terms, months, per_category, sleep, subcat_keywords=None, mailto=None, use_cache=True):
    """Cursor-paginated, relevance-sorted fetch for one category."""
    import requests
    session = requests.Session()
    session.headers.update({"User-Agent": "research-runner/1.0"})
    
    # Try cache first
    search_filter = f"title_and_abstract.search:{terms}"
    cache_params = {
        "filter": f"from_publication_date:{date_filter(months)},{search_filter}",
        "per-page": 200,
        "mailto": mailto or "research@tobias-weiss-ai-xr.de",
        "cursor": "*"
    }
    
    if use_cache:
        cached = get_cached(search_filter, cache_params)
        if cached:
            print(f"  Using cached response", flush=True)
            results = cached.get("results", [])
            cursor = cached.get("meta", {}).get("next_cursor")
            # Process cached results
            entries = []
            for work in results[:per_category]:
                title = work.get("title") or ""
                if not title:
                    continue
                url = ""
                for loc in work.get("locations", []):
                    src = (loc.get("source") or {}).get("id", "")
                    lurl = loc.get("landing_page_url") or ""
                    if "arxiv" in src or "arxiv" in lurl:
                        url = lurl.replace("http://", "https://").replace("https://arxiv.org/abs/", "https://arxiv.org/abs/")
                        url = re.sub(r"(arxiv\.org/abs/\d{4}\.\d{4,5})v\d+", r"\1", url)
                        break
                if not url:
                    primary = work.get("primary_location") or {}
                    url = (primary.get("landing_page_url") or "").replace("http://", "https://")
                if not url:
                    url = work.get("doi") or ""
                if not url:
                    continue
                mdoi = re.match(r"https?://doi\.org/10\.48550/arxiv\.(\d{4}\.\d{4,5})", url)
                if mdoi:
                    url = "https://arxiv.org/abs/" + mdoi.group(1)
                date = sanitize_date(work.get("publication_date") or "")
                if not date:
                    date = sanitize_date(str(work.get("publication_year") or ""))
                abstract = reconstruct_abstract(work.get("abstract_inverted_index"))
                entries.append({
                    "title": title,
                    "date": date,
                    "url": norm_arxiv_url(url),
                    "category": None,
                    "subcategory": classify_subcategory(title, abstract, subcat_keywords),
                    "authors": [a.get("author", {}).get("display_name", "") for a in work.get("authorships", [])][:3],
                    "abstract": abstract,
                    "venue": ((work.get("primary_location") or {}).get("source") or {}).get("display_name") or "",
                })
            # Check if we need to continue pagination
            while len(entries) < per_category and cursor:
                params = {
                    "filter": f"from_publication_date:{date_filter(months)},{search_filter}",
                    "per-page": 200,
                    "mailto": mailto or "research@tobias-weiss-ai-xr.de",
                    "cursor": cursor,
                }
                data = None
                rate_limited = False
                for attempt in range(4):
                    try:
                        resp = session.get(OPENALEX_API, params=params, timeout=30)
                        if resp.status_code == 429:
                            if _budget_exhausted(resp):
                                raise RateLimitExhausted(
                                    f"OpenAlex budget exhausted (reset in {resp.headers.get('retry-after','?')}s)")
                            rate_limited = True
                            wait = min(int(resp.headers.get('Retry-After', 5 * (attempt + 1))), 30)
                            print(f"    rate-limited (429), waiting {wait}s...", flush=True)
                            time.sleep(wait)
                            continue
                        resp.raise_for_status()
                        data = resp.json()
                        break
                    except RateLimitExhausted:
                        raise
                    except Exception as e:
                        print(f"  WARNING: {e}", flush=True)
                        break
                if not data:
                    if rate_limited:
                        raise RateLimitExhausted(
                            "OpenAlex persistently rate-limited after 4 attempts; aborting fetch. Run again after reset.")
                    break
                results = data.get("results", [])
                cursor = data.get("meta", {}).get("next_cursor")
                for work in results:
                    if len(entries) >= per_category:
                        break
                    title = work.get("title") or ""
                    if not title:
                        continue
                    url = ""
                    for loc in work.get("locations", []):
                        src = (loc.get("source") or {}).get("id", "")
                        lurl = loc.get("landing_page_url") or ""
                        if "arxiv" in src or "arxiv" in lurl:
                            url = lurl.replace("http://", "https://").replace("https://arxiv.org/abs/", "https://arxiv.org/abs/")
                            url = re.sub(r"(arxiv\.org/abs/\d{4}\.\d{4,5})v\d+", r"\1", url)
                            break
                    if not url:
                        primary = work.get("primary_location") or {}
                        url = (primary.get("landing_page_url") or "").replace("http://", "https://")
                    if not url:
                        url = work.get("doi") or ""
                    if not url:
                        continue
                    mdoi = re.match(r"https?://doi\.org/10\.48550/arxiv\.(\d{4}\.\d{4,5})", url)
                    if mdoi:
                        url = "https://arxiv.org/abs/" + mdoi.group(1)
                    date = sanitize_date(work.get("publication_date") or "")
                    if not date:
                        date = sanitize_date(str(work.get("publication_year") or ""))
                    abstract = reconstruct_abstract(work.get("abstract_inverted_index"))
                    entries.append({
                        "title": title,
                        "date": date,
                        "url": norm_arxiv_url(url),
                        "category": None,
                        "subcategory": classify_subcategory(title, abstract, subcat_keywords),
                        "authors": [a.get("author", {}).get("display_name", "") for a in work.get("authorships", [])][:3],
                        "abstract": abstract,
                        "venue": ((work.get("primary_location") or {}).get("source") or {}).get("display_name") or "",
                    })
            return entries[:per_category]
    
    entries = []
    cursor = "*"
    search_filter = f"title_and_abstract.search:{terms}"
    while len(entries) < per_category and cursor:
        params = {
            "filter": (
                f"from_publication_date:{date_filter(months)},"
                f"{search_filter}"
            ),
            "per-page": 200,
            "mailto": mailto or "research@tobias-weiss-ai-xr.de",
            "cursor": cursor,
        }
        data = None
        rate_limited = False
        for attempt in range(4):
            try:
                resp = session.get(OPENALEX_API, params=params, timeout=30)
                if resp.status_code == 429:
                    if _budget_exhausted(resp):
                        raise RateLimitExhausted(
                            f"OpenAlex budget exhausted (reset in {resp.headers.get('retry-after','?')}s)")
                    rate_limited = True
                    wait = min(int(resp.headers.get('Retry-After', 5 * (attempt + 1))), 30)
                    print(f"    rate-limited (429), waiting {wait}s...", flush=True)
                    time.sleep(wait)
                    continue
                resp.raise_for_status()
                data = resp.json()
                break
            except RateLimitExhausted:
                raise
            except Exception as e:
                print(f"  WARNING: {e}", flush=True)
                break
        if not data:
            if rate_limited:
                raise RateLimitExhausted(
                    "OpenAlex persistently rate-limited after 4 attempts; aborting fetch. Run again after reset.")
            break
        results = data.get("results", [])
        cursor = data.get("meta", {}).get("next_cursor")
        if not results:
            print(f"  Query '{terms}' has no results, skipping", flush=True)
            break
        for work in results:
            title = work.get("title") or ""
            if not title:
                continue
            url = ""
            for loc in work.get("locations", []):
                src = (loc.get("source") or {}).get("id", "")
                lurl = loc.get("landing_page_url") or ""
                if "arxiv" in src or "arxiv" in lurl:
                    url = lurl.replace("http://", "https://").replace("https://arxiv.org/abs/", "https://arxiv.org/abs/")
                    url = re.sub(r"(arxiv\.org/abs/\d{4}\.\d{4,5})v\d+", r"\1", url)
                    break
            if not url:
                primary = work.get("primary_location") or {}
                url = (primary.get("landing_page_url") or "").replace("http://", "https://")
            if not url:
                url = work.get("doi") or ""
            if not url:
                continue
            mdoi = re.match(r"https?://doi\.org/10\.48550/arxiv\.(\d{4}\.\d{4,5})", url)
            if mdoi:
                url = "https://arxiv.org/abs/" + mdoi.group(1)
            date = sanitize_date(work.get("publication_date") or "")
            if not date:
                date = sanitize_date(str(work.get("publication_year") or ""))
            abstract = reconstruct_abstract(work.get("abstract_inverted_index"))
            entries.append(
                {
                    "title": title,
                    "date": date,
                    "url": norm_arxiv_url(url),
                    "category": None,
                    "subcategory": classify_subcategory(title, abstract, subcat_keywords),
                    "authors": [a.get("author", {}).get("display_name", "") for a in work.get("authorships", [])][:3],
                    "abstract": abstract,
                    "venue": ((work.get("primary_location") or {}).get("source") or {}).get("display_name") or "",
                }
            )
        print(f"    page: {len(results)} results ({len(entries)} total)", flush=True)
        time.sleep(sleep)
    return entries


def _sanitize(value):
    """Convert a value to a YAML-safe basic type (str/int/float/bool/None/list/dict)."""
    if isinstance(value, dict):
        return {str(k): _sanitize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()[:10]
    return str(value)


def append_papers(yaml_path, new_papers):
    """Atomically append new papers and write the full file ONCE.

    Uses yaml.safe_dump (basic types only) and a temp-file + os.replace so a
    crash mid-write never leaves a corrupted/partial papers.yaml.  This is far
    faster than the old per-category full re-dump and avoids yaml.dump crashes
    on large corpora.
    """
    if yaml_path.exists():
        try:
            with open(yaml_path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
        except Exception as e:
            print(f"  WARNING: Could not read existing {yaml_path}: {e}", flush=True)
            data = {}
    else:
        data = {}
    papers = data.get("papers", [])
    for entry in new_papers:
        papers.append({k: _sanitize(v) for k, v in entry.items()})
    data["papers"] = papers
    tmp = yaml_path.with_suffix(yaml_path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
    os.replace(tmp, yaml_path)


def main():
    parser = argparse.ArgumentParser(description="Bulk-fetch papers from OpenAlex per category (config-driven)")
    parser.add_argument("--months", type=int, default=1)
    parser.add_argument("--full-history", action="store_true", help="Use --months 6 for initial fetch")
    parser.add_argument("--per-category", type=int, default=500)
    parser.add_argument("--sleep", type=float, default=1.5)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--categories", default=None, help="Comma-separated subset of category keys")
    parser.add_argument("--max-categories", type=int, default=0,
                        help="Cap the number of categories processed per run (0=unlimited, spread across taxonomy)")

    parser.add_argument("--local", action="store_true", help="Run locally without modifying remote repos")
    args = parser.parse_args()

    cfg = research_config.load_config()
    category_terms = load_category_terms(cfg)
    subcat_keywords = load_subcat_keywords(cfg)
    mailto = research_config.get_openalex_mailto(cfg)

    yaml_path = Path(__file__).resolve().parent.parent.parent / "papers.yaml"
    by_id, titles_lower = load_existing_papers(yaml_path)
    print(f"Loaded {len(by_id)} existing papers", flush=True)

    if args.categories:
        wanted = {c.strip() for c in args.categories.split(",") if c.strip()}
        terms_list = [(c, t) for c, t in category_terms if c in wanted]
    else:
        terms_list = category_terms

    # Fair budget distribution: if --max-categories is set, limit the number
    # of categories processed so each repo gets equal share of the budget.
    # We keep the taxonomy's natural order (primary topics first) for
    # reproducible, priority-ordered coverage.
    if args.max_categories and args.max_categories > 0:
        total_cats = len(terms_list)
        if total_cats > args.max_categories:
            terms_list = terms_list[:args.max_categories]
            print(f"FAIR MODE: limiting to {args.max_categories}/{total_cats} categories (primary topics first)", flush=True)
        else:
            print(f"FAIR MODE: {total_cats} categories (<= max of {args.max_categories})", flush=True)

    # Use 6 months if --full-history, otherwise use args.months
    months = max(args.months, 36) if args.full_history else args.months
    all_new = []
    budget_exhausted = False
    for cat, terms in terms_list:
        print(f"\n=== [{cat}] {terms} ===", flush=True)
        try:
            entries = fetch_category(terms, months, args.per_category, args.sleep, subcat_keywords, mailto)
        except RateLimitExhausted as e:
            print(f"\n⚠ {e} — aborting OpenAlex fetch (budget exhausted). Run again after reset.", flush=True)
            budget_exhausted = True
            break
        new = []
        for e in entries:
            m = ARXIV_ID_PATTERN.search(e["url"])
            key = m.group(1) if m else e["url"]
            if key and key in by_id:
                continue
            if any(e["url"] == x["url"] for x in new):
                continue
            t_lower = e["title"].lower().strip()
            if any(t_lower == t for t in titles_lower):
                continue
            e["category"] = cat
            new.append(e)
            by_id[key] = e
            titles_lower.append(t_lower)

        print(f"  {len(new)} new for {cat}", flush=True)
        all_new.extend(new)
        time.sleep(args.sleep * 2)

    if args.dry_run:
        print(f"\nDry-run: {len(all_new)} new papers would be saved ({len(by_id)} total)", flush=True)
    elif all_new:
        append_papers(yaml_path, all_new)
        print(f"\nSaved {len(all_new)} new papers ({len(by_id)} total)", flush=True)
    else:
        print(f"\nNo new papers to save ({len(by_id)} total)", flush=True)
    print("\nDone.", flush=True)


if __name__ == "__main__":
    main()
