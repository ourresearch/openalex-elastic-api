"""Authors awards_count and awards sub_awards_count are stored only on some records and served as 0 on the rest, so a
:0 filter must include records with no stored value (23.7M authors and 4.0M awards were missed; oxjob #3042).

No ES, no app:
    PYTHONPATH=. venv/bin/python -m pytest tests/unit/test_zero_when_missing_counts_3042.py --noconftest -q
"""
import pytest
from elasticsearch_dsl import Search

from core.exceptions import APIQueryParamsError
from core.filter import filter_records
from authors.fields import fields_dict as authors_fields
from awards.fields import fields_dict as awards_fields


def _query(fields, params):
    return filter_records(fields, params, Search()).to_dict()["query"]


@pytest.mark.parametrize("fields, key", [(authors_fields, "awards_count"), (awards_fields, "sub_awards_count")])
def test_zero_counts_include_records_with_no_stored_value(fields, key):
    zero = str(_query(fields, [{key: "0"}]))
    assert "must_not" in zero and "exists" in zero
    assert str(_query(fields, [{key: "null"}])).count("match_none") == 1
