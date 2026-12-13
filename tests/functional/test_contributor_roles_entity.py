"""contributor-roles entity wiring (oxjob #2075, #2512): the 14 CRediT roles plus editor and translator. Uses the tests/conftest `client`
fixture; ES is never reached (walden builds contributor-roles-v1).

    PYTHONPATH=. venv/bin/python -m pytest tests/functional/test_contributor_roles_entity.py -q
"""
import pytest
from elasticsearch_dsl import AttrDict

import ids.views
from contributor_roles.schemas import ContributorRolesSchema

SLUGS = [
    "conceptualization", "data-curation", "formal-analysis", "funding-acquisition", "investigation",
    "methodology", "project-administration", "resources", "software", "supervision", "validation",
    "visualization", "writing-original-draft", "writing-review-editing", "editor", "translator",
    "principal-investigator", "study-chair", "study-director", "sub-investigator", "scientific-contact",
]


class _FakeSearch:
    calls = []

    def __init__(self, index=None, using=None):
        self.index = index
        self.queries = []

    def filter(self, q):
        self.queries.append(q.to_dict())
        return self

    def execute(self):
        _FakeSearch.calls.append((self.index, self.queries))
        return []


@pytest.fixture(autouse=True)
def no_live_counts(monkeypatch):
    """The trials counts come from Elasticsearch: no test here may ask it."""
    from clinical_trials import vocabularies
    monkeypatch.setattr(vocabularies, "_counts", lambda vocab: {})
    monkeypatch.setattr(vocabularies, "_counts_down_until", {})


def test_single_record_lookup_uses_the_contributor_roles_path_segment(client, monkeypatch):
    # index.split("-")[0] would give "contributor"; the branch in ids/views keeps "contributor-roles"
    _FakeSearch.calls = []
    monkeypatch.setattr(ids.views, "Search", _FakeSearch)
    r = client.get("/contributor-roles/Software")
    assert r.status_code == 404  # fake ES has no docs
    assert b"No contributor-roles found" in r.data
    index, queries = _FakeSearch.calls[-1]
    assert index == "contributor-roles-v1"
    assert queries == [{"term": {"id.lower": "https://openalex.org/contributor-roles/software"}}]


def test_config_route_serves_the_twenty_one_values(client):
    r = client.get("/contributor-roles/config")
    assert r.status_code == 200
    values = r.get_json()["values"]
    assert [v["id"] for v in values] == [f"contributor-roles/{s}" for s in SLUGS]
    assert values[13]["display_name"] == "Writing – review & editing"
    assert values[14]["display_name"] == "Editor"
    assert values[15]["display_name"] == "Translator"
    assert values[16]["display_name"] == "Principal investigator"   # clinical trials' (oxjob #3262)


def test_helper_routes(client):
    r = client.get("/contributor-roles/valid_fields")
    assert r.status_code == 200
    assert "works_count" in r.get_json()


def test_the_record_shape(monkeypatch):
    from clinical_trials import vocabularies
    monkeypatch.setattr(vocabularies, "_counts", lambda vocab: {"https://openalex.org/contributor-roles/software": 3})
    doc = {
        "id": "https://openalex.org/contributor-roles/software", "display_name": "Software",
        "description": "Programming, software development; designing computer programs.",
        "standard_terms": [{"vocabulary": "crossref", "term": "software",
                            "url": "http://credit.niso.org/contributor-roles/software/"}],
        "ids": {"openalex": "https://openalex.org/contributor-roles/software",
                "credit": "https://credit.niso.org/contributor-roles/software/"},
        "works_count": 7, "cited_by_count": 9,
        "works_api_url": "https://api.openalex.org/works?filter=authorships.contributor_roles.id:software",  # in ES, not served
        "updated_date": "2026-11-18T00:00:00", "created_date": "2026-11-18",
    }
    out = ContributorRolesSchema(context={"display_relevance": False}).dump(AttrDict({**doc, "meta": {"score": None}}))
    assert list(out) == ["id", "display_name", "description", "standard_terms", "ids", "works_count", "clinical_trials_count",
                         "cited_by_count", "updated_date", "created_date"]
    assert out["clinical_trials_count"] == 3
    assert out["ids"] == doc["ids"]
    assert out["standard_terms"] == doc["standard_terms"]
    assert list(out["standard_terms"][0]) == ["vocabulary", "term", "url"]


def test_the_role_list_stands_when_the_trials_index_does_not(monkeypatch):
    from elasticsearch import ConnectionError
    from clinical_trials import vocabularies

    def down(vocab):
        raise ConnectionError("no node")
    monkeypatch.setattr(vocabularies, "_counts", down)
    out = ContributorRolesSchema(context={"display_relevance": False}).dump(AttrDict({"id": "x", "meta": {"score": None}}))
    assert out["clinical_trials_count"] is None


def test_a_standard_term_says_how_close_it_is_once_walden_fills_it():
    """`match` (clinical trials contract v3), as on /link-types: absent before walden writes it (above), never null."""
    terms = [{"vocabulary": "ISRCTN", "term": "Scientific", "url": "https://www.isrctn.com/", "match": "close"}]
    out = ContributorRolesSchema(context={"display_relevance": False}).dump(
        AttrDict({"id": "x", "standard_terms": terms, "meta": {"score": None}}))
    assert out["standard_terms"] == terms
    assert list(out["standard_terms"][0]) == ["vocabulary", "term", "url", "match"]


def test_editor_has_no_credit_id():
    # editor is not a CRediT role: ids.credit is null and dumps as null (oxjob #2075)
    doc = {"id": "https://openalex.org/contributor-roles/editor", "display_name": "Editor",
           "ids": {"openalex": "https://openalex.org/contributor-roles/editor", "credit": None},
           "standard_terms": [{"vocabulary": "datacite", "term": "Editor", "url": None}]}
    out = ContributorRolesSchema(context={"display_relevance": False}).dump(AttrDict({**doc, "meta": {"score": None}}))
    assert out["ids"] == {"openalex": "https://openalex.org/contributor-roles/editor", "credit": None}
    assert out["standard_terms"] == doc["standard_terms"]


def test_a_record_before_the_sync_has_no_standard_terms():
    doc = {"id": "https://openalex.org/contributor-roles/software", "display_name": "Software"}
    out = ContributorRolesSchema(context={"display_relevance": False}).dump(AttrDict({**doc, "meta": {"score": None}}))
    assert "standard_terms" not in out


def test_properties_catalog(client):
    props = client.get("/properties").get_json()["properties"]
    assert "contributor-roles" in props
    # no standalone works filter on a role (oxjob #2075, D11): the filter that ships pairs author + role
    assert "authorships.contributor_roles.id" not in props["works"]
