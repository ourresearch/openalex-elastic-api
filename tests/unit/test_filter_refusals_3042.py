"""Documented works filters on data no work stores answer a JSON 400: every positive value answered 0 (oxjob #3042).

No ES, no app:
    PYTHONPATH=. venv/bin/python -m pytest tests/unit/test_filter_refusals_3042.py --noconftest -q
"""
import pytest
from elasticsearch_dsl import Search

from core.exceptions import APIQueryParamsError
from core.filter import filter_records
from works.fields import fields_dict as works_fields


def _query(fields, params):
    return filter_records(fields, params, Search()).to_dict()["query"]


REFUSED_3042 = [
    "concepts_count", "fulltext_origin", "apc_list.provenance", "apc_paid.provenance", "datasets",
    "institution_assertions.id", "institution_assertions.lineage", "institution_assertions.country_code",
    "institution_assertions.ror", "institution_assertions.type", "has_embeddings",
]


@pytest.mark.parametrize("key", REFUSED_3042)
@pytest.mark.parametrize("value", ["!null", "null", "US|GB"])
def test_filters_on_data_no_work_stores_answer_400(key, value):
    with pytest.raises(APIQueryParamsError) as e:
        _query(works_fields, [{key: value}])
    assert "can't be used as a filter" in str(e.value.message if hasattr(e.value, "message") else e.value)


def test_has_old_authors_still_runs():
    """true = 0 is right there: no pre-A5 author ids remain (oxjob #1901)."""
    _query(works_fields, [{"has_old_authors": "true"}])
