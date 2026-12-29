"""Phone numbers are taken out of served trials: investigators' (oxjob #3255), sites', sponsors' and secondary IDs' (#3326)."""
import pytest

from clinical_trials.phones import strip_phones, strip_sure_phones


@pytest.mark.parametrize("raw, served", [
    ("Tel Aviv Sourasky medical Center, Tel Aviv, Israel. Phone: 972-3-6974790",
     "Tel Aviv Sourasky medical Center, Tel Aviv, Israel."),
    ("Poul Erik Buchholtz, MD Telephone: 004578472109", "Poul Erik Buchholtz, MD"),
    ("Telephone: 886-2-23123456 Ext. 65025", ""),
    ("Clinique Pasteur, 45 avenue Lombez, Toulouse 31300, France, Tel. 33 (0)5 62 21 16 99",
     "Clinique Pasteur, 45 avenue Lombez, Toulouse 31300, France"),
    ("Ruhr-Universitat Bochum, Gudrunstr. 56, D-44791 Bochum, Telefon: 0234-509-2311, Telefax: 0234-509-2309",
     "Ruhr-Universitat Bochum, Gudrunstr. 56, D-44791 Bochum"),
    ("011+886+4+22053366#7102", ""),
    ("46873584K", ""),
    ("Cancer Hospital ,Chinese Academy of Mddical Sciences 010-87788701",
     "Cancer Hospital,Chinese Academy of Mddical Sciences"),
])
def test_phones_in_affiliations_are_taken_out(raw, served):
    assert strip_phones(raw) == served


@pytest.mark.parametrize("raw", [
    "Tel Aviv Sourasky Medical Center",
    "University of Cincinnati Cincinnati, OH 45267-0562",
    "University of Nairobi, P.O Box 19676 00202 Nairobi",
    "Gemeinschaftspraxis Hämatologie / Onkologie Im Prüfling 17-19 60389 Frankfurt",
    "Vall d' Hebron Institute of Oncology (VHIO) P. Vall d'Hebron 119-129 08035 Barcelona, Spain",
    "Hospital Universitario Vall d'Hebron Passeig de la Vall d'Hebron 119-129. 08035 Barcelona",
    "Medicine Invention Design, Inc. - IORG0007849 - NPI 1023387701",
    "PMID: 16781897",
    "Klinikum rechts der Isar, Ismaninger Str. 22 81675 München",
])
def test_addresses_and_identifiers_stay(raw):
    assert strip_phones(raw) == raw


@pytest.mark.parametrize("raw, served", [
    ("Jianda Hu, 86-13959169016", "Jianda Hu"),
    ("Ji Jiang, 88068357", "Ji Jiang"),
    ("Alasdair Coles, 01223 762016", "Alasdair Coles"),
    ("Jane(JiEun) Lee, 8227090092", "Jane(JiEun) Lee"),
])
def test_phones_in_names_are_taken_out(raw, served):
    assert strip_phones(raw, min_digits=7) == served


def test_served_record_has_no_investigator_phone():
    from clinical_trials.schemas import ClinicalTrialsSchema
    trial = {"investigators": [{
        "raw_author_name": "Jane(JiEun) Lee, 8227090092",
        "author": {"id": None, "display_name": "Jane(JiEun) Lee, 8227090092"},
        "raw_affiliation_strings": ["Fujian Medical University", "13959169016"],
        "affiliations": [{"raw_affiliation_string": "Tel Aviv, Israel. Phone: 972-3-6974790", "institution_ids": ["x"]},
                         {"raw_affiliation_string": "Telephone: 886-2-23123456 Ext. 65025", "institution_ids": []}],
    }]}
    out = ClinicalTrialsSchema(only=("investigators",)).dump(trial)
    inv = out["investigators"][0]
    assert inv["raw_author_name"] == "Jane(JiEun) Lee"
    assert inv["author"]["display_name"] == "Jane(JiEun) Lee"
    assert inv["raw_affiliation_strings"] == ["Fujian Medical University"]
    assert [a["raw_affiliation_string"] for a in inv["affiliations"]] == ["Tel Aviv, Israel."]
    assert "8227090092" not in str(out) and "6974790" not in str(out) and "23123456" not in str(out)


