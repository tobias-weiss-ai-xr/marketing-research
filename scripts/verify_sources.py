#!/usr/bin/env python3
"""verify_sources.py — repo-agnostic, polite, fail-early link verifier.

Two-stage check (the second stage only runs when needed):
  1) HTTP (requests):  classify each URL as OK / BROKEN / UNCERTAIN.
  2) Browser (Playwright, optional, --browser):  re-check UNCERTAIN URLs.
       2xx/3xx → OK       404/410/400 → BROKEN
       401/403/405/406/418 → BOTBLOCK (warn, never fails)
       429/503 (transient), 5xx-after-retries & connection-drops → UNCERTAIN (warn)

Only *definitively-dead* links fail CI: 400, 404, 410 and DNS failures.
5xx server errors are warned (UNCERTAIN), not failed — arXiv/doi.org throw
transient 5xx that make weekly CI flaky, and the auto-fixer would otherwise
drop healthy papers on a bad server day.

Politeness — "don't hammer":
  - Limited concurrency (``workers``, default 4).
  - Per-host throttle: at most one request per ``per_host_delay`` seconds to
    any single host (default 1.0s) — avoids rate-limiting doi.org / github.
  - On HTTP 429 (and 503), honours ``Retry-After`` and backs off before
    retrying.
  - **Staleness cache**: URLs verified ``ok`` are NOT re-requested until they
    are ``reverify_ok_after_days`` days stale (default 3 years). Bot-blocked
    URLs are skipped for ``reverify_botblock_after_days`` (default 90).
    Definitively-dead links are never cached — they are re-checked every run
    so recovery/fixes are noticed immediately. The cache lives in
    ``cache_file`` (default ``verify-sources-cache.json``), is committed to
    git, and therefore persists across CI runs: a weekly audit only spends
    requests on URLs that are new, bot-blocked (>90d), or known-broken.

Fail early:
  When ``fail_on_broken`` is set, the scan aborts as soon as the first
  ``BROKEN`` link is confirmed (remaining checks are cancelled). Use
  ``--no-fail-early`` to collect every result first.

Config (JSON or YAML). Paths are resolved relative to the config file.

    inputs:
      - file: papers.yaml
        format: yaml
        list_key: papers
        id_field: title
        url_fields: [url, code_url, project_url]
    settings:
      timeout: 20
      workers: 4
      per_host_delay: 1.0
      user_agent: "Mozilla/5.0 (...) Chrome/126.0.0.0 Safari/537.36"
      browser: false
      fail_on_broken: true
      fail_early: true
      report: verify-sources-report.json
      cache_file: verify-sources-cache.json
      reverify_ok_after_days: 1095      # 3 years
      reverify_botblock_after_days: 90

Usage:
    verify_sources.py CONFIG.yaml
    verify_sources.py CONFIG.json --browser --no-fail --no-fail-early
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

DEFAULT_CACHE_FILE = "verify-sources-cache.json"
DEFAULT_REVERIFY_OK_DAYS = 3 * 365          # don't re-verify OK URLs for 3 years
DEFAULT_REVERIFY_BOTBLOCK_DAYS = 90         # re-try bot-blocked URLs quarterly

# ── politeness state (shared across worker threads) ──────────────────────────
_host_locks: dict[str, threading.Lock] = {}
_registry_lock = threading.Lock()
_host_last: dict[str, float] = {}


def _host_lock_for(host: str) -> threading.Lock:
    with _registry_lock:
        lock = _host_locks.get(host)
        if lock is None:
            lock = threading.Lock()
            _host_locks[host] = lock
        return lock


def _throttle(host: str, per_host_delay: float) -> None:
    """Serialise requests to one host: never closer than ``per_host_delay`` s."""
    if per_host_delay <= 0:
        return
    lock = _host_lock_for(host)
    with lock:
        last = _host_last.get(host, 0.0)
        wait = per_host_delay - (time.monotonic() - last)
        if wait > 0:
            time.sleep(wait)
        _host_last[host] = time.monotonic()


# --------------------------------------------------------------------------- IO
def load_config(path: str) -> dict:
    if path.endswith((".yaml", ".yml")):
        import yaml  # lazy: only needed for YAML configs

        return yaml.safe_load(open(path, encoding="utf-8"))
    return json.load(open(path, encoding="utf-8"))


def read_data(path: str, fmt: str | None) -> Any:
    fmt = fmt or ("yaml" if path.endswith((".yaml", ".yml")) else "json")
    if fmt == "yaml":
        import yaml

        return yaml.safe_load(open(path, encoding="utf-8"))
    return json.load(open(path, encoding="utf-8"))


def _resolve(base: str, path: str) -> str:
    return path if os.path.isabs(path) else os.path.join(base, path)


def iter_entries(inp: dict, base: str):
    """Yield (id, url, field, source_label) for every URL in an input spec."""
    fmt = inp.get("format")
    data = read_data(_resolve(base, inp["file"]), fmt)
    url_fields = inp.get("url_fields") or ["url"]
    id_field = inp.get("id_field", "id")
    label = inp["file"]
    if inp.get("object_map"):
        for k, it in data.items():
            if not isinstance(it, dict):
                continue
            for uf in url_fields:
                u = it.get(uf)
                if u:
                    yield (k, u, uf, label)
    else:
        items = data[inp["list_key"]] if inp.get("list_key") else data
        for idx, it in enumerate(items):
            if not isinstance(it, dict):
                continue
            eid = it.get(id_field) or f"{label}#{idx}"
            for uf in url_fields:
                u = it.get(uf)
                if u:
                    yield (eid, u, uf, label)


# --------------------------------------------------------------------- cache
def cache_paths(cfg_path: str, settings: dict) -> tuple[str, int, int]:
    """Resolve (cache_file_path, ok_ttl_days, botblock_ttl_days) from settings."""
    base = os.path.dirname(os.path.abspath(cfg_path)) if cfg_path else os.getcwd()
    cache_file = settings.get("cache_file", DEFAULT_CACHE_FILE)
    ok_days = int(settings.get("reverify_ok_after_days", DEFAULT_REVERIFY_OK_DAYS))
    bb_days = int(settings.get("reverify_botblock_after_days",
                               DEFAULT_REVERIFY_BOTBLOCK_DAYS))
    return _resolve(base, cache_file), ok_days, bb_days


def load_cache(path: str) -> dict:
    """Load the staleness cache; tolerate missing/corrupt files (start fresh)."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data.get("urls", {}) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _cache_age_days(entry: dict, now: datetime) -> float:
    try:
        then = datetime.fromisoformat(entry["t"])
    except (KeyError, ValueError):
        return float("inf")
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (now - then).total_seconds() / 86400.0


