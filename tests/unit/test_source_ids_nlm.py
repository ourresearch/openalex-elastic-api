"""Sources `ids.nlm`: the journal's NLM IDs, the id PubMed and NLM's catalog use (oxjob #2853).

walden builds it in CreateSourcesApi: each NLM journal goes to the source carrying one of its ISSNs, so a source holds
a list (a journal that changed its title has an id per title, most PubMed articles first) and one id is on one source.
"""
from elasticsearch_dsl import Search

from core.filter import filter_records
from sources.fields import fields_dict as sources_fields
from sources.schemas import SourcesSchema


def _query(value):
    return filter_records(sources_fields, [{"ids.nlm": value}], Search()).to_dict()["query"]["bool"]["filter"][0]


def test_one_id_is_a_term_on_ids_nlm():
    assert _query("2985213R") == {"term": {"ids.nlm": "2985213R"}}


def test_or_list_is_one_terms_query():
    assert _query("7501160|7507176") == {"terms": {"ids.nlm": ["7501160", "7507176"]}}


def test_null_is_no_nlm_id():
    assert _query("null") == {"bool": {"must_not": [{"exists": {"field": "ids.nlm"}}]}}


def test_record_serves_the_list_in_order():
    doc = {"id": "https://openalex.org/S172573765", "ids": {"openalex": "https://openalex.org/S172573765",
                                                            "nlm": ["7501160", "7507176"]}}
    assert SourcesSchema(only=("ids",)).dump(doc)["ids"]["nlm"] == ["7501160", "7507176"]
