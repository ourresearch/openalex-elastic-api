"""oxjob #4051: an author is found by surname and joined initials (`Montine TJ`) and with a degree or title.

Profiles hold `T. J. Montine`, never the word `TJ`, and no `MD`; every typed word had to match. No ES here.
"""
import json

import pytest
from elasticsearch_dsl import Search

from autocomplete.full import build_full_search_query
from autocomplete.shared import author_initials_query
from core.author_names import author_name_spellings, initials_spellings, without_titles
from core.search import SearchOpenAlex, full_search_query


@pytest.mark.parametrize("typed", ["Montine TJ", "Montine, TJ", "TJ Montine", "Montine T.J.", "Montine T. J.", "T J Montine"])
def test_initials_every_way(typed):
    every_way = {"T J Montine", "Montine T J", "T.J. Montine", "Montine T.J."}
    assert set(initials_spellings(typed)) == every_way - {typed}


@pytest.mark.parametrize(
    "typed, first",
    [
        ("van der Berg JA", "J A van der Berg"),
        ("J.-P. Serre", "J P Serre"),
        ("Cho C-H", "C H Cho"),
        ("Wong MYM", "M Y M Wong"),
        ("Левшин АИ", "А И Левшин"),
        ("MS Swaminathan", "M S Swaminathan"),
        ("LI X U", "X U LI"),
        ("MONTINE TJ", "T J MONTINE"),
        ("García López, MA", "M A García López"),
        ("Rahman MD", "M D Rahman"),
    ],
)
def test_initials_first_spelling(typed, first):
    assert initials_spellings(typed)[0] == first


@pytest.mark.parametrize(
    "typed", ["Albert Einstein", "T Montine", "Montine T", "LI XU", "A B", "M. G. R.", "TJ", "", "Hair J F Jr", "Xu Li", "Smith Jr"]
)
def test_no_initials(typed):
    assert initials_spellings(typed) == []


@pytest.mark.parametrize(
    "typed, name",
    [
        ("Carlos L. Arteaga, MD", "Carlos L. Arteaga"),
        ("Ellie Guardino, M.D., PhD.", "Ellie Guardino"),
        ("Bolli Rolf, MD,PhD", "Bolli Rolf"),
        ("Haitham Adarbah PhD", "Haitham Adarbah"),
        ("DR. Ingrid Vos", "Ingrid Vos"),
        ("Loïc LEGRIS, Dr", "Loïc LEGRIS"),
        ("Prof. Dr. Jan de Boer", "Jan de Boer"),
        ("Montine TJ, MD", "Montine TJ"),
        # Names, not titles
        ("Yo-Yo Ma", "Yo-Yo Ma"),
        ("García López, MA", "García López, MA"),
        ("Kim DO", "Kim DO"),
        ("Abdul Rahman Md", "Abdul Rahman Md"),
        ("Rahman MD", "Rahman MD"),
        ("MS Swaminathan", "MS Swaminathan"),
        ("Dr Smith", "Dr Smith"),
        ("Norman Foster Ramsey Jr.", "Norman Foster Ramsey Jr."),
        ("", ""),
    ],
)
def test_without_titles(typed, name):
    assert without_titles(typed) == name


def test_a_degree_that_may_be_initials():
    name, spellings = author_name_spellings("de Vries MD")
    assert name == "de Vries" and "M D de Vries" in spellings


@pytest.mark.parametrize("typed", [", ;", ",", ".", "MD", "Dr.", "Dr. " * 500 + "Ingrid Vos", "王伟", "- TJ", "x" * 5000])
def test_odd_input(typed):
    name, spellings = author_name_spellings(typed)
    assert name == " ".join(typed.split()) and spellings == []


def _body(typed):
    return full_search_query("authors-v23", typed, skip_citation_boost=True).to_dict()


def test_initials_only_beside_the_surname():
    typed, *others = _body("Montine TJ")["dis_max"]["queries"]
    assert json.dumps(typed).count('"Montine TJ"') == 2  # every word, and as a phrase: as before
    assert len(others) == 4
    for other in others:
        (phrase,) = other["bool"]["must"]
        assert phrase["multi_match"]["type"] == "phrase"


def test_a_name_without_its_degree_is_searched_as_if_typed():
    typed, bare = _body("Carlos L. Arteaga, MD")["dis_max"]["queries"]
    assert bare == _body("Carlos L. Arteaga")
    assert json.dumps(typed) == json.dumps(bare).replace("Arteaga", "Arteaga, MD")


@pytest.mark.parametrize("typed", ["Albert Einstein", '"Montine TJ"', "Montine TJ OR Hazen SL", "Montin* TJ"])
def test_other_searches_unchanged(typed):
    assert "dis_max" not in json.dumps(_body(typed))


def test_display_name_search_reads_only_display_name():
    body = json.dumps(SearchOpenAlex(search_terms="Montine TJ", is_author_name_query=True).build_query().to_dict())
    assert '"T J Montine"' in body and "display_name_alternatives" not in body


@pytest.mark.parametrize("index", ["institutions", "topics-v5", "works", "funders-v3"])
def test_other_entities_unchanged(index):
    assert '"T J Montine"' not in json.dumps(full_search_query(index, "Montine TJ").to_dict())


@pytest.mark.parametrize(
    "typed, kind", [("Greenberg ME", "match_phrase"), ("Greenberg M. E.", "match_phrase"), ("ME Greenb", "match_phrase_prefix")]
)
def test_autocomplete_initials_after_a_whole_surname(typed, kind):
    (first, *_) = author_initials_query(typed, initials_spellings(typed)).to_dict()["bool"]["should"]
    assert first == {kind: {"display_name.folded": "M E " + ("Greenb" if typed.endswith("b") else "Greenberg")}}


def test_full_autocomplete():
    def body(q):
        return json.dumps(build_full_search_query(q, Search(), "-works_count").to_dict())

    assert '"T J Montine"' in body("Montine TJ") and "authors-v23" in body("Montine TJ")
    assert '"Ingrid V"' in body("Dr. Ingrid V") and "authors-v23" in body("Dr. Ingrid V")
    assert "authors-v23" not in body("Albert Ein")
