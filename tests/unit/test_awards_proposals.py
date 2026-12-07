"""Awards: where the proposal that won the award can be read (oxjob #2933; walden Nightly Grants' `proposals`).

walden serves `proposals` [{url, work_id, source, asserted_by}] from a reviewed crosswalk (OGrants, DataCite "Proposal" deposits,
curated links) on ~150 awards, [] on every other one. The API returns the list and filters on it with has_proposal, an exists
query on proposals.url, so an award not yet re-sent (no field) and an award with [] both read false. No ES needed.
"""
import json
import pathlib

from elasticsearch_dsl import Search

from awards.fields import fields_dict
from awards.schemas import AwardsSchema
from core.filter import filter_records
from core.properties import get_selectable_fields

ROOT = pathlib.Path(__file__).resolve().parents[2]
EXISTS = {"exists": {"field": "proposals.url"}}


def filtered(value):
    return filter_records(fields_dict, [{"has_proposal": value}], Search()).to_dict()["query"]


def test_has_proposal_true_is_an_exists_query_on_the_url():
    assert filtered("true") == {"bool": {"filter": [EXISTS]}}


def test_has_proposal_false_excludes_any_award_with_a_url():
    assert filtered("false") == {"bool": {"filter": [{"bool": {"must_not": [EXISTS]}}]}}


def test_an_award_serves_its_proposals_and_an_empty_list_otherwise():
    p = {"url": "https://doi.org/10.5281/zenodo.1234", "work_id": "https://openalex.org/W1", "source": "ogrants",
         "asserted_by": "reviewer"}
    doc = {"id": "https://openalex.org/G1", "proposals": [p, dict(p, url="https://example.org/a.pdf", work_id=None)]}
    award = AwardsSchema(only=("id", "proposals")).dump(doc)
    assert award == {"id": doc["id"], "proposals": doc["proposals"]}
    assert list(award["proposals"][0]) == ["url", "work_id", "source", "asserted_by"]
    assert AwardsSchema(only=("id", "proposals")).dump({"id": "https://openalex.org/G2"})["proposals"] == []   # not yet re-sent
    assert "proposals" in get_selectable_fields("awards")


def test_index_fields_lists_each_leaf_as_a_keyword():
    index = json.loads((ROOT / "docs/index-fields.json").read_text())["fields"]["awards"]
    for leaf in ("url", "work_id", "source", "asserted_by"):
        assert index["proposals." + leaf] == "keyword"