@pytest.mark.parametrize("raw, served", [
    ("Princess Alexandra Hospital +61(7)5550 1234", "Princess Alexandra Hospital"),
    ("Site Pharmacy, Bangkok 10330, Thailand, Tel 025-550-1234", "Site Pharmacy, Bangkok 10330, Thailand"),
    ("Centro Oncologico, via Roma, 67 - 56126 Pisa Tel. 050-5550123 - Fax. 050-5550124",
     "Centro Oncologico, via Roma, 67 - 56126 Pisa"),
    ("Jean Exemple , Professor 04 55 50 12 34 Ext. +33", "Jean Exemple, Professor Ext. +33"),
    ("Jane Example 5550123456", "Jane Example"),
    ("Psrd Hospital 021-55501234", "Psrd Hospital"),
    ("+86 555 01234567", ""),
])
def test_sure_phones_in_site_and_sponsor_names_are_taken_out(raw, served):
    assert strip_sure_phones(raw) == served


@pytest.mark.parametrize("raw", [
    "1160.25.49012 Boehringer Ingelheim Investigational Site", "205.254.1106 Hospital Gregorio Marañón", "Hs0123 45678",
    "Local Institution - 001-002-003", "Kyushu University Hospital - 123456789", "AMR Mobile- Site Number : 1234567",
    "Tel Aviv Sourasky Medical Center /ID# 123456", "Fairway Medical Clinic (Site 0012), 7324 Telephone Road",
    "Medicine Invention Design, Inc. - IORG0007849 - NPI 1023387701", "Sistema general de regalias (BPIN 2020000100123)",
    "the Danish Medical Research Council (grant number 09-066323/FSS)", "Albertgasse 35/12+13",
])
def test_site_codes_and_registry_numbers_stay(raw):
    assert strip_sure_phones(raw) == raw


@pytest.mark.parametrize("raw", ["2009-016178-33", "GSM-1234567", "IIBSP-TEL-2019-123", "Cell 1234/56", "CDR0000612345", "5550123456"])
def test_secondary_ids_stay(raw):
    assert strip_sure_phones(raw, is_name=False) == raw


def test_served_record_has_no_phone_in_sites_sponsors_or_secondary_ids():
    from clinical_trials.schemas import ClinicalTrialsSchema
    trial = {"sites": [{"raw_institution_name": "Jane Example 5550123456",
                        "institution": {"id": None, "display_name": "Jane Example 5550123456"}},
                       {"raw_institution_name": "+86 555 01234567", "institution": None}],
             "sponsors": [{"raw_institution_name": "Klinika a.s. Tel.: +420 555 012 345",
                           "institution": {"id": "https://openalex.org/I1", "display_name": "Klinika"}, "is_lead": True}],
             "secondary_ids": ["2009-016178-33", "Phone: 55501234/ 5-55 55 55"]}
    out = ClinicalTrialsSchema(only=("sites", "sponsors", "secondary_ids")).dump(trial)
    assert [s["raw_institution_name"] for s in out["sites"]] == ["Jane Example", None]
    assert out["sites"][0]["institution"]["display_name"] == "Jane Example"
    assert out["sponsors"][0]["raw_institution_name"] == "Klinika a.s."
    assert out["sponsors"][0]["institution"]["display_name"] == "Klinika"
    assert out["secondary_ids"] == ["2009-016178-33"]


def test_trial_mesh_groups_are_named():
    """#3860: group_by=mesh.descriptor_ui showed D001943 as its own name; it is looked up like an id."""
    from core.group_by.display_names import get_display_name_mapping, requires_display_name_conversion
    assert requires_display_name_conversion("mesh.descriptor_ui")
    assert requires_display_name_conversion("conditions_mesh.descriptor_ui")
    import core.group_by.display_names as dn
    seen = {}
    real, dn.get_display_names_trial_mesh = dn.get_display_names_trial_mesh, lambda ids, c="default": seen.setdefault("ids", ids) and {}
    try:
        get_display_name_mapping(["D001943"], "conditions_mesh.descriptor_ui")
    finally:
        dn.get_display_names_trial_mesh = real
    assert seen["ids"] == ["D001943"]


def test_trial_aliases_group_on_their_canonical_field():
    """#3860: group_by=author.id answered no groups and cites lowercased ids: they grouped the lowercased copy."""
    from clinical_trials.fields import fields_dict
    assert fields_dict["author.id"].alias == "investigators.author.id"
    assert fields_dict["cites"].alias == "referenced_works"
    assert fields_dict["author.id"].es_field() == "investigators__author__id__lower"   # filters unchanged