def cached_verdict(entry: dict, verdict: str, now: datetime,
                   ok_days: int, bb_days: int) -> str | None:
    """Return the cached verdict to reuse, or None if the URL must be checked.

    ``ok`` is reused until ``ok_days`` stale; ``botblock`` until ``bb_days``;
    ``broken`` is never reused (fixes/recoveries must be noticed immediately).
    """
    if verdict not in ("ok", "botblock"):
        return None
    age = _cache_age_days(entry, now)
    ttl = ok_days if verdict == "ok" else bb_days
    if age <= ttl:
        return verdict
    return None


def update_cache(cache: dict, results: list["Result"], now: datetime,
                 ok_days: int) -> dict:
    """Merge fresh verdicts into the cache.

    ok/botblock → stored with a fresh timestamp; broken → dropped (so the
    next run re-checks, and recovery by fix_broken_sources.py is noticed).
    OK-entries older than ok_days + 365 are pruned to bound file size.
    """
    for r in results:
        if r.verdict in ("ok", "botblock"):
            cache[r.url] = {"v": r.verdict, "t": now.isoformat(timespec="seconds"),
                            "s": r.http_status}
        elif r.verdict == "broken":
            cache.pop(r.url, None)
    prune_before = ok_days + 365
    for url in [u for u, e in cache.items() if _cache_age_days(e, now) > prune_before]:
        del cache[url]
    return cache


