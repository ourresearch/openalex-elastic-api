"""A /clinical-trials filter on a closed list answers a JSON 400 for a value outside it (oxjob #3326).

Before, `status.id:banana`, `phases:9` and `lead_sponsor.type:industry` each answered 0 trials with no message.
"""
import os
import subprocess
import sys

import pytest
from elasticsearch_dsl import Search

from clinical_trials.contract import FIELDS, param_of
from clinical_trials.fields import fields_dict
from core.entities import get_entity_type
from core.exceptions import APIQueryParamsError
from core.filter import _plain_values_queries, filter_records
from core.properties import ENTITY_PROPERTIES, render_properties
from query_translation.oql_parser import parse_oql_to_oqo
from query_translation.oqo import OQO, LeafFilter
from query_translation.validator import validate_oqo
from works.fields import fields_dict as work_fields

IDS = {param_of(r["path"]): r["enum"] for r in FIELDS
       if r["filter"] and r.get("enum") and str(r["enum"][0]).startswith("https://openalex.org/")}
INSTITUTION_TYPES = [p for p, f in fields_dict.items() if f.entity_type == "institution-types"]
NUMBERS = ["phases", "masking"]
CLOSED = [*IDS, *INSTITUTION_TYPES, *NUMBERS]


def _filter(param, value, fields=fields_dict):
    return filter_records(fields, [{param: value}], Search()).to_dict()["query"]["bool"]["filter"]


def _error(param, value):
    with pytest.raises(APIQueryParamsError) as err:
        _filter(param, value)
    return str(err.value)


def _vocabulary(param):
    return [row["id"] for row in get_entity_type(fields_dict[param].entity_type).values]


def test_the_checked_filters():
    assert set(IDS) == {"status.id", "last_known_status.id", "registrations.status.id", "study_designs.id",
                        "interventions.type.id", "investigators.contributor_roles.id"}
    assert set(INSTITUTION_TYPES) == {"sponsors.institution.type", "sites.institution.type", "institutions.type",
                                      "investigators.institutions.type", "lead_sponsor.type"}
    assert {p for p, f in fields_dict.items() if f.closed_values} == set(CLOSED)
    assert not any(f.closed_values for f in work_fields.values())


@pytest.mark.parametrize("param, value, message", [
    ("status.id", "banana",
     "'banana' is not a trial status. The trial statuses are: not-yet-recruiting, recruiting, enrolling-by-invitation, "
     "active-not-recruiting, suspended, terminated, completed, withdrawn (https://api.openalex.org/trial-statuses)."),
    ("study_designs.id", "banana",
     "'banana' is not a study design. The study designs are: randomized-controlled-trial, clinical-trial, "
     "observational-study (https://api.openalex.org/study-designs)."),
    ("investigators.contributor_roles.id", "banana",
     "'banana' is not a contributor role. The contributor roles are: principal-investigator, study-chair, "
     "study-director, sub-investigator, scientific-contact (https://api.openalex.org/contributor-roles)."),
    ("lead_sponsor.type", "industry",
     "'industry' is not an institution type. The institution types are: education, healthcare, facility, government, "
     "company, nonprofit, other, archive, funder (https://api.openalex.org/institution-types)."),
    ("phases", "9", "'9' is not a trial phase. The trial phases are: 0, 1, 2, 3, 4 (0 is early phase 1)."),
    ("masking", "9",
     "'9' is not a masking level. The masking levels are: 0, 1, 2, 3, 4 (the number of parties masked)."),
])
def test_the_message(param, value, message):
    assert _error(param, value) == message


def test_an_intervention_type_takes_an():
    message = _error("interventions.type.id", "banana")
    assert message.startswith("'banana' is not an intervention type. The intervention types are: drug, device, ")
    assert message.endswith("other (https://api.openalex.org/intervention-types).")


@pytest.mark.parametrize("param", [*IDS, *INSTITUTION_TYPES])
def test_every_value_is_accepted_in_its_three_forms_and_any_case(param):
    for full_id in {*IDS.get(param, ()), *("https://openalex.org/" + v for v in _vocabulary(param))}:
        short_id = full_id.removeprefix("https://openalex.org/")
        slug = short_id.split("/")[1]
        held = full_id if param in IDS else slug   # what the index holds
        for form in (slug, short_id, full_id):
            for value in (form, f'"{form}"', f"!{form}", f"{form}|null", f"{form}|{form}", form.capitalize()):
                assert f"'{held}'" in str(_filter(param, value)), value


