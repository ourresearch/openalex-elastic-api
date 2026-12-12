"""cited_by:!W and related_to:!W leave out the works on W's list (oxjob #3262).

They read `cited_by__lower` / `related_to__lower`, which no work has, so the negation left nothing out:
/works?filter=cited_by:!W2741809807 answered every work (299,524,372 on 11 Dec 2026) instead of all but W's 39 references.

    PYTHONPATH=. venv/bin/python -m pytest tests/unit/test_link_list_filters_3262.py -q
"""
import copy

import pytest

from core.exceptions import APIQueryParamsError
from core.fields import OpenAlexIDField
from works.fields import fields_dict

W = "W2741809807"
LISTS = {"referenced_works": ["https://openalex.org/W1", "https://openalex.org/W2"],
         "related_works": ["https://openalex.org/W3"]}


@pytest.fixture(autouse=True)
def lists(monkeypatch):
    def get_ids(openalex_id, category):
        assert openalex_id.rsplit("/", 1)[-1] == W
        return LISTS[category]
    monkeypatch.setattr(OpenAlexIDField, "get_ids", staticmethod(get_ids))


def query(param, value):
    field = copy.copy(fields_dict[param])
    field.value = value
    return field.build_query().to_dict()


@pytest.mark.parametrize("param, category", [("cited_by", "referenced_works"), ("related_to", "related_works")])
def test_a_negated_link_filter_leaves_out_the_listed_works(param, category):
    listed = {"terms": {"id": LISTS[category]}}
    for value in (W, f"https://openalex.org/{W}"):
        assert query(param, value) == listed
        assert query(param, "!" + value) == {"bool": {"must_not": [listed]}}
    with pytest.raises(APIQueryParamsError):
        query(param, "!nonsense")