def write_cache(path: str, cache: dict) -> bool:
    """Atomically write the cache; returns True when the file changed."""
    payload = {"version": 1, "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "urls": dict(sorted(cache.items()))}
    tmp = path + ".tmp"
    old = None
    try:
        with open(path, encoding="utf-8") as fh:
            old = fh.read()
    except OSError:
        pass
    body = json.dumps(payload, indent=1, ensure_ascii=False, sort_keys=True) + "\n"
    if old == body:
        return False
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.replace(tmp, path)
    return True


# --------------------------------------------------------------------- checking
@dataclass
class Result:
    source: str
    id: str
    field: str
    url: str
    http_status: int | None
    http_kind: str  # ok | broken | uncertain
    browser_kind: str | None = None  # ok | broken | botblock | None
    verdict: str = "botblock"
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "id": self.id,
            "field": self.field,
            "url": self.url,
            "http_status": self.http_status,
            "http_kind": self.http_kind,
            "browser_kind": self.browser_kind,
            "verdict": self.verdict,
            "note": self.note,
        }


def _is_dns_error(e: BaseException | None) -> bool:
    """True, wenn die Ursachenkette einen DNS-Auflösungsfehler enthält.

    requests/urllib3 kapseln DNS-Fehler unterschiedlich tief
    (gaierror direkt, oder MaxRetryError -> NameResolutionError).
    """
    import socket as _socket

    cur: BaseException | None = e
    seen: set[int] = set()
    while cur is not None:
        if id(cur) in seen:
            return False
        seen.add(id(cur))
        if isinstance(cur, _socket.gaierror) or isinstance(cur, _socket.herror):
            return True
        if type(cur).__name__ == "NameResolutionError":
            return True
        cur = cur.__cause__ if cur.__cause__ is not None else cur.__context__
    return False


def http_check(url: str, timeout: int, ua: str) -> dict:
    import requests  # lazy: only when actually checking

    last: dict | None = None
    for attempt in range(3):
        try:
            r = requests.get(
                url, headers={"User-Agent": ua}, timeout=timeout,
                allow_redirects=True, verify=True,
            )
            s = r.status_code
            if 200 <= s < 400:
                return {"status": s, "kind": "ok", "note": ""}
            if s in (401, 403):
                return {"status": s, "kind": "uncertain", "note": f"bot-block likely ({s})"}
            if s == 429:  # rate-limited by bulk scan: transient, NOT a dead link
                ra = r.headers.get("Retry-After")
                if ra and attempt < 2:
                    try:
                        time.sleep(min(float(ra), 30))
                    except ValueError:
                        time.sleep(1.5 * (attempt + 1))
                    continue
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                return {"status": s, "kind": "uncertain", "note": "rate-limited (429)"}
            if s in (400, 404, 410):  # definitiv tot
                return {"status": s, "kind": "broken", "note": f"HTTP {s}"}
            if s in (401, 403, 405, 406, 418):  # Anti-Bot-Familie (405/406/418 wie 403)
                return {"status": s, "kind": "uncertain",
                        "note": f"anti-bot likely ({s})"}
            if s in (429, 503):  # transient (rate limit / Service Unavailable) -> retry
                ra = r.headers.get("Retry-After")
                if ra and attempt < 2:
                    try:
                        time.sleep(min(float(ra), 30))
                    except ValueError:
                        time.sleep(1.5 * (attempt + 1))
                    continue
                return {"status": s, "kind": "uncertain", "note": f"transient ({s})"}
            if 500 <= s < 600:  # sonstige Serverfehler -> retry, dann UNCERTAIN
                # 5xx ist meist transient (arXiv 500s, doi.org 520s, Login-Walls
                # 511) und macht CI sonst flaky. Warnung statt Failure.
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                return {"status": s, "kind": "uncertain", "note": f"server error {s} (transient?)"}
            return {"status": s, "kind": "uncertain",  # nicht-standard Codes (z. B. 468)
                    "note": f"HTTP {s} (nonstandard)"}
        except requests.exceptions.SSLError:
            return {"status": None, "kind": "uncertain", "note": "SSL error"}
        except requests.exceptions.Timeout:
            return {"status": None, "kind": "uncertain", "note": "timeout"}
        except requests.exceptions.ConnectionError as e:
            # DNS-Fehler = Domain existiert nicht mehr -> definitiv tot.
            # Andere Verbindungsabbrüche (reset/refused bei Bulk-Scans von
            # z. B. doi.org/dblp aus CI-IPs) sind mehrdeutig: Host könnte
            # Throttlen. Mehrdeutig => retry, dann UNCERTAIN (nie BROKEN).
            if _is_dns_error(e):
                return {"status": None, "kind": "broken",
                        "note": "DNS: domain does not resolve"}
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            return {"status": None, "kind": "uncertain",
                    "note": "connection dropped after retries (host may throttle bulk scans)"}
        except Exception as e:  # noqa: BLE001 - classify everything else as uncertain
            return {"status": None, "kind": "uncertain", "note": type(e).__name__}
    return last or {"status": None, "kind": "uncertain", "note": "unknown"}


