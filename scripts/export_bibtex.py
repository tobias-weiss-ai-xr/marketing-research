#!/usr/bin/env python3
"""Export papers.yaml to BibTeX.

Default output: paper/references.bib (all papers, abstracts truncated to 500 chars).
Options allow filtering and a custom destination.

Usage:
    python3 scripts/export_bibtex.py
    python3 scripts/export_bibtex.py --quality --category b2b --out docs/students/b2b.bib
"""

import argparse
import re
import unicodedata
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent


def _sanitize(text):
    text = str(text or "")
    text = text.replace("\\", "\\\\")
    text = text.replace("&", r"\&").replace("%", r"\%").replace("#", r"\#")
    text = re.sub(r"([{}_])", r"\\\1", text)
    return text


def _slug(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^A-Za-z0-9]+", "", s)
    return s[:40] or "paper"


def _year(date):
    return str(date or "")[:4]


def _bibkey(e, year, title_words):
    authors = e.get("authors") or []
    if authors:
        first = next((a for a in authors if a and re.search(r"[a-zA-Z]", a)), "")
        if first:
            parts = re.findall(r"[a-zA-Z]+", first)
            surname = parts[-1].lower() if parts else ""
            return f"{surname}{year}{''.join(title_words)[:20]}"
    return f"{year}{''.join(title_words)[:25]}"


def _is_quality(e):
    title = (e.get("title") or "").strip()
    url = (e.get("url") or "").strip()
    venue = e.get("venue")
    venue = ", ".join(str(v) for v in venue) if isinstance(venue, list) else (venue or "").strip()
    abstract = (e.get("abstract") or "").strip()
    date = (e.get("date") or "").strip()
    if not (title and url and date and venue):
        return False
    if len(abstract) < 80:
        return False
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    ap.add_argument("--category")
    ap.add_argument("--subcategory")
    ap.add_argument("--quality", action="store_true")
    ap.add_argument("--limit", type=int)
    args = ap.parse_args()

    data = yaml.safe_load((REPO / "papers.yaml").read_text(encoding="utf-8")) or {}
    entries = data.get("papers", [])
    if args.category:
        entries = [e for e in entries if e.get("category") == args.category]
    if args.subcategory:
        entries = [e for e in entries if e.get("subcategory") == args.subcategory]
    if args.quality:
        entries = [e for e in entries if _is_quality(e)]
    if args.limit:
        entries = entries[: args.limit]

    out_path = REPO / (args.out if args.out else "paper/references.bib")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    bib_entries = []
    for i, paper in enumerate(entries):
        title_raw = paper.get("title", f"paper{i}")
        title_words = re.findall(r"[a-z]+", title_raw.lower())
        year = _year(paper.get("date", ""))
        authors = paper.get("authors") or []
        author_str = " and ".join(_sanitize(a) for a in authors) if authors else "Unknown"
        title = _sanitize(title_raw)
        url = paper.get("url", "")
        venue = paper.get("venue", "")
        if isinstance(venue, list):
            venue = ", ".join(str(v) for v in venue)
        venue = _sanitize(venue)
        abstract = _sanitize((paper.get("abstract") or "")[:500])
        key = _bibkey(paper, year, title_words)
        lines = [f"@article{{{key},", f"  title = {{{title}}},",
                 f"  author = {{{author_str}}},", f"  year = {{{year}}},"]
        if url:
            lines.append(f"  url = {{{url}}},")
        if venue:
            lines.append(f"  journal = {{{venue}}},")
        if abstract:
            lines.append(f"  abstract = {{{abstract}}},")
        lines.append("}")
        bib_entries.append("\n".join(lines))

    if not bib_entries:
        print("No papers to export.")
        return
    out_path.write_text("\n\n".join(bib_entries) + "\n", encoding="utf-8")
    print(f"Exported {len(bib_entries)} papers to {out_path}")


if __name__ == "__main__":
    main()
