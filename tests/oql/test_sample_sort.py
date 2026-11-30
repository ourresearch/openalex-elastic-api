"""A sample with a sort is refused on every door, in the same words (oxjob #2444). No ES: the refusal answers before
a search runs.

A sample is a random order with the count cut to N, so a sort beside it can't apply. The URL door refused it; the OQL
door (a `sort` beside the query, or the OQO's `sort_by`) answered in random order while its echo named the sort.
"""
import flask
import pytest

from core.exceptions import APIQueryParamsError
from core.params import parse_params
from core.validate import validate_sample_view
from query_translation.oql_orders import describe_order, orders_for
from query_translation.oqo import OQO

app = flask.Flask(__name__)
REFUSAL = "sample doesn't work with sort"


def _parse(url):
    with app.test_request_context(url):
        return parse_params(flask.request)


def _message(body):
    return body.get_json()["validation"]["errors"][0]["message"]


@pytest.mark.parametrize("url", [
    "/works?filter=publication_year:2020&sort=cited_by_count:desc&sample=5",
    "/works?search=kelp&sort=relevance_score:desc&sample=12&seed=7",
    "/authors?sort=works_count:desc&sample=50",
])
def test_url_door_refuses_sample_with_a_sort_in_the_new_words(url):
    with pytest.raises(APIQueryParamsError, match=REFUSAL):
        _parse(url)


@pytest.mark.parametrize("url", [
    "/works?filter=publication_year:2020&sort=cited_by_count:desc",
    "/works?filter=publication_year:2020&sample=1000&seed=1&per_page=200&page=2",
    "/works?sample=0&sort=cited_by_count:desc",  # sample=0 is no sample
])
def test_sort_alone_and_sample_alone_still_work(url):
    _parse(url)


def test_the_refusal_says_what_to_do():
    with pytest.raises(APIQueryParamsError) as e:
        validate_sample_view({"sample": 500, "sort": {"cited_by_count": "desc"}, "per_page": 25})
    message = str(e.value)
    assert "random order" in message
    assert "Drop sort to get the 500 sampled results" in message and "drop sample to sort every match" in message


def _oql(oql, view_params=None):
    from query_translation.execution import execute_oql_string
    with app.test_request_context("/", method="POST"):
        body, status = execute_oql_string(oql, view_params=view_params or {})
    return status, _message(body)


@pytest.mark.parametrize("view_params", [
    {"sort": "cited_by_count:desc"},
    {"sort": "relevance_score:desc", "per_page": 5},
    {"sort": "publication_date:asc,cited_by_count:desc"},
])
def test_oql_door_refuses_a_sort_beside_a_sample(view_params):
    status, message = _oql("get works where title-abstract-keywords has (kelp); then, sample 5 of those works",
                           view_params)
    assert status == 400 and REFUSAL in message


def test_get_door_refuses_a_query_string_sort_before_a_walk_or_a_search_runs(monkeypatch):
    from query_translation import execution
    from works.views import index
    monkeypatch.setattr(execution, "_run_walks", lambda *a, **k: pytest.fail("ran a walk on a refused query"))
    monkeypatch.setattr(execution, "oqo_to_search_and_filter_q",
                        lambda *a, **k: pytest.fail("built a search for a refused query"))
    url = "/?oql=get works where year is 2020; then, sample 5 of those works&sort=cited_by_count:desc"
    with app.test_request_context(url):
        body, status = index()
    assert status == 400 and REFUSAL in _message(body)


def test_oqo_door_refuses_a_sample_with_a_sort_by():
    from query_translation.execution import execute_oqo_dict
    oqo = {"get_rows": "works", "filter_rows": [{"column_id": "publication_year", "value": 2020}],
           "sample": 100, "sort_by": [{"column_id": "cited_by_count", "direction": "desc"}]}
    with app.test_request_context("/", method="POST"):
        body, status = execute_oqo_dict(oqo, view_params={})
    assert status == 400 and REFUSAL in _message(body)


def test_a_group_by_is_named_before_the_sort():
    with pytest.raises(APIQueryParamsError, match="sample doesn't work with group_by"):
        validate_sample_view({"sample": 10, "group_by": "type", "sort": {"count": "desc"}})


def test_a_sample_names_no_order_and_offers_none():
    # the echo used to say "most cited (age-adjusted) first" (the default) for rows in random order
    sampled = OQO.from_dict({"get_rows": "works", "filter_rows": [{"column_id": "publication_year", "value": 2020}],
                             "sample": 5})
    assert describe_order(sampled) == (None, False)
    menu = orders_for("get works where year is 2020; then, sample 5 of those works")
    assert menu["order"] is None and menu["options"] == []
    unsampled = OQO.from_dict({"get_rows": "works",
                               "filter_rows": [{"column_id": "publication_year", "value": 2020}]})
    assert describe_order(unsampled)[1] is True
