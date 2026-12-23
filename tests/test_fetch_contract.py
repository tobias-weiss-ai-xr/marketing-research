"""Fetch-output contract test (fleet-wide).

Guards the invariants that broke the fleet in Dec 2026: every corpus entry
must carry required schema fields (title/date/url/category/subcategory),
use ONLY declared taxonomy category/subcategory ids, keep normalized
arXiv URLs, and avoid duplicate keys -- exactly what
scripts/validate_papers.py enforces. Running under pytest means a push is
gated on the contract at test time, not days later in corpus CI.

Empty corpora (template/skeleton repos) are skipped.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import research_config  # noqa: E402
import validate_papers as vp  # noqa: E402


def test_corpus_satisfies_fetch_contract():
    cfg = research_config.load_config()
    papers = research_config.load_papers() or []
    if not papers:
        return  # empty/template corpus: nothing to violate
    errors, _warnings, _fixed, _papers = vp.validate_papers({"papers": papers}, cfg)
    assert not errors, "corpus violates fetch contract:\n  " + "\n  ".join(errors[:10])


def test_query_categories_are_declared():
    cfg = research_config.load_config()
    valid = {c["id"] if isinstance(c, dict) else c
             for c in research_config.get_categories(cfg)}
    for section in ("arxiv_queries", "other_sources_queries", "openalex_queries",
                    "github_queries", "gitlab_queries", "codeberg_queries"):
        for q in cfg.get(section) or []:
            if isinstance(q, dict) and q.get("category"):
                assert q["category"] in valid, (
                    f"{section}: query category '{q['category']}' not declared")
