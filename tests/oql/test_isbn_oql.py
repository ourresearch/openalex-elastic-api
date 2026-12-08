"""OQL reads and echoes ISBN (oxjob #3090): `ISBN is 978-0-306-40615-7`, its negation and OR lists."""
import pytest

from query_translation.oql_lang import parse
from query_translation.oql_pipeline import render_pipeline_line
from query_translation.oqo_canonicalizer import canonicalize_oqo


def _rows(q):
    return canonicalize_oqo(parse(q)).to_dict()["filter_rows"]


@pytest.mark.parametrize("q", ["get works where ISBN is 9780306406157", "get works where ids.isbn is 9780306406157"])
def test_reads(q):
    assert _rows(q) == [{"column_id": "ids.isbn", "value": "9780306406157"}]


@pytest.mark.parametrize("q", [
    "get works where ISBN is 9780306406157",
    "get works where ISBN is not 9780306406157",
    "get works where ISBN is 9780306406157 or ISBN is 9780804429573",
])
def test_echo_round_trips(q):
    o = canonicalize_oqo(parse(q))
    echo = render_pipeline_line(o)
    assert "ISBN" in echo
    assert canonicalize_oqo(parse(echo)).to_dict() == o.to_dict()
