"""relationships entity wiring (oxjob #2065): the kinds of link between two works (citation, oxjob #1490, and the
part-of kinds subwork, component and data-series, oxjob #2724). From 7 Dec 2026 every /relationships URL answers a
301 to /link-types, its new name (oxjob #2481); the registry entity and its schema stay for the OQO /query path.
Uses the tests/conftest `client` fixture; ES is never reached (walden builds work-relationships-v1).

    PYTHONPATH=. venv/bin/python -m pytest tests/functional/test_relationships_entity.py -q
"""
import pytest
from elasticsearch_dsl import AttrDict

import ids.views
from relationships.schemas import RelationshipsSchema

# The eleven records walden syncs (id, display_name, description); review joined 2026-11-21 (oxjob #2481), translation
# (oxjob #2536) and summary (oxjob #2535) 2026-11-22, the three pull notices 2026-11-23 (oxjob #2264); subwork
# replaced volume and part, and component was redefined, on 2026-12-07 (oxjob #2724); formalization joined 2026-12-08
# (oxjob #2997).
RECORDS = [
    ("citation", "Citation", "The work cites another work: that work is in its reference list."),
    ("subwork", "Subwork",
     "The work is a subwork of another work: a work in its own right, with its own title and usually its own "
     "authors, published inside a larger work, such as a chapter in an edited book, a paper in a proceedings volume, "
     "an article in an issue or a signed encyclopedia entry."),
    ("component", "Component",
     "The work is a component of another work: a piece that depends on that work for its meaning and is not a work "
     "of its own, such as a figure, table, supplement, data file, page or front matter."),
    ("data-series", "Data series",
     "The work is one record of a data series: datasets published separately that share an instrument and method."),
    ("review", "Review",
     "The work reviews another work: an evaluation of that specific work, such as a peer review, preprint review or "
     "book review (a literature review article is the work type review, not this link)."),
    ("translation", "Translation",
     "The work is a translation of another work: that work's text rendered in another language, published as its own "
     "work (such as an article in an English edition of a Russian journal). A condensed account of its content, in any "
     "language, is a summary; a translated title or abstract inside one record, or a free adaptation, is neither."),
    ("summary", "Summary",
     "The work summarizes another work: it gives a condensed account of that work's content, separate from the work's "
     "own abstract, by its authors or anyone else (an abstracting service's abstract, a digest entry, a research "
     "highlight, a plain-language summary, an agent's summary)."),
    ("formalization", "Formalization",
     "The work is a formalization of another work: it states some of that work's content (its theorems, proofs, models "
     "or specifications) in a formal language built for machine checking, such as a proof assistant, an automated "
     "prover or a model checker, or it presents such a formalization as its main contribution. The link records that "
     "relation. It does not say how much is covered, whether the checking succeeded, or whether either work is right."),
    ("retraction", "Retraction",
     "The work is a notice that another work should no longer be relied on. The work it retracts usually stays online, "
     "marked as retracted."),
    ("withdrawal", "Withdrawal",
     "The work is a notice that another work was withdrawn, usually soon after it appeared and for a publishing reason "
     "such as a duplicate or an editorial error. Its content may be gone."),
    ("removal", "Removal",
     "The work is a notice that another work's content was taken down, usually for legal or safety reasons, while its "
     "record stays."),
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


# --- every /relationships URL moved to /link-types (oxjob #2481): a 301, query string kept, until at least 1 Mar 2027
@pytest.mark.parametrize("path,location", [
    ("/relationships", "/link-types"),
    ("/relationships?filter=works_count:>0&sort=works_count:desc",
     "/link-types?filter=works_count:%3E0&sort=works_count:desc"),
    ("/work-relationships", "/link-types"),
    ("/entities/relationships", "/entities/link-types"),
    ("/relationships/data-series", "/link-types/data-series"),
    ("/relationships/Data-Series?select=id", "/link-types/Data-Series?select=id"),
    ("/work-relationships/data-series", "/link-types/data-series"),
    ("/entities/relationships/data-series", "/entities/link-types/data-series"),
    ("/relationships/config", "/link-types/config"),
    ("/work-relationships/config", "/link-types/config"),
    ("/relationships/valid_fields", "/link-types/valid_fields"),
    ("/work-relationships/filters_docstrings", "/link-types/filters_docstrings"),
    ("/relationships/filters/works_count:>0", "/link-types/filters/works_count:%3E0"),
    ("/work-relationships/histogram/works_count", "/link-types/histogram/works_count"),
])
def test_every_relationships_url_answers_a_301_to_link_types(client, monkeypatch, path, location):
    _FakeSearch.calls = []
    monkeypatch.setattr(ids.views, "Search", _FakeSearch)
    r = client.get(path)
    assert r.status_code == 301
    assert r.headers["Location"] == location
    assert _FakeSearch.calls == []  # no lookup on the old index


def test_the_old_lookup_lands_on_the_link_types_record(client, monkeypatch):
    _FakeSearch.calls = []
    monkeypatch.setattr(ids.views, "Search", _FakeSearch)
    r = client.get("/relationships/data-series", follow_redirects=True)
    assert r.status_code == 404  # fake ES has no docs
    assert _FakeSearch.calls[-1] == ("link-types-v1",
                                     [{"term": {"id.lower": "https://openalex.org/link-types/data-series"}}])


def test_the_location_swaps_only_the_leading_name_and_keeps_the_query_string():
    from relationships.views import link_types_location
    assert link_types_location("/relationships/config", "") == "/link-types/config"
    assert link_types_location("/entities/relationships", "x=1") == "/entities/link-types?x=1"


def test_the_record_shape():
    for key, name, description in RECORDS:
        doc = {
            "id": f"https://openalex.org/relationships/{key}", "display_name": name, "description": description,
            "works_count": 7, "works_api_url": f"https://api.openalex.org/works?filter=parent_works.relationship:{key}",
            "updated_date": "2026-11-14T00:00:00", "created_date": "2026-11-14",
            "cited_by_count": 9,  # not part of the record
        }
        out = RelationshipsSchema(context={"display_relevance": False}).dump(AttrDict({**doc, "meta": {"score": None}}))
        assert list(out) == ["id", "display_name", "description", "works_count", "works_api_url",
                             "updated_date", "created_date"]
        assert out["description"] == description


def test_standard_terms_shape():
    # oxjob #1490: each value lists the same link in standard vocabularies, in the order walden writes them; since
    # oxjob #2264 each says how close it is (`match`, a SKOS mapping level).
    terms = [{"vocabulary": "Dublin Core", "term": "isPartOf", "url": "http://purl.org/dc/terms/isPartOf",
              "match": "broad"},
             {"vocabulary": "DCAT", "term": "inSeries", "url": "https://www.w3.org/ns/dcat#inSeries", "match": "exact"}]
    doc = {"id": "https://openalex.org/relationships/data-series", "display_name": "Data series",
           "description": RECORDS[3][2], "standard_terms": terms, "works_count": 7}
    out = RelationshipsSchema(context={"display_relevance": False}).dump(AttrDict({**doc, "meta": {"score": None}}))
    assert list(out)[:4] == ["id", "display_name", "description", "standard_terms"]
    assert out["standard_terms"] == terms
    assert list(out["standard_terms"][0]) == ["vocabulary", "term", "url", "match"]


def test_properties_catalog(client):
    props = client.get("/properties").get_json()["properties"]
    assert "relationships" in props
    works = props["works"]
    assert works["parent_works.relationship"]["entity_type"] == "relationships"
    assert works["parent_works.relationship"]["display_name"] == "relationship to parent work"
    assert works["parent_works.id"]["display_name"] == "parent work"
    assert works["has_parent_work"]["display_name"] == "has parent work"
    assert works["lineage"]["display_name"] == "work lineage"
    assert works["child_works_count"]["display_name"] == "child works count"
    assert set(works["lineage"]["actions"]) == {"filter", "column"}
    assert {"filter", "sort", "column"} <= set(works["child_works_count"]["actions"])
    assert "group_by" in works["parent_works.id"]["actions"]
    assert "volume" not in works and "volume.id" not in works


def test_volume_requests_answer_a_json_400(client):
    for url in ("/works?filter=volume.id:W3109397498", "/works?group_by=volume.id", "/works?sort=volume.id",
                "/works?select=id,volume", "/works/W3109397498?select=volume"):
        r = client.get(url)
        assert r.status_code in (400, 403), (url, r.status_code)
        body = r.get_json()
        assert "volume was retired on 14 November 2026" in body["message"], (url, body)
        assert "parent_works" in body["message"]
