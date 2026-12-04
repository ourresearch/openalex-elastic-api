"""Awards: an old NIH number finds its project (oxjob #2326, IAMHRF ask 3; walden Nightly Grants' alternate_funder_award_ids).

When NIH's yearly records fold into one project record, the project shows its bare number (R01DE022069) and lists the year
numbers it was known by (5R01DE022069-03, ...) in a new field. The `funder_award_id` filter matches either, in any case, with
negation and OR lists as before; null, group-by and sort stay on the shown number. No ES needed: these assert on the queries.
"""
import copy
import json
import pathlib

from elasticsearch_dsl import Search

from awards.fields import fields_dict
from awards.schemas import ALTERNATE_AWARD_IDS as ALT, AwardsSchema
from core.fields import TermField
from core.filter import filter_records
from core.properties import get_selectable_fields

ROOT = pathlib.Path(__file__).resolve().parents[2]
SHOWN, OLD = "funder_award_id.lower", ALT + ".lower"


def query(value):
    f = copy.deepcopy(fields_dict["funder_award_id"])
    f.value = value
    return f.build_query().to_dict()


def filtered(value):
    return filter_records(fields_dict, [{"funder_award_id": value}], Search()).to_dict()["query"]


def either(*values):
    return {"bool": {"should": [{"terms": {SHOWN: list(values)}}, {"terms": {OLD: list(values)}}], "minimum_should_match": 1}}


def test_iamhrfs_example_reads_the_shown_number_and_the_old_ones():
    assert query("5R01DE022069-03") == either("5R01DE022069-03")
    assert filtered("5R01DE022069-03") == {"bool": {"filter": [either("5R01DE022069-03")]}}


def test_negation_excludes_either():
    assert query("!5R01DE022069-03") == {"bool": {"must_not": [{"terms": {SHOWN: ["5R01DE022069-03"]}}, {"terms": {OLD: ["5R01DE022069-03"]}}]}}
    q = json.dumps(filtered("!R01DE022069|5R01DE022069-03"))      # NOT (a OR b): each negated on both fields
    assert q.count(SHOWN) == 2 and q.count(OLD) == 2 and "must_not" in q


def test_an_or_list_is_one_terms_clause_per_field():
    assert filtered("R01DE022069|5T32CA009695-03") == {"bool": {"filter": [either("R01DE022069", "5T32CA009695-03")]}}


def test_null_and_has_a_number_read_the_shown_number_as_before():
    plain = TermField(param="funder_award_id")
    for v in ("null", "!null"):
        p = copy.deepcopy(plain); p.value = v
        assert query(v) == p.build_query().to_dict()
    q = copy.deepcopy(fields_dict["funder_award_id"]).build_terms_query(["R01DE022069", "null"]).to_dict()
    assert q == {"bool": {"should": [either("R01DE022069"), plain.build_terms_query(["null"]).to_dict()], "minimum_should_match": 1}}


def test_group_by_and_sort_stay_on_the_shown_number():
    f, plain = fields_dict["funder_award_id"], TermField(param="funder_award_id")
    assert (f.es_field(), f.es_sort_field()) == (plain.es_field(), plain.es_sort_field())
    assert f.to_property() == plain.to_property()                    # the catalog entry is unchanged


def test_an_award_serves_its_old_numbers_after_the_shown_one_and_an_empty_list_otherwise():
    doc = {"id": "https://openalex.org/G3536819668", "funder_award_id": "R01DE022069",
           ALT: ["1R01DE022069-01", "5R01DE022069-03", "5r01de022069-02"]}
    award = AwardsSchema(only=("id", "funder_award_id", ALT)).dump(doc)
    assert award == {"id": doc["id"], "funder_award_id": "R01DE022069", ALT: doc[ALT]}
    assert list(AwardsSchema._declared_fields).index(ALT) == list(AwardsSchema._declared_fields).index("funder_award_id") + 1
    assert AwardsSchema(only=("id", ALT)).dump({"id": "https://openalex.org/G1"})[ALT] == []   # not yet re-sent, or not NIH
    assert ALT in get_selectable_fields("awards")


def test_returned_only_and_the_name_is_one_constant():
    assert ALT == "alternate_funder_award_ids" and ALT in AwardsSchema._declared_fields and ALT not in fields_dict            # no filter of its own: funder_award_id reads it
    for f in ("awards/fields.py", "awards/schemas.py"):
        src = (ROOT / f).read_text()
        assert src.count(f'"{ALT}"') == (1 if f == "awards/schemas.py" else 0), f
    index = json.loads((ROOT / "docs/index-fields.json").read_text())["fields"]["awards"]
    assert index[ALT] == index[ALT + ".lower"] == index["funder_award_id.lower"] == "keyword"
