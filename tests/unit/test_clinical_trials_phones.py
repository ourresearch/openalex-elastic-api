"""Investigators' phone numbers are taken out of served trials (oxjob #3255, from #3860's check)."""
import pytest

from clinical_trials.phones import strip_phones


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