@pytest.mark.parametrize("param", INSTITUTION_TYPES)
def test_funder_is_a_type_trials_have(param):   # live in every one of these group_bys, not in config/institution-types.yaml
    assert _filter(param, "funder") and _filter(param, "institution-types/funder")


@pytest.mark.parametrize("param, value", [
    ("study_designs.id", "meta-analysis"), ("investigators.contributor_roles.id", "software"),
])
def test_a_real_value_no_trial_has_is_not_an_error_and_not_listed(param, value):
    assert _filter(param, value)
    assert value not in _error(param, "banana")


@pytest.mark.parametrize("param", CLOSED)
def test_null_and_not_null_stay_valid(param):
    assert "exists" in str(_filter(param, "null")) and "exists" in str(_filter(param, "!null"))


@pytest.mark.parametrize("param, good, bad", [
    ("status.id", "completed", "banana"), ("lead_sponsor.type", "company", "industry"), ("phases", "1", "9"),
    ("masking", "0", "5"),
])
def test_one_unknown_value_in_a_negation_or_list_is_caught(param, good, bad):
    for value in (bad, f"!{bad}", f'"{bad}"', f"{good}|{bad}", f"!{good}|{bad}", f"{good} {bad}", f"{bad}|null",
                  f'"{good}"|"{bad}"'):
        assert f"'{bad}' is not a" in _error(param, value), value


def test_an_empty_or_operand_is_as_before():
    assert _filter("status.id", "completed|") == [{"terms": {"status.id.lower": [
        "https://openalex.org/trial-statuses/completed", "https://openalex.org/trial-statuses/"]}}]
    assert _error("phases", "1|") == "Value for param phases must be a number."


def test_another_vocabularys_id_is_unknown():
    assert "is not a trial status" in _error("status.id", "https://openalex.org/study-designs/clinical-trial")


@pytest.mark.parametrize("value", ["1.5", "!9", "1|9", "9.0"])
def test_a_plain_number_outside_the_list_is_caught(value):
    assert "is not a trial phase" in _error("phases", value)


@pytest.mark.parametrize("value", [">4", "<9", "2-9", "!2-9", "-2", "3-", "2 - 9", "3", "3.0", "1 2", ">1 !3", "!1|2"])
def test_ranges_comparisons_and_valid_numbers_are_untouched(value, monkeypatch):
    checked = _filter("phases", value)
    monkeypatch.setattr(fields_dict["phases"], "closed_values", None)
    assert checked == _filter("phases", value)


@pytest.mark.parametrize("value", ["banana", "1|banana", ">=2", "nan", "1_2"])
def test_not_a_number_keeps_its_error(value, monkeypatch):
    checked = _error("phases", value)
    monkeypatch.setattr(fields_dict["phases"], "closed_values", None)
    assert checked == _error("phases", value) and "must be a number" in checked


@pytest.mark.parametrize("param, value, use", [
    ("status.id", "ACTIVE_NOT_RECRUITING", "active-not-recruiting"),
    ("status.id", "!ACTIVE_NOT_RECRUITING", "active-not-recruiting"),
    ("status.id", "trial-statuses/NOT_YET_RECRUITING", "not-yet-recruiting"),
    ("status.id", '"not yet recruiting"', "not-yet-recruiting"),
    ("status.id", "completed|Not yet recruiting", "not-yet-recruiting"),
    ("status.id", "complete", "completed"),
    ("study_designs.id", "meta_analysis", "meta-analysis"),
    ("interventions.type.id", "DIETARY_SUPPLEMENT", "dietary-supplement"),
    ("sponsors.institution.type", "companys", "company"),
])
def test_did_you_mean(param, value, use):
    assert f" Did you mean {param}:{use}? The " in _error(param, value)


@pytest.mark.parametrize("value", ["not yet recruiting", "!not yet recruiting", "Not  yet recruiting"])
def test_a_status_typed_with_spaces_is_looked_up_whole(value):
    message = _error("status.id", value)
    assert message.lower().startswith("'not yet recruiting' is not a trial status. did you mean status.id:not-yet-")


