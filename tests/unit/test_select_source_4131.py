"""WORKS_SELECT_SOURCE (oxjob #4131): a works list with select= fetches only the _source fields those names read, and
answers exactly as it did. Off = the Elasticsearch request as before. No Elasticsearch needed."""
import copy
import sys

import pytest
from elasticsearch_dsl import Search
from elasticsearch_dsl.response import Hit, Response

from core import release_gate, rerank, shared_view
from core.shared_view import set_source
from works.schemas import SOURCE_FIELDS, WorksSchema, source_fields

W = "https://openalex.org/W"
TOPIC = {"id": "T1", "display_name": "Bees", "score": 0.9, "subfield": {"id": "S1", "display_name": "Insects"},
         "field": {"id": "F1", "display_name": "Biology"}, "domain": {"id": "D1", "display_name": "Life"}}
INSTITUTION = {"id": "I1", "display_name": "MIT", "ror": "R1", "country_code": "US", "type": "education", "lineage": ["I1"]}
LOCATION = {"native_id": "10.1/x", "provenance": "crossref", "is_oa": True, "landing_page_url": "https://x.org",
            "source": {"id": "S1", "display_name": "Nature", "is_suspected_hijacked": True}, "version": "publishedVersion"}

# A work whose every field serves something other than what a work without it serves
# (test_the_document_holds_a_telling_value_for_every_field). A new schema field needs its source field here.
WORK = {
    "id": W + "1", "doi": "https://doi.org/10.1/x", "title": "Bees", "display_name": "Bees!",
    "alternate_titles": ["Abeilles"], "publication_year": 2020, "publication_date": "2020-01-02",
    "publication_date_precision": "day", "ids": {"openalex": W + "1", "pmid": "7"}, "language": "en",
    "primary_location": LOCATION, "best_oa_location": LOCATION, "locations": [LOCATION], "locations_count": 1,
    "parent_works": [{"id": W + "2", "display_name": "Hive", "relationship": "subwork"}], "lineage": [W + "1", W + "2"],
    "child_works_count": 3, "pull_notice_works": [{"id": W + "3", "display_name": "Notice", "link_type": "retraction"}],
    "sources": [{"id": "S1", "native_id": "n", "host_organization": {"id": "P1", "display_name": "Pub"}}],
    "type": "article", "type_crossref": "journal-article", "indexed_in": ["crossref"],
    "open_access": {"is_oa": True, "oa_status": "gold", "oa_url": "https://x.org"},
    # as many authorships as authors_count: without either one, is_authors_truncated is not false
    "authorships": [{"author": {"id": "A1", "display_name": "Jo"}, "institutions": [INSTITUTION]}], "authors_count": 1,
    "institution_assertions": [INSTITUTION], "institutions": [INSTITUTION], "countries_distinct_count": 1,
    "institutions_distinct_count": 1, "corresponding_author_ids": ["A1"], "corresponding_institution_ids": ["I1"],
    "apc_list": {"value": 10, "currency": "USD"}, "apc_paid": {"value": 9, "currency": "USD"}, "fwci": 1.5,
    "has_fulltext": True, "fulltext_origin": "pdf", "cited_by_count": 12, "reviewed_by_count": 2,
    "cited_by_clinical_trial_count": 4, "citation_normalized_percentile": {"value": 0.9, "is_in_top_1_percent": True},
    "cited_by_percentile_year": {"min": 90, "max": 91}, "biblio": {"volume": "5"}, "is_retracted": True,
    "is_pulled": True, "has_ai_disclosure": True, "ai_disclosure": "We used AI.", "is_paratext": True, "is_xpac": True,
    "primary_topic": TOPIC, "topics": [TOPIC], "keywords": [{"id": "K1", "display_name": "bee", "score": 0.5}],
    "concepts": [{"id": "C1", "level": 1}], "mesh": [{"descriptor_ui": "D1", "is_major_topic": True}],
    "sustainable_development_goals": [{"id": "G1", "score": 0.4}], "study_designs": [{"id": "rct", "display_name": "RCT"}],
    "awards": [{"id": "G1", "funder_id": "F1"}], "funders": [{"id": "F1", "display_name": "NSF"}],
    "clinical_trials": [{"id": "CT1", "registration_numbers": ["NCT1"], "reports_results": True}],
    "datasets": ["d"], "versions": ["v"], "has_content": {"pdf": True, "grobid_xml": True}, "referenced_works_count": 1,
    "referenced_works": [W + "4"], "related_works": [W + "5"], "abstract_inverted_index": '{"Bees": [0]}',
    "counts_by_year": [{"year": 2020, "cited_by_count": 12}], "updated_date": "2020-02-01", "created_date": "2020-01-03",
}
# the values a field computes when the index leaves its own out: `lineage` is the work's own id
SPARSE_WORK = {"id": W + "9", "type": "dataset", "authors_count": 101}

FIELDS = list(WorksSchema._declared_fields)


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setattr(release_gate, "works_trials_shown", lambda: True)  # so the gated fields are checked too
    # other test files leave a stub in sys.modules["settings"]; the OQL door imports it per request
    monkeypatch.setitem(sys.modules, "settings", shared_view.settings)
    monkeypatch.setattr(shared_view.settings, "WORKS_SELECT_SOURCE", True, raising=False)


def dump(doc, field, score=9.5):
    # rerank_score is not in the index: core/rerank.py puts it on the hit it got back
    source = dict(doc, rerank_score=0.8) if score else doc
    return WorksSchema(only=[field], context={}).dump(Hit({"_id": "W", "_score": score, "_source": copy.deepcopy(source)}))


