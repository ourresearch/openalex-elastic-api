"""Author autocomplete: a whole name that equals an alternative counts as a name match
(oxjob #1088). ES is mocked; the captured function_score is scored by the evaluator in
test_keyword_alternatives, which reads the query exactly as built."""

from tests.unit.test_keyword_alternatives import _run_autocomplete, _score

GOLDIN = {
    "display_name": "Claudia Dale Goldin",
    "display_name_alternatives": ["C. Goldin", "CLAUDIA GOLDIN", "Claudia D. Goldin"],
    "works_count": 345,
}
GOLDING = {"display_name": "Claudia Golding", "works_count": 1}


def _function_score(q):
    body, _ = _run_autocomplete(q, index_name="authors-v22")
    # The authors query sits beside the deleted-author exclusion.
    return next(
        c for c in body["query"]["bool"]["must"] if "function_score" in c
    )


def _rank(q, docs):
    body = {"query": _function_score(q)}
    scored = [(_score(body, d), d["display_name"]) for d in docs]
    return [name for score, name in sorted(
        (pair for pair in scored if pair[0] is not None), reverse=True
    )]


def test_whole_name_that_is_an_alternative_beats_a_longer_name_with_fewer_works():
    assert _rank("Claudia Goldin", [GOLDING, GOLDIN]) == [
        "Claudia Dale Goldin", "Claudia Golding"
    ]
    assert _rank("claudia goldin", [GOLDING, GOLDIN])[0] == "Claudia Dale Goldin"


def test_exact_display_name_still_comes_first():
    namesake = {"display_name": "Claudia Goldin", "works_count": 2}
    assert _rank("Claudia Goldin", [GOLDIN, namesake])[0] == "Claudia Goldin"


def test_partial_alternative_stays_below_a_name_match():
    # "Claudia Gol" is only the start of an alternative: name matches stay above it.
    assert _rank("Claudia Gol", [GOLDIN, GOLDING]) == [
        "Claudia Golding", "Claudia Dale Goldin"
    ]


def test_one_word_alternative_gets_no_lift():
    junk = {
        "display_name": "Ana Perez",
        "display_name_alternatives": ["Smith"],
        "works_count": 5000,
    }
    smith = {"display_name": "Jo Smith", "works_count": 3}
    assert _rank("smith", [junk, smith]) == ["Jo Smith", "Ana Perez"]


def test_alternative_is_not_a_new_way_to_be_selected():
    # Only the tier changes; the candidate query is the four phrase-prefix clauses.
    clauses = _function_score("Claudia Goldin")["function_score"]["query"]["bool"]["should"]
    assert [list(c) for c in clauses] == [["match_phrase_prefix"]] * 4
