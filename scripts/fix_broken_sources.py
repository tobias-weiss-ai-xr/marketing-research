#!/usr/bin/env python3
"""fix_broken_sources.py — CI auto-fix for definitively-dead source links.

Reads the verify-sources report (scripts/verify_sources.py), then for every
link classified as definitively dead (400/404/410/DNS):

  - ``url`` field of a paper:
      1. try recovery via title search (Crossref → arXiv → OpenAlex);
         a replacement is only accepted if the title matches and the new
         URL passes a live HTTP check,
      2. otherwise drop the paper entry (rule: every corpus entry must carry
         a verifiable URL — a dead landing page with no replacement is
         unverifiable and must not stay in the corpus).
  - ``code_url`` / ``project_url`` fields: clear the dead field, KEEP the
    paper (a dead repo link does not invalidate the paper).

Then:
  - regenerates pipeline outputs (validate → generate_readme →
    standard_stats → analysis/generate_reports; each run only if present),
  - updates the link-verification cache (replacements are cached as ``ok``),
  - commits and pushes everything as one commit marked ``[auto-fix]`` so the
    CI auto-fixer does not re-trigger itself.

Safety valves:
  - ``--max-drop-ratio`` (default 0.02): if more than this fraction of the
    corpus would be dropped, keep the entries and exit non-zero so a human
    reviews (protects against a mass outage being mistaken for dead links).
  - Recovery never invents papers: replacements come from authoritative
    bibliographic APIs and are title-matched before use.

Usage:
    python scripts/fix_broken_sources.py verify-sources.yaml --report verify-sources-report.json
    python scripts/fix_broken_sources.py verify-sources.yaml --dry-run
    python scripts/fix_broken_sources.py verify-sources.yaml --report ... --push --max-drop-ratio 0.05
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import verify_sources as vs  # noqa: E402  (same scripts/ dir)

MAILTO = "research-bot@tobias-weiss.org"  # Crossref/OpenAlex polite pool
TITLE_MATCH_RATIO = 0.87
YEAR_TOLERANCE = 1
AUTOFIX_MARKER = "[auto-fix]"


# ----------------------------------------------------------------- helpers
def norm_title(t: str) -> str:
    t = (t or "").lower()
    t = re.sub(r"[^a-z0-9\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def titles_match(a: str, b: str) -> bool:
    a, b = norm_title(a), norm_title(b)
    if not a or not b:
        return False
    if a == b:
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= TITLE_MATCH_RATIO


def year_of(item: dict | None) -> int | None:
    if not item:
        return None
    for k in ("date", "year", "published"):
        v = item.get(k)
        if v:
            m = re.search(r"(20\d{2}|19\d{2})", str(v))
            if m:
                return int(m.group(1))
    return None


def _get(url: str, timeout: int = 30):
    import requests

    return requests.get(url, timeout=timeout,
                        headers={"User-Agent": f"research-corpus-fixer/1.0 (mailto:{MAILTO})"})


# ------------------------------------------------------------- lookups
def crossref_lookup(title: str, year: int | None, timeout: int) -> str | None:
    try:
        from urllib.parse import quote
        r = _get("https://api.crossref.org/works?query.bibliographic="
                 + quote(title) + f"&rows=5&mailto={MAILTO}", timeout=timeout)
        items = r.json().get("message", {}).get("items", [])
    except Exception:
        return None
    for it in items:
        cr_titles = it.get("title") or []
        if not cr_titles:
            continue
        if not titles_match(title, cr_titles[0]):
            continue
        issued = it.get("issued", {}).get("date-parts", [[None]])[0][0]
        if year and issued and abs(int(issued) - year) > YEAR_TOLERANCE:
            continue
        doi = it.get("DOI")
        if doi:
            return f"https://doi.org/{doi}"
    return None


def arxiv_lookup(title: str, year: int | None, timeout: int) -> str | None:
    try:
        from urllib.parse import quote
        r = _get("http://export.arxiv.org/api/query?search_query=ti:%22"
                 + quote(title) + "%22&max_results=5", timeout=timeout)
        entries = re.findall(r"<entry>(.*?)</entry>", r.text, re.S)
    except Exception:
        return None
    for e in entries:
        m_title = re.search(r"<title>(.*?)</title>", e, re.S)
        m_id = re.search(r"<id>http://arxiv.org/abs/([^<]+)</id>", e)
        if not (m_title and m_id):
            continue
        cand = re.sub(r"\s+", " ", m_title.group(1)).strip()
        if not titles_match(title, cand):
            continue
        m_pub = re.search(r"<published>(\d{4})", e)
        if year and m_pub and abs(int(m_pub.group(1)) - year) > YEAR_TOLERANCE:
            continue
        aid = m_id.group(1)
        aid = re.sub(r"v\d+$", "", aid)
        return f"https://arxiv.org/abs/{aid}"
    return None


def openalex_lookup(title: str, year: int | None, timeout: int) -> str | None:
    try:
        from urllib.parse import quote
        r = _get("https://api.openalex.org/works?search=" + quote(title)
                 + f"&per-page=5&mailto={MAILTO}", timeout=timeout)
        results = r.json().get("results", [])
    except Exception:
        return None
    for it in results:
        if not titles_match(title, it.get("title") or it.get("display_name") or ""):
            continue
        pub_year = it.get("publication_year")
        if year and pub_year and abs(int(pub_year) - year) > YEAR_TOLERANCE:
            continue
        landing = ((it.get("primary_location") or {}).get("landing_page_url") or "")
        doi = it.get("doi") or ""
        if landing.startswith("https://doi.org/"):
            return landing
        if doi.startswith("https://doi.org/"):
            return doi
        if landing.startswith("http"):
            return landing
    return None


def recover_url(title: str, year: int | None, timeout: int, ua: str) -> str | None:
    """Find a live replacement URL for a paper via bibliographic APIs."""
    for fn in (crossref_lookup, arxiv_lookup, openalex_lookup):
        cand = fn(title, year, timeout)
        if not cand:
            continue
        check = vs.http_check(cand, timeout, ua)
        if check["kind"] == "ok":
            return cand
    return None


# ----------------------------------------------------------------- git ops
def git(repo: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True,
                          text=True, check=check)


def push_with_retry(repo: str, branch: str | None = None, attempts: int = 3) -> bool:
    """Push HEAD to origin; with ``branch``, publish to that branch name.

    Single-writer main: CI auto-fixes push to a ``ci/autofix`` branch (never
    main); the nightly research-runner lands it via _land_autofix. That branch
    is a one-slot queue for the latest fix on top of current main, so it is
    replaced under a lease (force-with-lease) — a stale queue left behind by
    an unlanded earlier run used to reject every push as non-fast-forward.
    """
    base = ("origin/main" if git(repo, "rev-parse", "--verify", "origin/main",
                                   check=False).returncode == 0 else "origin/master")
    target = f"HEAD:refs/heads/{branch}" if branch else "HEAD"
    for i in range(attempts):
        args = ["push", "origin", target]
        if branch:
            if git(repo, "fetch", "origin",
                   f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
                   check=False).returncode == 0:
                args = ["push", f"--force-with-lease=refs/heads/{branch}"
                        f":refs/remotes/origin/{branch}", "origin", target]
        if git(repo, *args, check=False).returncode == 0:
            return True
        print(f"  push attempt {i + 1}/{attempts} failed — fetching + rebasing")
        if git(repo, "fetch", "origin", check=False).returncode != 0:
            time.sleep(5)
            continue
        if not branch:
            if git(repo, "rebase", base, check=False).returncode != 0:
                git(repo, "rebase", "--abort", check=False)
                print("  rebase conflicted; giving up (a human should resolve)")
                return False
    return git(repo, "push", "origin", target, check=False).returncode == 0


# ----------------------------------------------------------------- pipeline
def validate_error_count(repo: str) -> int:
    """Count validate_papers.py error lines (schema violations).

    Used as a BASELINE: some repos carry pre-existing schema debt (e.g.
    entries missing 'subcategory' that predate the link fix). The auto-fix
    must not be blocked by debt it didn't cause — only by NEW errors.
    """
    p = os.path.join(repo, "scripts", "validate_papers.py")
    if not os.path.exists(p):
        return 0
    proc = subprocess.run([sys.executable, p], cwd=repo,
                          capture_output=True, text=True)
    return len(re.findall(r"^\s*-\s*\[#", proc.stdout + proc.stderr, re.M))


def run_pipeline(repo: str) -> tuple[bool, str]:
    """Regenerate README/stats/reports. Returns (ok, description).

    validate_papers.py is NOT a hard gate here (see validate_error_count);
    the generators are: a failing generator means the fix produced output
    the pipeline cannot render, so the working tree gets reverted.
    """
    scripts = [
        ("scripts/generate_readme.py", "readme"),
        ("scripts/standard_stats.py", "stats"),
        ("scripts/analysis/generate_reports.py", "reports"),
    ]
    ran = []
    for rel, _name in scripts:
        path = os.path.join(repo, rel)
        if not os.path.exists(path):
            continue
        proc = subprocess.run([sys.executable, path], cwd=repo,
                              capture_output=True, text=True)
        if proc.returncode != 0:
            tail = "\n".join((proc.stdout + proc.stderr).splitlines()[-5:])
            return False, f"{rel} exited {proc.returncode}:\n{tail}"
        ran.append(rel)
    return True, ", ".join(ran) or "nothing to run"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Auto-recover or drop papers whose source links are definitively dead.")
    ap.add_argument("config", help="verify-sources config (same file the verifier uses)")
    ap.add_argument("--report", default="verify-sources-report.json",
                    help="verifier report to act on")
    ap.add_argument("--repo", default=".", help="repo root (default: cwd)")
    ap.add_argument("--dry-run", action="store_true",
                    help="print planned actions; change nothing")
    ap.add_argument("--push", dest="push", action="store_true", default=False,
                    help="commit and push the fix (pushes to ci/autofix by default)")
    ap.add_argument("--branch", default="ci/autofix",
                    help="remote branch to push auto-fixes to (default: ci/autofix; "
                         "single-writer main keeps the nightly as main's only writer)")
    ap.add_argument("--max-drop-ratio", type=float, default=0.02,
                    help="abort (exit 1) if more than this fraction of papers "
                         "would be dropped (protects against mass outages)")
    args = ap.parse_args(argv)

    repo = os.path.abspath(args.repo)
    config = vs.load_config(args.config)
    settings = config.get("settings", {})
    timeout = int(settings.get("timeout", 20))
    ua = settings.get("user_agent", vs.DEFAULT_UA)
    cache_file, ok_days, _bb = vs.cache_paths(args.config, settings)

    try:
        report = json.load(open(args.report, encoding="utf-8"))
    except (OSError, ValueError):
        print(f"no report at {args.report} — nothing to fix")
        return 0
    broken = [r for r in report.get("results", []) if r.get("verdict") == "broken"]
    if not broken:
        print("no broken links in report — nothing to fix")
        return 0
    print(f"{len(broken)} definitively-dead link(s) to fix")

    # ---- load corpus (first list-type input) ----
    inp = next((i for i in config.get("inputs", []) if i.get("list_key")), None)
    if inp is None:
        print("config has no list-based inputs — cannot locate papers.yaml")
        return 1
    data_path = vs._resolve(os.path.dirname(os.path.abspath(args.config)), inp["file"])
    data = vs.read_data(data_path, inp.get("format"))
    papers = data[inp["list_key"]] if inp.get("list_key") else data
    id_field = inp.get("id_field", "title")

    cache = vs.load_cache(cache_file)
    now = datetime.now(timezone.utc)

    replaced: list[tuple[str, str, str]] = []   # (title, old, new)
    cleared: list[tuple[str, str]] = []         # (title, field)
    dropped: list[tuple[str, str]] = []         # (title, url)

    # index: url field-value → list of papers
    url_fields = inp.get("url_fields") or ["url"]
    by_url: dict[tuple[str, str], list[dict]] = {}
    for p in papers:
        if not isinstance(p, dict):
            continue
        for uf in url_fields:
            u = p.get(uf)
            if u:
                by_url.setdefault((uf, u), []).append(p)

    for r in broken:
        field, url = r.get("field", "url"), r.get("url", "")
        matches = by_url.get((field, url), [])
        if not matches:
            continue  # already gone (concurrent fix) — nothing to do
        paper = matches[0]
        title = paper.get(id_field, "?")
        year = year_of(paper)
        if field != "url":
            # dead repo/project link → clear field, keep the paper
            for m in matches:
                m[field] = None
            cleared.append((title, field))
            cache.pop(url, None)
            continue
        new_url = recover_url(str(title), year, timeout, ua)
        if new_url:
            for m in matches:
                m["url"] = new_url
            replaced.append((str(title), url, new_url))
            cache[new_url] = {"v": "ok",
                              "t": now.isoformat(timespec="seconds"),
                              "s": 200}
            cache.pop(url, None)
        else:
            drop_ids = {id(m) for m in matches}
            papers[:] = [p for p in papers if id(p) not in drop_ids]
            dropped.append((str(title), url))
            cache.pop(url, None)

    # ---- safety valve ----
    drop_cap = max(int(len(papers) * args.max_drop_ratio), 10)
    if len(dropped) > drop_cap:
        print(f"ABORT: {len(dropped)} drops exceed cap of {drop_cap} "
              f"(--max-drop-ratio {args.max_drop_ratio}) — possible mass outage; "
              "leaving corpus untouched for human review")
        return 1

    if not (replaced or cleared or dropped):
        print("nothing actionable (broken links not present in papers.yaml)")
        return 0

    for t, o, n in replaced:
        print(f"  RECOVERED  {t[:60]}\n    {o}\n    → {n}")
    for t, f in cleared:
        print(f"  CLEARED    {f} of “{t[:70]}”")
    for t, o in dropped:
        print(f"  DROPPED    {t[:70]}\n    {o}")

    if args.dry_run:
        print("dry run — no changes written")
        return 0

    baseline_errors = validate_error_count(repo)

    # ---- write corpus ----
    # NOTE: dump params must match distributed_fetch/fetchers.py::_atomic_yaml_dump
    # (default_flow_style=False, allow_unicode=True, sort_keys=False, width=80)
    # so fleet fetches and auto-fixes don't reformat each other's papers.yaml.
    import yaml as _yaml

    class Dumper(_yaml.SafeDumper):
        def ignore_aliases(self, data):
            return True

    data[inp["list_key"]] = papers
    with open(data_path, "w", encoding="utf-8") as fh:
        fh.write(_yaml.dump(data, Dumper=Dumper, allow_unicode=True,
                            sort_keys=False, default_flow_style=False))

    ok, detail = run_pipeline(repo)
    if not ok:
        git(repo, "checkout", "--", ".")
        print(f"pipeline failed — reverted working tree:\n{detail}")
        return 1
    post_errors = validate_error_count(repo)
    if post_errors > baseline_errors:
        git(repo, "checkout", "--", ".")
        print(f"fix introduced {post_errors - baseline_errors} new validate "
              "errors — reverted working tree")
        return 1
    if post_errors:
        print(f"note: {post_errors} pre-existing validate error(s) remain "
              "(baseline debt, not caused by this fix)")
    print(f"pipeline regenerated: {detail}")

    vs.write_cache(cache_file, cache)

    # ---- commit + push ----
    msg = [f"ci: auto-fix broken source links ({AUTOFIX_MARKER})",
           "",
           f"recovered: {len(replaced)}, cleared fields: {len(cleared)}, "
           f"dropped: {len(dropped)}",
           "",
           "Recovered via title match (Crossref/arXiv/OpenAlex), replacement "
           "verified live. Dropped entries had definitively-dead URLs with no "
           "replacement. Auto-generated from verify-sources-report.json by "
           "scripts/fix_broken_sources.py.", ""]
    if replaced:
        msg.append("Recovered:")
        msg += [f"- {o} → {n}" for _t, o, n in replaced]
    if dropped:
        msg.append("Dropped:")
        msg += [f"- {t} — {u}" for t, u in dropped]
    if cleared:
        msg.append("Cleared fields:")
        msg += [f"- {f}: {t}" for t, f in cleared]
    msg_file = os.path.join(repo, ".git", "AUTOFIX_MSG")
    with open(msg_file, "w", encoding="utf-8") as fh:
        fh.write("\n".join(msg) + "\n")

    git(repo, "config", "user.name", "research-bot")
    git(repo, "config", "user.email", "research-bot@users.noreply.github.com")
    git(repo, "add", "-A")
    if git(repo, "commit", "-F", msg_file, check=False).returncode != 0:
        print("nothing to commit (tree unchanged)")
        return 0
    os.remove(msg_file)

    if args.push:
        if push_with_retry(repo, branch=args.branch):
            print("pushed ✓")
            return 0
        print("push failed after retries — fix stays committed locally")
        return 1
    print("commit created (not pushed; use --push)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
