"""Awards `amounts_by_year` (oxjob #2326 decision 6, walden Nightly Grants): returned only, no filter, sort or group_by.

An NIH project lists its funded year records [{year, amount, currency, funder_award_id}], adding up to `amount` when it shows
one; every other award serves []. No ES needed: these dump documents through the schema."""
from awards.fields import fields_dict
from awards.schemas import AwardsSchema
from core.properties import get_selectable_fields

YEARS = [{"year": 2011, "amount": 200.0, "currency": "USD", "funder_award_id": "1r01ca000001-01"},
         {"year": 2012, "amount": 50.0, "currency": "USD", "funder_award_id": "3r01ca000001-02s1"},
         {"year": 2012, "amount": 300.0, "currency": "USD", "funder_award_id": "5r01ca000001-02"}]


def test_an_nih_project_serves_its_years_as_stored():
    doc = {"id": "https://openalex.org/G1", "amount": 550.0, "currency": "USD", "amounts_by_year": YEARS}
    award = AwardsSchema(only=("id", "amount", "amounts_by_year")).dump(doc)
    assert award["amounts_by_year"] == YEARS
    assert sum(y["amount"] for y in award["amounts_by_year"]) == award["amount"]


def test_a_year_with_no_published_cost_or_no_known_year_keeps_its_keys():
    doc = {"id": "https://openalex.org/G2", "amounts_by_year": [{"year": 2005, "amount": None, "currency": "USD", "funder_award_id": "z01"},
                                                                 {"amount": 70.0, "currency": "USD", "funder_award_id": "5u01"}]}
    years = AwardsSchema(only=("id", "amounts_by_year")).dump(doc)["amounts_by_year"]
    assert years == [{"year": 2005, "amount": None, "currency": "USD", "funder_award_id": "z01"},
                     {"year": None, "amount": 70.0, "currency": "USD", "funder_award_id": "5u01"}]


def test_every_other_award_and_a_document_not_yet_resent_serve_an_empty_list():
    assert AwardsSchema(only=("id", "amounts_by_year")).dump({"id": "https://openalex.org/G3"})["amounts_by_year"] == []
    assert AwardsSchema(only=("id", "amounts_by_year")).dump({"id": "https://openalex.org/G4", "amounts_by_year": []})["amounts_by_year"] == []


def test_amount_stays_a_number_and_the_list_is_returned_only():
    assert type(AwardsSchema._declared_fields["amount"]).__name__ == "Float"
    assert "amounts_by_year" in get_selectable_fields("awards")
    assert not any(k.startswith("amounts_by_year") for k in fields_dict)      # no filter, sort or group_by yet
