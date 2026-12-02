"""Works `citation_location` and locations without a link (oxjob #2755): citation_location is the location to cite, in
the shape of primary_location, with the same filters, group_bys and sorts. A location may have no link at all
(landing_page_url and pdf_url both null): the journal a PubMed record names, id `listing:pmid:2056`. No ES, no app:
these assert on the queries the code builds and on the work object.

    PYTHONPATH=. venv/bin/python -m pytest tests/unit/test_citation_location.py --noconftest -q
"""
import json

import pytest
from elasticsearch_dsl import AttrDict, Search

import core.join_resolver as J
from core.exceptions import APIQueryParamsError
from core.filter import filter_records
from core.group_by.buckets import create_group_by_buckets
from core.validate import group_by_rejection
from works.fields import fields_dict
from works.schemas import WorksSchema

PRIMARY = sorted(p for p in fields_dict if p.startswith("primary_location."))
CITATION = [p.replace("primary_location.", "citation_location.") for p in PRIMARY]

JOURNAL = {"id": "https://openalex.org/S2756166804", "display_name": "Annales de l'anesthésiologie française",
           "issn_l": "0003-4061", "issn": ["0003-4061"], "is_oa": False, "is_in_doaj": False, "is_core": False,
           "host_organization": "https://openalex.org/P4366305982", "type": "journal"}
LISTING = {"provenance": "listing", "native_id": "pmid:2056", "is_oa": False, "landing_page_url": None, "pdf_url": None,
           "source": JOURNAL, "license": None, "license_id": None, "version": "publishedVersion", "is_accepted": True,
           "is_published": True, "doi": None, "raw_source_name": "Annales de l'anesthesiologie francaise",
           "raw_type": "English Abstract"}
PUBMED = {"provenance": "pubmed", "native_id": "2056", "is_oa": False, "pdf_url": None,
          "landing_page_url": "https://pubmed.ncbi.nlm.nih.gov/2056", "version": "publishedVersion", "is_accepted": True,
          "is_published": True, "source": {"id": "https://openalex.org/S4306525036", "display_name": "PubMed",
                                           "type": "repository"}}
WORK = {"id": "https://openalex.org/W2410216766", "locations_count": 2, "locations": [PUBMED, LISTING],
        "primary_location": PUBMED, "best_oa_location": None, "citation_location": LISTING}


def _dump(doc):
    return WorksSchema(context={"display_relevance": False}).dump(AttrDict({"meta": {"score": None}, **doc}))


@pytest.fixture(autouse=True)
def fake_resolver(monkeypatch):
    monkeypatch.setattr(J, "resolve_ids", lambda entity, param, value, label: ["https://openalex.org/S1"])


def _query(param, value):
    return json.dumps(filter_records(fields_dict, [{param: value}], Search()).to_dict())


# ---------- filters, group_bys and sorts: the primary_location ones, on citation_location ----------

def test_there_is_something_to_compare():
    assert len(PRIMARY) == 28


def test_every_primary_location_filter_is_a_citation_location_filter_and_no_other_exists():
    assert sorted(p for p in fields_dict if p.startswith("citation_location.")) == sorted(CITATION)


# a value each kind of filter takes; the first one a field accepts is compared, and null where it takes null
VALUES = ("true", "false", "S2756166804", "P4310320448", "cc-by", "journal", "publishedVersion", "0003-4061", "5", "CA")


@pytest.mark.parametrize("primary", PRIMARY)
def test_filter_runs_the_same_query_on_the_citation_field(primary):
    citation = primary.replace("primary_location.", "citation_location.")
    compared = 0
    for value in VALUES + ("!true", "!journal", "null", "!null"):
        try:
            want = _query(primary, value)
        except (APIQueryParamsError, ValueError, AssertionError):
            continue
        assert _query(citation, value) == want.replace("primary_location", "citation_location"), value
        assert "primary_location" not in _query(citation, value)
        compared += 1
    assert compared, f"no value compared for {primary}"


