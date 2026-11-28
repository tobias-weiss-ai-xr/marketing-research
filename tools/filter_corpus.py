#!/usr/bin/env python3
"""Filter the marketing corpus for high-signal entries.

Usage:
    python3 tools/filter_corpus.py --quality --category b2b --format json --out docs/students/b2b.json
    python3 tools/filter_corpus.py --quality --keyword "value-based selling" --format csv
"""
import argparse
import csv
import json
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent


def is_quality(e):
    title = (e.get("title") or "").strip()
    url = (e.get("url") or "").strip()
    venue = (e.get("venue") or "").strip()
    abstract = (e.get("abstract") or "").strip()
    date = (e.get("date") or "").strip()
    if not (title and url and date and venue):
        return False
    if len(abstract) < 80:
        return False
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quality", action="store_true")
    ap.add_argument("--category")
    ap.add_argument("--subcategory")
    ap.add_argument("--year")
    ap.add_argument("--keyword")
    ap.add_argument("--format", choices=["json", "csv", "titles"], default="titles")
    ap.add_argument("--out")
    ap.add_argument("--limit", type=int)
    args = ap.parse_args()

    data = yaml.safe_load(open(REPO / "papers.yaml", encoding="utf-8"))
    entries = data.get("papers", [])
    if args.quality:
        entries = [e for e in entries if is_quality(e)]
    if args.category:
        entries = [e for e in entries if e.get("category") == args.category]
    if args.subcategory:
        entries = [e for e in entries if e.get("subcategory") == args.subcategory]
    if args.year:
        entries = [e for e in entries if str(e.get("date", "")).startswith(args.year)]
    if args.keyword:
        kw = args.keyword.lower()
        entries = [e for e in entries if kw in (e.get("title") or "").lower()
                   or kw in (e.get("abstract") or "").lower()]
    if args.limit:
        entries = entries[: args.limit]

    if args.format == "json":
        payload = {"count": len(entries), "papers": entries}
        text = json.dumps(payload, ensure_ascii=False, indent=2)
    elif args.format == "csv":
        import io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["title", "authors", "date", "venue", "category", "subcategory", "url"])
        for e in entries:
            w.writerow([
                e.get("title", ""),
                "; ".join(e.get("authors") or []),
                e.get("date", ""),
                e.get("venue", ""),
                e.get("category", ""),
                e.get("subcategory", ""),
                e.get("url", ""),
            ])
        text = buf.getvalue()
    else:
        text = "\n".join(f"- {e.get('title')} ({e.get('date')}) — {e.get('url')}" for e in entries)

    if args.out:
        out = REPO / args.out
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(f"Wrote {len(entries)} entries to {out}")
    else:
        print(text)


if __name__ == "__main__":
    main()
