"""A date field answers both halves of "is there a date": null and !null (oxjob #3265)."""
import pytest

from clinical_trials.fields import fields_dict
from core.fields import DateField


def _q(param, value):
    field = DateField(param=param)
    field.value = value
    return field.build_query().to_dict()


def test_null_and_not_null():
    assert _q("start_date", "null") == {"bool": {"must_not": [{"exists": {"field": "start_date"}}]}}
    assert _q("start_date", "!null") == {"exists": {"field": "start_date"}}


@pytest.mark.parametrize("param", ["registration_date", "registration_year"])
def test_a_trial_with_no_registration_date_can_be_found_and_left_out(param):
    field = fields_dict[param]
    for value, found in (("null", False), ("!null", True)):
        field.value = value
        got = field.build_query().to_dict()
        assert (got == {"exists": {"field": param}}) == found


def test_a_swiss_number_names_its_registry():
    from clinical_trials.contract import registry_lookup
    assert registry_lookup("SNCTP000005503") == ("humres", "SNCTP000005503")
    assert registry_lookup("2016-004230-20")[0] == "eudract"   # France files under EU numbers: never read as France's
