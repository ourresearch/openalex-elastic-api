"""OQL reads and echoes `publication_date_precision` (oxjob #1709): `publication date precision is day|month|year`,
its negation, OR lists and group_by; values canonicalize to lower case."""
import pytest

from query_translation.oql_lang import parse
from query_translation.oql_pipeline import render_pipeline_line
from query_translation.oqo_canonicalizer import canonicalize_oqo


def _rows(q):
    return canonicalize_oqo(parse(q)).to_dict()["filter_rows"]


@pytest.mark.parametrize("q, value", [
    ("get works where publication date precision is day", "day"),
    ("get works where publication date precision is Month", "month"),
    ("get works where publication_date_precision is year", "year"),
])
def test_reads(q, value):
    assert _rows(q) == [{"column_id": "publication_date_precision", "value": value}]


def test_negation_reads():
    (row,) = _rows("get works where publication date precision is not year")
    assert row["column_id"] == "publication_date_precision"
    assert row["value"] == "year"
    assert row.get("is_negated") is True


@pytest.mark.parametrize("q", [
    "get works where publication date precision is day and year is 2020",
    "get works where publication date precision is not year",
    "get works where publication date precision is day or publication date precision is month",
])
def test_echo_round_trips(q):
    o = canonicalize_oqo(parse(q))
    echo = render_pipeline_line(o)
    assert "publication date precision" in echo
    assert canonicalize_oqo(parse(echo)).to_dict() == o.to_dict()


def test_groups_by_it():
    o = canonicalize_oqo(parse("get works where year is 2020; then group by publication date precision"))
    assert o.to_dict()["group_by"] == [{"column_id": "publication_date_precision"}]