def browser_check(url: str, ua: str) -> dict:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {"kind": "uncertain", "note": "playwright not installed"}
    try:
        with sync_playwright() as p:
            b = p.chromium.launch(args=["--no-sandbox"])
            pg = b.new_page(user_agent=ua)
            r = pg.goto(url, wait_until="domcontentloaded", timeout=60000)
            pg.wait_for_timeout(2000)
            s = r.status if r else None
            b.close()
        if s and 200 <= s < 400:
            return {"kind": "ok", "note": f"browser {s}"}
        if s in (404, 410):
            return {"kind": "broken", "note": f"browser {s}"}
        if s in (401, 403):
            return {"kind": "botblock", "note": f"browser {s} (valid official URL)"}
        return {"kind": "uncertain", "note": f"browser {s}"}
    except Exception as e:  # noqa: BLE001
        return {"kind": "uncertain", "note": f"browser err: {type(e).__name__}"}


def resolve_verdict(http_kind: str, browser_kind: str | None) -> str:
    if http_kind == "ok":
        return "ok"
    if http_kind == "broken":
        return "broken"
    # http_kind == "uncertain"
    if browser_kind in ("ok", "broken", "botblock"):
        return browser_kind
    return "botblock"


# ------------------------------------------------------------------------- run
def run(config: dict, cfg_path: str = "") -> tuple[Counter, list[Result], int, dict]:
    """Verify all input URLs. Returns (totals, results, exit_status, cache)."""
    base = os.path.dirname(os.path.abspath(cfg_path)) if cfg_path else os.getcwd()
    settings = config.get("settings", {})
    timeout = int(settings.get("timeout", 20))
    workers = int(settings.get("workers", 4))
    per_host_delay = float(settings.get("per_host_delay", 1.0))
    ua = settings.get("user_agent", DEFAULT_UA)
    use_browser = bool(settings.get("browser", False))
    fail = bool(settings.get("fail_on_broken", True))
    fail_early = bool(settings.get("fail_early", True))
    cache_file, ok_days, bb_days = cache_paths(cfg_path, settings)
    cache = load_cache(cache_file)
    now = datetime.now(timezone.utc)

    items = [i for inp in config.get("inputs", []) for i in iter_entries(inp, base)]

    def check_one(item):
        eid, url, field, label = item
        _throttle(urlparse(url).netloc, per_host_delay)
        h = http_check(url, timeout, ua)
        b = None
        if h["kind"] == "uncertain":
            if use_browser:
                b = browser_check(url, ua)
            else:
                b = {"kind": "botblock",
                     "note": "no browser recheck; 401/403/timeout -> bot-block (warn)"}
        verdict = resolve_verdict(h["kind"], (b or {}).get("kind"))
        return Result(
            source=label, id=eid, field=field, url=url,
            http_status=h["status"], http_kind=h["kind"],
            browser_kind=(b or {}).get("kind"),
            verdict=verdict, note=(b or {}).get("note") or h["note"],
        )

    def cached_result(item) -> Result:
        eid, url, field, label = item
        entry = cache[url]
        v = entry["v"]
        return Result(
            source=label, id=eid, field=field, url=url,
            http_status=entry.get("s"),
            http_kind="ok" if v == "ok" else "uncertain",
            verdict=v,
            note=f"cached ({entry.get('t', '?')[:10]}, re-verify after "
                 f"{ok_days if v == 'ok' else bb_days}d)",
        )

    results: list[Result] = []
    broken = False
    to_check: list = []
    cache_hits = 0
    for it in items:
        entry = cache.get(it[1])
        v = cached_verdict(entry, entry.get("v", ""), now, ok_days, bb_days) if entry else None
        if v is not None:
            results.append(cached_result(it))
            cache_hits += 1
        else:
            to_check.append(it)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(check_one, it): it for it in to_check}
        for fut in as_completed(futures):
            res = fut.result()
            results.append(res)
            if fail and res.verdict == "broken":
                broken = True
                if fail_early:  # abort remaining checks; stop hammering
                    for f in futures:
                        f.cancel()
                    break

    totals = Counter(r.verdict for r in results)
    totals["cache_hits"] = cache_hits
    status = 0 if not broken else 1

    cache = update_cache(cache, results, now, ok_days)
    write_cache(cache_file, cache)
    return totals, results, status, cache