def test_a_list_with_spaces_still_names_the_wrong_one():
    assert _error("status.id", "recruiting banana").startswith("'banana' is not a trial status. The trial")
    assert _filter("status.id", "recruiting completed")


def test_the_plain_values_beside_a_collection_are_checked():
    field = fields_dict["sponsors.institution.type"]
    assert _plain_values_queries(field, fields_dict, ["company"])
    with pytest.raises(APIQueryParamsError, match="'banana' is not an institution type"):
        _plain_values_queries(field, fields_dict, ["company", "banana"])


def test_works_study_designs_is_unchanged():
    assert _filter("study_designs.id", "banana", work_fields) == [
        {"term": {"study_designs.id.lower": "https://openalex.org/study-designs/banana"}}]


def test_trials_still_boot_and_check_while_hidden():   # CLINICAL_TRIALS_PUBLIC=0 drops their lists from the registry
    code = ("from clinical_trials.fields import fields_dict as f; c = f['status.id'].closed_values;"
            "print(c.singular, len(c.valid), len(f['investigators.contributor_roles.id'].closed_values.valid))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         env={**os.environ, "CLINICAL_TRIALS_PUBLIC": "0", "PYTHONPATH": "."})
    assert out.stdout.split("\n")[-2] == "valid value 8 21", out.stderr


# --- OQL: the same values, refused with the same sentence -----------------------------------------------------------

def _oql_errors(param, value, operator="is", negated=False, entity="clinical-trials"):
    leaf = LeafFilter(param, value, operator=operator, is_negated=negated)
    return [(e.type, e.message) for e in validate_oqo(OQO(get_rows=entity, filter_rows=[leaf])).errors]


def test_the_lists_reach_the_validator():   # set on the fields after they're built, before the catalog reads them
    held = {name for name, prop in ENTITY_PROPERTIES["clinical-trials"].items() if prop.closed_values}
    assert held == set(CLOSED)
    for entity, props in ENTITY_PROPERTIES.items():
        assert entity == "clinical-trials" or not any(p.closed_values for p in props.values()), entity


@pytest.mark.parametrize("param, value", [
    *((p, v) for p in NUMBERS for v in (9, "9", 1.5)), *((p, "industry") for p in INSTITUTION_TYPES),
    ("lead_sponsor.type", "companys"),
])
@pytest.mark.parametrize("negated", [False, True])
def test_oql_refuses_an_unknown_value_as_the_url_does(param, value, negated):
    assert _oql_errors(param, value, negated=negated) == [("invalid_value", _error(param, str(value)))]


def test_oql_accepts_every_valid_value():
    for param in NUMBERS:
        for value in (0, 1, 2, 3, 4, "3", 3.0, None):
            assert not _oql_errors(param, value), (param, value)
    for param in INSTITUTION_TYPES:
        assert not _oql_errors(param, None)
        for slug in [v.split("/")[1] for v in _vocabulary(param)] + ["funder"]:
            for form in (slug, f"institution-types/{slug}", f"https://openalex.org/institution-types/{slug}"):
                assert not _oql_errors(param, form) and not _oql_errors(param, form.capitalize()), (param, form)


@pytest.mark.parametrize("operator", [">", ">=", "<", "<="])
def test_oql_comparisons_are_untouched(operator):
    assert not _oql_errors("phases", 9, operator) and not _oql_errors("masking", 9, operator)


def test_oql_collections_and_id_vocabularies_are_untouched():
    assert not _oql_errors("lead_sponsor.type", "col_abc123")
    assert _oql_errors("status.id", "banana") == [
        ("invalid_value", "Value 'banana' is not a valid trial-statuses code for column 'status.id'.")]


def test_oql_on_works_is_unchanged():
    assert not _oql_errors("authorships.institutions.type", "industry", entity="works")


@pytest.mark.parametrize("value, ok", [("9", False), ("3", True), (">= 9", True)])
def test_a_typed_oql_query(value, ok):
    clause = f"phases {value}" if value.startswith(">") else f"phases is {value}"
    assert validate_oqo(parse_oql_to_oqo(f"clinical trials where {clause}")).valid is ok


def test_properties_say_nothing_of_the_lists():
    prop = ENTITY_PROPERTIES["clinical-trials"]["phases"]
    assert "closed_values" not in prop.serialize()
    assert "early phase 1" not in str(render_properties("clinical-trials"))