def cut(doc, spec):
    """What Elasticsearch returns of `doc` under a `_source` filter of top-level names."""
    if spec is False:
        return {}
    if isinstance(spec, list):
        spec = {"includes": sorted({name.split(".")[0] for name in spec})}
    includes, excludes = spec.get("includes"), spec.get("excludes", [])
    return {k: v for k, v in doc.items() if (includes is None or k in includes) and k not in excludes}


@pytest.mark.parametrize("field", FIELDS)
def test_the_document_holds_a_telling_value_for_every_field(field):
    assert dump(WORK, field) != dump({}, field, score=None), f"give WORK a value that shows in {field}"


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("doc", [WORK, SPARSE_WORK], ids=["rich", "sparse"])
def test_a_field_serves_the_same_from_its_mapped_source_fields(doc, field):
    assert dump(cut(doc, {"includes": source_fields([field])}), field) == dump(doc, field), (
        f"{field} reads a source field that works/schemas.py SOURCE_FIELDS doesn't list")


def test_the_map_names_only_fields_the_schema_has():
    assert set(SOURCE_FIELDS) <= set(FIELDS)


# ---------- the request ----------

def test_off_or_without_a_select_the_request_is_as_before(monkeypatch):
    before = {"_source": {"excludes": [
        "abstract", "embeddings", "fulltext", "authorships_full", "locations_full", "vector_embedding",
        "sustainable_development_goals_aurora"]}}
    assert set_source("works", Search()).to_dict() == before
    assert set_source("works", Search(), None).to_dict() == before
    on = set_source("works", Search(), ["title", "doi"]).to_dict()
    assert on == {"_source": {"includes": ["doi", "id", "title"], **before["_source"]}}
    monkeypatch.setattr(shared_view.settings, "WORKS_SELECT_SOURCE", False)
    assert set_source("works", Search(), ["title", "doi"]).to_dict() == before


def test_other_indexes_are_untouched():
    assert set_source("authors-v1", Search(), ["id"]).to_dict() == {}
    assert set_source("funder-search", Search(), ["id"]).to_dict() == {"_source": {"excludes": ["html"]}}


# ---------- both doors, end to end over a fake Elasticsearch that honors _source ----------

@pytest.fixture
def sent(monkeypatch):
    bodies = []

    def execute(search, *a, **kw):
        body = search.to_dict()
        bodies.append(body)
        # the works a rerank page asks for by id, else the first five
        asked = [f["terms"]["id"] for f in body.get("query", {}).get("bool", {}).get("filter", []) if "id" in f.get("terms", {})]
        ids = (asked[0] if asked else [f"{W}{i}" for i in range(1, 6)])[:body.get("size", 10)]
        hits = [{"_index": "works", "_id": i, "_score": 9.5, "sort": [9.5, 1, i],
                 "_source": cut(dict(copy.deepcopy(WORK), id=i), body["_source"])} for i in ids]
        return Response(search, {"took": 1, "timed_out": False,
                                 "hits": {"total": {"value": 99, "relation": "eq"}, "hits": hits}})
    monkeypatch.setattr(Search, "execute", execute)
    monkeypatch.setattr(rerank, "cache_get", lambda key: None)
    monkeypatch.setattr(rerank, "cache_set", lambda key, entry: None)
    monkeypatch.setattr(rerank, "record", lambda *a: None)
    monkeypatch.setattr(rerank, "jev_probabilities", lambda query, cands: [i / 10 for i in range(len(cands))])
    return bodies


SELECT = "display_name,content_urls,relevance_score,rerank_score,is_traditional"
INCLUDES = ["display_name", "has_content", "id", "type"]
OQL = "works where title/abstract has (bees)"


@pytest.mark.parametrize("method,url,body", [
    ("get", f"/works?filter=title.search:bees&per_page=3&select={SELECT}", None),
    ("get", f"/works?filter=title.search:bees&per_page=3&cursor=*&select={SELECT}", None),
    ("get", f"/works?filter=title.search:bees&per_page=3&rerank=true&select={SELECT}", None),
    ("get", f"/v2/works?per_page=3&select={SELECT}", None),
    ("get", f"/?oql={OQL}&per_page=3&select={SELECT}", None),
    ("post", "/", {"oql": OQL, "per_page": 3, "select": SELECT}),
    ("post", "/", {"oql": OQL, "per_page": 3, "select": SELECT, "rerank": True}),
], ids=["list", "cursor", "rerank", "v2", "oql", "oql-post", "oql-post-rerank"])
def test_every_door_answers_the_same_and_fetches_less(client, sent, monkeypatch, method, url, body):
    def ask(on):
        sent.clear()
        monkeypatch.setattr(shared_view.settings, "WORKS_SELECT_SOURCE", on)
        r = getattr(client, method)(url, **({"json": body} if body else {}))
        assert r.status_code == 200, r.data[:500]
        assert len(r.json["results"]) == 3 and r.json["results"][0]["display_name"] == "Bees!"
        return r.json, sent[-1]["_source"]

    before, source_before = ask(False)
    after, source_after = ask(True)
    assert after == before
    assert "includes" not in source_before
    assert source_after == {"includes": INCLUDES, "excludes": source_before["excludes"]}
    if "rerank=true" in url or (body or {}).get("rerank"):
        assert after["meta"]["reranked"] is True and "rerank_score" in after["results"][0]


@pytest.mark.parametrize("url", ["/works?per_page=3", "/works?per_page=3&select=", "/works?per_page=3&select=,",
                                 f"/?oql={OQL}&per_page=3"])
def test_no_select_fetches_what_it_did(client, sent, url):
    r = client.get(url)
    assert r.status_code == 200, r.data[:500]
    assert "includes" not in sent[-1]["_source"] and r.json["results"][0]["topics"]
