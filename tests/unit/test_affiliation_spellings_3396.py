"""oxjob #3396: in raw affiliation strings one spelling finds the others.

`U.M.R. 5635` found 3 works and `UMR 5635` 2,297 (13 Dec 2026): the index keeps `U.M.R.` as the
token `u.m.r` and `UMR5635` as `umr5635`. No ES.
"""
import json

import pytest

from core.affiliation_spellings import affiliation_spellings
from core.search import SearchOpenAlex

RAW_AFF = "authorships.raw_affiliation_strings"


def _query(terms, field=RAW_AFF, **kwargs):
    return SearchOpenAlex(search_terms=terms, primary_field=field, **kwargs).build_query(skip_citation_boost=True).to_dict()


def _text(terms):
    """The query_string text a search runs."""
    return _query(terms)["bool"]["should"][0]["query_string"]["query"]


@pytest.mark.parametrize("typed, spelled", [
    # with and without periods, either way round, in any case
    ("CNRS", "(CNRS OR C.N.R.S)"),
    ("cnrs", "(cnrs OR c.n.r.s)"),
    ("C.N.R.S.", "(C.N.R.S OR CNRS)"),
    ("C.N.R.S", "(C.N.R.S OR CNRS)"),
    ("UMR", "(UMR OR U.M.R)"),
    ("US", "(US OR U.S)"),
    ("CNRS de la Recherche", "(CNRS OR C.N.R.S) de la Recherche"),
    ("Washington D.C.", "Washington (D.C OR DC)"),
    # a word and its number, apart or joined
    ("UMR 5635", "(((UMR OR U.M.R) AND 5635) OR UMR5635)"),
    ("U.M.R. 5635", "(((U.M.R OR UMR) AND 5635) OR UMR5635)"),
    ("UMR-5635", "(((UMR OR U.M.R) AND 5635) OR UMR5635)"),
    ("UMR5635", '(UMR5635 OR "UMR 5635" OR "U.M.R 5635")'),
    ("U 1234", "((U AND 1234) OR U1234)"),
    ("CNRS, UMR 5635, Montpellier", "(CNRS OR C.N.R.S) (((UMR OR U.M.R) AND 5635) OR UMR5635) Montpellier"),
    # quoted phrases, with and without a distance
    ('"UMR 5635"', '("UMR 5635" OR "U.M.R 5635" OR "UMR5635")'),
    ('"UMR5635"~3', '("UMR5635"~3 OR "UMR 5635"~3 OR "U.M.R 5635"~3)'),
    ('"Laboratoire CNRS"', '("Laboratoire CNRS" OR "Laboratoire C.N.R.S")'),
    # operators: each side is spelled on its own, and NOT takes only the word beside it
    ("CNRS AND Montpellier", "(CNRS OR C.N.R.S) AND Montpellier"),
    ("UMR AND 5635", "(UMR OR U.M.R) AND 5635"),
    ("Montpellier NOT CNRS", "Montpellier NOT ((CNRS OR C.N.R.S))"),
    ("Montpellier NOT UMR 5635", "Montpellier NOT ((UMR OR U.M.R)) 5635"),
    ("(CNRS OR Grenoble) Montpellier", "( (CNRS OR C.N.R.S) OR Grenoble ) Montpellier"),
    # a wildcard keeps its word; its neighbour is spelled
    ("process* UMR", "process* (UMR OR U.M.R)"),
])
def test_spellings(typed, spelled):
    assert affiliation_spellings(typed) == spelled


@pytest.mark.parametrize("typed", [
    "", "&", "北京大学", "Universität", "Ph.D.", "the university of", "Montpellier",
    "process*", "UMR~1", "UMR_S", "Plasm’Innov", "L'UMR", "a\\b", "5635", "v1.2.3",
    '"CNRS*"', '"CNRS"~3~"Lyon"',
    "Paris", "Lab", "Univ", "de la", "Portland, OR, USA.gov", "University of Oregon, Eugene, OR",
    "IN THE", "in 2020", "O.R.", "A.N.D.", "N.O.T.", "I.N.",  # stop words are never abbreviations
    "Eugene,OR,USA", "Lyon-AND-Paris",  # no operator is made out of a word's punctuation
    "1,234", "1;5",  # the tokenizer keeps a number's comma
    "NOT " + "-".join(["CNRS"] * 13),
    # a pasted address already says how it is written
    "CNRS UMR 5635 ENSCM UM2 cc047 Place Eugene Bataillon F 34095 Montpellier Cedex France",
])
def test_left_as_typed(typed):
    assert affiliation_spellings(typed) is None