@pytest.mark.parametrize("primary", PRIMARY)
def test_group_by_and_sort_follow_the_primary_field(primary):
    f, c = fields_dict[primary], fields_dict[primary.replace("primary_location.", "citation_location.")]
    assert (group_by_rejection(f) is None) == (group_by_rejection(c) is None)
    assert c.sortable == f.sortable
    assert c.es_sort_field() == f.es_sort_field().replace("primary_location", "citation_location")
    if group_by_rejection(f) is None:
        params = {"per_page": 200, "cursor": None, "q": None, "sort": None}
        want = json.dumps(create_group_by_buckets(fields_dict, primary, True, Search(), params).to_dict()["aggs"])
        got = json.dumps(create_group_by_buckets(fields_dict, c.param, True, Search(), params).to_dict()["aggs"])
        assert got == want.replace("primary_location", "citation_location")


@pytest.mark.parametrize("primary", PRIMARY)
def test_collections_hold_the_same_entity_type(primary):
    f, c = fields_dict[primary], fields_dict[primary.replace("primary_location.", "citation_location.")]
    assert c.entity_type == f.entity_type


def test_docstrings_never_call_it_primary():
    for param in CITATION:
        assert "primary" not in (fields_dict[param].docstring or ""), param


def test_group_by_rows_keep_openalex_keys_only():
    """source.type and license group_bys drop raw keys, as primary_location's do (core/group_by/results.py)."""
    from core.group_by.results import _keep_only_openalex_keys
    rows = [{"key": "https://openalex.org/source-types/journal"}, {"key": "journal"}, {"key": "unknown"}]
    for param in ("citation_location.source.type", "citation_location.license"):
        assert _keep_only_openalex_keys(rows, fields_dict[param], include_unknown=True) == [rows[0], rows[2]]


# ---------- the work object ----------

def test_a_location_without_a_link_is_served_whole():
    out = _dump(WORK)
    loc = out["citation_location"]
    assert loc["id"] == "listing:pmid:2056"
    assert (loc["landing_page_url"], loc["pdf_url"], loc["license"]) == (None, None, None)
    assert "landing_page_url" in loc and "pdf_url" in loc  # null, not left out
    assert loc["is_oa"] is False
    assert (loc["is_published"], loc["is_accepted"]) == (True, True)
    assert loc["source"]["id"] == JOURNAL["id"]
    assert loc["raw_source_name"] == "Annales de l'anesthesiologie francaise"


def test_the_citation_location_is_one_of_the_locations():
    out = _dump(WORK)
    assert out["citation_location"] in out["locations"]
    assert [l["id"] for l in out["locations"]] == ["pmid:2056", "listing:pmid:2056"]
    assert out["locations_count"] == 2
    assert out["primary_location"]["id"] == "pmid:2056"
    assert out["best_oa_location"] is None


def test_the_single_work_path_serves_it_too():
    """/works/W... dumps the same schema over a Lakebase doc (ids/views.py)."""
    from works.lakebase import LakebaseHit

    out = WorksSchema(context={"display_relevance": False, "single_record": True}).dump(LakebaseHit(WORK))
    assert out["citation_location"]["id"] == "listing:pmid:2056"
    assert out["citation_location"]["landing_page_url"] is None
    assert [l["id"] for l in out["locations"]] == ["pmid:2056", "listing:pmid:2056"]


@pytest.mark.parametrize("doc", [{"id": "https://openalex.org/W1"},
                                 {"id": "https://openalex.org/W1", "citation_location": None}])
def test_null_when_the_doc_lacks_it(doc):
    out = _dump(doc)
    assert "citation_location" in out
    assert out["citation_location"] is None


def test_it_equals_primary_location_when_the_doc_says_so():
    out = _dump({**WORK, "citation_location": PUBMED})
    assert out["citation_location"] == out["primary_location"]


def test_the_key_sits_after_best_oa_location():
    keys = list(WorksSchema._declared_fields)  # Meta.ordered: the order the work object prints in
    assert keys.index("citation_location") == keys.index("best_oa_location") + 1


def test_a_scrubbed_location_is_not_cited(monkeypatch):
    """SCRUBBED_WORK_LOCATIONS takes a known-bad location out of the work; it can't stay as the one to cite."""
    import works.schemas as S

    monkeypatch.setitem(S.SCRUBBED_WORK_LOCATIONS, WORK["id"], {"listing:pmid:2056"})
    out = _dump(WORK)
    assert out["citation_location"] is None
    assert [l["id"] for l in out["locations"]] == ["pmid:2056"]
    assert out["primary_location"]["id"] == "pmid:2056"