def render_summary(totals: Counter, results: list[Result]) -> str:
    lines = [
        "## verify-sources report",
        "",
        f"- OK: {totals.get('ok', 0)}  "
        f"bot-block (warn): {totals.get('botblock', 0)}  "
        f"**BROKEN: {totals.get('broken', 0)}**  "
        f"cache hits: {totals.get('cache_hits', 0)}",
        "",
    ]
    broken = [r for r in results if r.verdict == "broken"]
    if broken:
        lines.append("### Broken links")
        for r in broken:
            lines.append(f"- [{r.source}] `{r.id}` ({r.field}): {r.url} — {r.note}")
        lines.append("")
    bot = [r for r in results if r.verdict == "botblock"]
    if bot:
        lines.append(f"### Bot-blocked / unverified ({len(bot)}) — valid URLs, script-blocked")
        for r in bot[:25]:
            lines.append(f"- [{r.source}] `{r.id}` ({r.field}): {r.url}")
        if len(bot) > 25:
            lines.append(f"- … and {len(bot) - 25} more")
        lines.append("")
    return "\n".join(lines)


_INITIAL_PARENT = os.getppid()


def _start_parent_watchdog() -> None:
    """Die if the spawning step shell disappears (runner cancellation).

    GitHub's concurrency ``cancel-in-progress`` kills the Runner.Worker but the
    step's python child can survive, reparented to PID 1, and keep hammering
    hosts for hours while the next run starts. Poll getppid() and exit fast.
    ``os._exit`` avoids flushing half-written cache state mid-thread.
    """

    def _watch():
        while True:
            time.sleep(5)
            if os.getppid() != _INITIAL_PARENT:
                os._exit(1)

    threading.Thread(target=_watch, daemon=True).start()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Repo-agnostic link-liveness verifier.")
    ap.add_argument("config", help="verify-sources config (JSON or YAML)")
    ap.add_argument("--browser", dest="browser", action="store_true", default=None,
                    help="enable Playwright recheck of uncertain URLs")
    ap.add_argument("--no-browser", dest="browser", action="store_false")
    ap.add_argument("--fail", dest="fail", action="store_true", default=None)
    ap.add_argument("--no-fail", dest="fail", action="store_false")
    ap.add_argument("--fail-early", dest="fail_early", action="store_true", default=None,
                    help="abort on first BROKEN link (default)")
    ap.add_argument("--no-fail-early", dest="fail_early", action="store_false")
    ap.add_argument("--report", default=None, help="override report output path")
    ap.add_argument("--watch-parent", action="store_true",
                    help="exit promptly if the parent process dies (self-hosted runner cancellation guard)")
    args = ap.parse_args(argv)

    if args.watch_parent:
        _start_parent_watchdog()

    config = load_config(args.config)
    config.setdefault("settings", {})
    if args.browser is not None:
        config["settings"]["browser"] = args.browser
    if args.fail is not None:
        config["settings"]["fail_on_broken"] = args.fail
    if args.fail_early is not None:
        config["settings"]["fail_early"] = args.fail_early
    if args.report:
        config["settings"]["report"] = args.report

    totals, results, status, _cache = run(config, args.config)

    summary = render_summary(totals, results)
    print(summary)

    report_path = config["settings"].get("report")
    if report_path:
        out = {
            "totals": {k: v for k, v in totals.items()},
            "results": [r.to_dict() for r in results],
        }
        with open(report_path, "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        print(f"\nReport written to {report_path}")

    return status


if __name__ == "__main__":
    sys.exit(main())
