"""authorships.author.id:null finds works with at least one authorship that has no author ID (oxjob #2936).
authorships_full is not nested in Elasticsearch, so "no author.id exists" meant no authorship has an ID: it missed an
unassigned author beside assigned co-authors and took in works with no authorships. The filter now reads the internal
boolean sync_works writes (has_null_author_id), falling back, for a doc without it, to "no authorship has an ID and
there is at least one authorship". `:!null` is its negation.
No ES needed: these assert on the queries the code builds.
"""
from elasticsearch_dsl import Search

from core.filter import filter_records
from query_translation.oql_parser import parse_oql_to_oqo
from query_translation.oqo_to_es import oqo_to_q
from works.fields import fields_dict as works_fields

NULL_QUERY = {"bool": {
    "should": [
        {"term": {"has_null_author_id": True}},
        {"bool": {
            "must_not": [{"exists": {"field": "authorships_full.author.id"}},
                         {"term": {"has_null_author_id": False}}],
            "filter": [{"range": {"authors_count": {"gt": 0}}}],
        }},
    ],
    "minimum_should_match": 1,
}}
# NOT (stored true OR (no ID AND an authorship)): elasticsearch_dsl writes it as both disjuncts negated
NOT_NULL_QUERY = {"bool": {"must_not": NULL_QUERY["bool"]["should"]}}


def filter_clause(param, value):
    body = filter_records(works_fields, [{param: value}], Search()).to_dict()
    return body["query"]["bool"]["filter"][0]


def test_null_is_some_authorship_without_an_id():
    for param in ("authorships.author.id", "author.id"):
        assert filter_clause(param, "null") == NULL_QUERY, param


def test_not_null_is_the_negation():
    for param in ("authorships.author.id", "author.id"):
        assert filter_clause(param, "!null") == NOT_NULL_QUERY, param


def test_an_author_id_is_unchanged():
    assert filter_clause("authorships.author.id", "A5023888391") == {
        "term": {"authorships_full.author.id": "https://openalex.org/A5023888391"}}


def test_null_in_an_or_list_uses_the_same_query():
    clause = filter_clause("authorships.author.id", "A5023888391|null")
    assert NULL_QUERY in clause["bool"]["should"]


def test_a_negated_or_list_negates_the_same_query():
    body = filter_records(works_fields, [{"authorships.author.id": "!A5023888391|null"}], Search()).to_dict()
    assert NOT_NULL_QUERY in body["query"]["bool"]["filter"]


def test_oql_author_is_unknown_matches_the_filter():
    q = oqo_to_q(parse_oql_to_oqo("works where author is unknown"), works_fields)
    assert q.to_dict() == NULL_QUERY
    q = oqo_to_q(parse_oql_to_oqo("works where author is not unknown"), works_fields)
    assert q.to_dict() == NOT_NULL_QUERY


def test_stored_answer_is_never_served():
    from works.schemas import WorksSchema
    assert "has_null_author_id" not in WorksSchema().fields
