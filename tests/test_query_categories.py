"""Query `category` hints must be declared taxonomy categories.

Regression guard for the 2026-12-18 incident where fetch queries carried
subcategory ids (e.g. 'fdm-process') in their category field and
fetch_new_papers.py wrote them verbatim into papers.yaml.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from research_config import get_categories, load_config


def test_query_categories_are_valid():
    cfg = load_config()
    valid = {c["id"] if isinstance(c, dict) else c for c in get_categories(cfg)}
    for section in ("arxiv_queries", "other_sources_queries", "openalex_queries",
                    "github_queries", "gitlab_queries", "codeberg_queries"):
        for q in cfg.get(section) or []:
            if isinstance(q, dict) and q.get("category"):
                assert q["category"] in valid, (
                    f"{section}: query category '{q['category']}' is not a "
                    f"declared taxonomy category {sorted(valid)}"
                )