def test_a_word_is_never_lost():
    """The typed spelling is always one of the forms, so a search can only find more."""
    for typed in ("CNRS", "UMR 5635", "UMR5635", "U.S. Navy", '"EA 1234"'):
        out = affiliation_spellings(typed)
        for word in typed.strip('"').split():
            assert word.rstrip(".") in out


def test_long_phrase_is_capped():
    out = affiliation_spellings('"CNRS UMR 5635 ENSCM UM INRA IRD CEA Lyon Paris"')
    forms = out.strip("()").split(" OR ")
    assert len(forms) <= 16 and forms[0] == '"CNRS UMR 5635 ENSCM UM INRA IRD CEA Lyon Paris"'


def test_phrase_forms_have_a_hard_cap():
    out = affiliation_spellings('"' + " ".join(f"UMR{n}" for n in range(1, 13)) + '"')
    assert len(out.strip("()").split(" OR ")) == 16


def test_a_very_long_list_runs_as_typed():
    def codes(n):
        return " OR ".join(f'"UMR {5000 + i}"' for i in range(n))
    assert affiliation_spellings(codes(200)) is not None
    assert affiliation_spellings(codes(1000)) is None


def test_the_state_of_oregon_is_not_an_operator():
    assert _text("Eugene,OR,USA") == "Eugene,OR,USA"
    assert affiliation_spellings("Portland, OR, USA") == "Portland, OR, (USA OR U.S.A)"
    assert "O.R" in _text("O.R. CNRS") and " OR OR" not in _text("O.R. CNRS")


@pytest.mark.parametrize("typed, run", [
    ("Univ -Paris AND Sorbonne", "Univ \\-Paris AND Sorbonne"),
    ("CNRS OR UMR 5635 AND Grenoble",
     "(CNRS OR C.N.R.S) OR ((((UMR OR U.M.R) AND 5635) OR UMR5635) AND Grenoble)"),
    ("CNRS NOT (UMR 5635 OR Grenoble)",
     "(CNRS OR C.N.R.S) NOT ( (((UMR OR U.M.R) AND 5635) OR UMR5635) OR Grenoble )"),
    ("CNRS NOT UMR-5635 Grenoble", "(CNRS OR C.N.R.S) NOT ((((UMR OR U.M.R) AND 5635) OR UMR5635)) Grenoble"),
])
def test_operators_in_the_text_that_runs(typed, run):
    """After the cleaner, which writes AND-before-OR as parentheses."""
    assert _text(typed) == run


def test_the_search_runs_the_spellings():
    assert _text("UMR 5635") == "(((UMR OR U.M.R) AND 5635) OR UMR5635)"
    # three letters took another path, which must spell them too
    assert _text("UMR") == "(UMR OR U.M.R)"
    # the cleaner still runs: an unpaired quote, and the OR of two abbreviations
    assert _text('CNRS "UMR') == "(CNRS OR C.N.R.S) (UMR OR U.M.R)"
    assert _text("CNRS OR INSERM") == "(CNRS OR C.N.R.S) OR (INSERM OR I.N.S.E.R.M)"
    # the typed text is still the phrase that ranks first
    assert _query("UMR 5635")["bool"]["should"][1] == {"match_phrase": {RAW_AFF: {"query": "UMR 5635", "boost": 2}}}


def test_not_excludes_both_spellings():
    q = _query("NOT C.N.R.S.")
    assert "(C.N.R.S OR CNRS)" in json.dumps(q["bool"]["must_not"])


def test_unspelled_searches_run_as_before():
    assert _text("Montpellier") == "Montpellier"
    assert "query_string" not in json.dumps(_query("Lab"))
    assert "query_string" not in json.dumps(_query("5G"))


@pytest.mark.parametrize("field", ["display_name", "abstract", "display_name.no_stem", "authorships.raw_author_name"])
def test_only_affiliation_strings(field):
    """In a title `U.S.` without periods is the word "us". Other fields add only the dotted
    spelling of a plain abbreviation (oxjob #3640, core/search.py acronym_spelling)."""
    body = json.dumps(_query("UMR 5635 study", field=field))
    assert "(UMR OR U.M.R)" not in body and "UMR5635" not in body
    assert "US " not in json.dumps(_query("U.S. study", field=field))
