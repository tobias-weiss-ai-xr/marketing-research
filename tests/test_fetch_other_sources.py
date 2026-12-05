"""Tests for scripts/fetch/fetch_other_sources.py.

Covers the Crossref date-extraction fallback chain (works carry their date
in different fields: published-print/published-online for journal articles,
published for preprints, issued/created as last resort) and the quality
gate that keeps dateless entries out of papers.yaml (validate_papers.py
rejects them and fails CI).
"""

import os
import sys
from datetime import datetime

# Self-sufficient import: not every repo's conftest.py puts scripts/fetch
# on sys.path, so resolve the path relative to this file.
sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "scripts", "fetch"))

from fetch_other_sources import (  # noqa: E402
    crossref_date,
    has_valid_date,
    is_usable_entry,
)


# ── crossref_date ────────────────────────────────────────────────────────

def test_crossref_date_published_print():
    item = {"published-print": {"date-parts": [[2022, 1, 15]]}}
    assert crossref_date(item) == "2022-01"


def test_crossref_date_published_online():
    item = {
        "published-print": {"date-parts": [[None]]},
        "published-online": {"date-parts": [[2023, 7, 2]]},
    }
    assert crossref_date(item) == "2023-07"


def test_crossref_date_falls_back_to_published_preprint():
    """Preprints (e.g. SSRN) often have only 'published' set."""
    item = {"published": {"date-parts": [[2022, 5, 10]]}}
    assert crossref_date(item) == "2022-05"


def test_crossref_date_issued_none_year_uses_created():
    """The real-world bug: issued carries date-parts [[None]]."""
    item = {
        "issued": {"date-parts": [[None]]},
        "created": {"date-parts": [[2014, 8, 1]]},
    }
    assert crossref_date(item) == "2014-08"


def test_crossref_date_missing_parts_list():
    item = {"issued": {"date-parts": []}, "created": {"date-parts": [[2010, 2]]}}
    assert crossref_date(item) == "2010-02"


def test_crossref_date_no_year_part_skipped():
    item = {"issued": {"date-parts": [[None, 3, 5]]}}
    assert crossref_date(item) == ""


def test_crossref_date_no_dates_at_all():
    assert crossref_date({}) == ""


def test_crossref_date_defaults_month_to_01():
    item = {"published-print": {"date-parts": [[2011, 12]]}}
    assert crossref_date(item) == "2011-12"
    item = {"created": {"date-parts": [[1999]]}}
    assert crossref_date(item) == "1999-01"


def test_crossref_date_clamps_future():
    item = {"published-print": {"date-parts": [[2099, 1, 1]]}}
    assert crossref_date(item) == datetime.now().strftime("%Y-%m")


# ── has_valid_date / is_usable_entry (quality gate) ─────────────────────

def test_has_valid_date_accepts_yyyymm():
    assert has_valid_date("2024-01")
    assert has_valid_date("1999-12")


def test_has_valid_date_rejects_bad_values():
    assert not has_valid_date("")
    assert not has_valid_date(None)
    assert not has_valid_date("None")
    assert not has_valid_date("2024")
    assert not has_valid_date("2024-1")


def _entry(**overrides):
    e = {
        "title": "A paper",
        "date": "2024-05",
        "url": "https://doi.org/10.1000/test",
    }
    e.update(overrides)
    return e


def test_usable_entry_full():
    assert is_usable_entry(_entry())


def test_usable_entry_without_date_rejected():
    assert not is_usable_entry(_entry(date=""))


def test_usable_entry_without_url_rejected():
    assert not is_usable_entry(_entry(url=""))


def test_usable_entry_without_title_rejected():
    assert not is_usable_entry(_entry(title=""))
