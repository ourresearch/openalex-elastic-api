"""OQL reads citation_location columns by raw id or registry label (oxjob #2755) and echoes the label ("citation source").
None is a curated OQL word yet: that needs a website facet first (scripts/check_curated_core_parity.py)."""
import pytest

from query_translation.oql_lang import parse
from query_translation.oql_pipeline import render_pipeline_line
from query_translation.oqo_canonicalizer import canonicalize_oqo


def _rows(q):
    return canonicalize_oqo(parse(q)).to_dict()["filter_rows"]


@pytest.mark.parametrize("q, column, value", [
    ("get works where citation_location.source.id is (S2756166804)", "citation_location.source.id", "S2756166804"),
    ("get works where citation_location.source.type is journal", "citation_location.source.type", "journal"),
    ("get works where citation_location.version is publishedVersion", "citation_location.version", "publishedVersion"),
    ("get works where citation source is (S2756166804)", "citation_location.source.id", "S2756166804"),
])
def test_reads_the_column(q, column, value):
    (row,) = _rows(q)
    assert row["column_id"] == column
    assert str(row["value"]).lower().endswith(value.lower())


@pytest.mark.parametrize("q", [
    "get works where citation_location.source.id is (S2756166804) and year is 1975",
    "get works where citation_location.source.type is not journal",
])
def test_echo_round_trips(q):
    o = canonicalize_oqo(parse(q))
    echo = render_pipeline_line(o)
    assert "citation source" in echo
    assert canonicalize_oqo(parse(echo)).to_dict() == o.to_dict()


def test_source_is_still_the_primary_location():
    (row,) = _rows("get works where source is (S2756166804)")
    assert row["column_id"] == "primary_location.source.id"


def test_a_yes_no_column_round_trips_by_raw_id():
    o = canonicalize_oqo(parse("get works where citation_location.is_oa is true"))
    assert canonicalize_oqo(parse(render_pipeline_line(o))).to_dict() == o.to_dict()
