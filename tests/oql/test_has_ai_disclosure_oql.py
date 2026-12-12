"""OQL reads and writes `has AI disclosure` (works has_ai_disclosure, oxjob #2788) the way it does `has full text`."""
import tests.oql._qt_loader  # noqa: F401  (installs the pure query_translation stub)

import pytest  # noqa: E402

from query_translation import oql_core as C  # noqa: E402
from query_translation.oql_lang import parse, render_tree  # noqa: E402
from query_translation.oqo_canonicalizer import canonicalize_oqo  # noqa: E402


@pytest.mark.parametrize("oql, value", [
    ("works where has AI disclosure is true", True),
    ("works where has AI disclosure is false", False),
    ("works where it has an AI disclosure", True),
    ("works where it doesn't have an AI disclosure", False),
])
def test_parses_to_has_ai_disclosure(oql, value):
    rows = canonicalize_oqo(parse(oql)).filter_rows
    assert len(rows) == 1
    assert rows[0].column_id == "has_ai_disclosure"
    assert rows[0].value is value


def test_round_trips():
    canon = canonicalize_oqo(parse("works where it has an AI disclosure"))
    out = render_tree(canon, resolver=None)[0]
    assert canonicalize_oqo(parse(out)).to_dict() == canon.to_dict()


def test_share_by_year_has_a_name():
    assert C.MEASURE_NAMES[("percent", "has_ai_disclosure")] == "percent with an AI disclosure"
