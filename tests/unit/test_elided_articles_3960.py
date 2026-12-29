"""WORKS_ELIDED_ARTICLES=elided (oxjob #3960): in a request filtered to French, Italian or Catalan, a bare word of a
stemmed works search also finds itself behind an elided article. Any other request: the query as before."""
import json
import re
import sys
import unicodedata

import pytest
from elasticsearch_dsl import MultiSearch, Search
from elasticsearch_dsl.response import Response

from core import elided_articles, keyword_search as ks, search_variants
from core.cursor import read_mark
from core.elided_articles import ARTICLES, MAX_FORMS, filter_languages, forms, row_languages, within
from core.fields import SearchField
from core.filters_view import filter_records_filters_view
from core.group_by.custom_results import search_and_filter
from core.search import SearchOpenAlex, full_search_query, scoped_search_query, works_keyword_search_query
from query_translation.oqo import BranchFilter, LeafFilter
from works.fields import fields_dict

K = "https://openalex.org/keywords/"
SETTINGS = search_variants.settings


@pytest.fixture(autouse=True)
def elided(monkeypatch):
    monkeypatch.setattr(ks, "lookup", lambda spans, standalone=(): {
        s: [K + "education"] if s.lower() == "éducation" else [] for s in spans})
    ks.keyword_record.cache_clear()
    for name, value in (("WORKS_SEARCH_SHAPE", "today"), ("WORKS_SEARCH_SPELLINGS", "copies"),
                        ("WORKS_ELIDED_ARTICLES", "elided"), ("CITATION_SCALING", "sat"),
                        ("CITATION_MAX_BOOST", 0.5), ("CITATION_PIVOT", 100)):
        monkeypatch.setattr(SETTINGS, name, value, raising=False)
    yield
    ks.keyword_record.cache_clear()


@pytest.fixture(params=[("today", "copies"), ("lean", "folded")], ids=["today", "lean+folded"])
def shape(request, monkeypatch):
    monkeypatch.setattr(SETTINGS, "WORKS_SEARCH_SHAPE", request.param[0])
    monkeypatch.setattr(SETTINGS, "WORKS_SEARCH_SPELLINGS", request.param[1])


def group(word, lang="fr"):
    return f"({word} OR " + " OR ".join(f"{a}'{word}" for a in ARTICLES[lang]) + ")"


def text(q, scope="title_and_abstract", kind="default"):
    return scoped_search_query(q, scope, kind, skip_citation_boost=True).to_dict()


def broad(q, kind="default"):
    return works_keyword_search_query(q, kind, with_fulltext=True, skip_citation_boost=True).to_dict()


def abstract(q):
    return SearchOpenAlex(q, primary_field="abstract", works_text=True, alternate_titles=True).build_query().to_dict()


def bodies(q, kind="default"):
    return [text(q, "title", kind), text(q, kind=kind), text(q, "title_abstract_keywords", kind), broad(q, kind)] + (
        [abstract(q)] if kind == "default" else [])


def in_french(build, *args):
    with within(["fr"]):
        return build(*args)


def query_strings(body):
    if isinstance(body, dict):
        return [body["query_string"]["query"]] if "query_string" in body else query_strings(list(body.values()))
    return [q for x in body for q in query_strings(x)] if isinstance(body, list) else []


# ---------- the forms ----------

@pytest.mark.parametrize("word", ["éducation", "histoire", "Œuvre", "avant-garde", "yeuse", "État"])
def test_a_word_starting_with_a_vowel_or_h_takes_every_article(word):
    assert in_french(forms, word) == [f"{a}'{word}" for a in ARTICLES["fr"]]


@pytest.mark.parametrize("word", ["santé", "or", "on", "an", "On", "AND", "OR", "NOT", "in-vitro", "án", "ìn-vitro", "a", "é", "h1n1",
                                  "l'éducation", "éducation/santé", "-éducation", "éducation-", "", ",", "e.g"])
def test_words_that_take_none(word):
    assert in_french(forms, word) == []


def test_forms_are_composed_and_drop_punctuation():
    for typed in (unicodedata.normalize("NFD", "éducation"), "éducation,", ";éducation:", "éducation!"):
        assert in_french(forms, typed)[0] == "l'éducation"


def test_each_language_has_its_articles():
    assert forms("éducation") == []
    with within(["it"]):
        assert "dell'università" in forms("università")
    with within(["ca"]):
        assert forms("educació") == [f"{a}'educació" for a in ("l", "d")]
    with within(["fr", "it"]):
        both = forms("arte")
    assert len(both) == len(set(both)) and set(both) == {f"{a}'arte" for a in ARTICLES["fr"] + ARTICLES["it"]}


# ---------- the language filter ----------

@pytest.mark.parametrize("value, languages", [
    ("fr", ("fr",)), ("FR", ("fr",)), ("it|fr", ("fr", "it")), (' "ca" | fr', ("fr", "ca")),
    ("https://openalex.org/languages/fr", ("fr",)), ("languages/it|languages/ca", ("it", "ca")),
    ("fr|en", ()), ("!fr", ()), ("!fr|it", ()), ("en", ()), ("null", ()), ("", ()), ("fr|", ()), ("fr it", ()),
])
def test_languages_of_a_filter(value, languages):
    assert filter_languages([{"is_oa": "true"}, {"language": value}]) == languages


def test_languages_of_no_or_several_filters():
    assert filter_languages(None) == filter_languages([]) == filter_languages([{"title.search": "fr"}]) == ()
    assert filter_languages([{"language": "!en"}, {"language": "fr"}]) == ("fr",)


def leaf(value, **kw):
    return LeafFilter("language", value, **kw)


@pytest.mark.parametrize("rows, languages", [
    (None, ()), ([leaf("fr")], ("fr",)), ([leaf("languages/fr")], ("fr",)), ([leaf("en")], ()), ([leaf(None)], ()),
    ([leaf("fr", is_negated=True)], ()), ([leaf("fr", operator="has")], ()),
    ([BranchFilter("or", [leaf("it"), leaf("fr")])], ("fr", "it")),
    ([BranchFilter("or", [leaf("ca"), BranchFilter("or", [leaf("it"), leaf("fr")])])], ("fr", "it", "ca")),
    ([BranchFilter("or", [leaf("it"), leaf("en")])], ()),
    ([BranchFilter("or", [leaf("it"), leaf("fr", is_negated=True)])], ()),
    ([BranchFilter("or", [leaf("fr"), LeafFilter("type", "article")])], ()),
    ([BranchFilter("or", [leaf("fr"), BranchFilter("and", [leaf("it"), LeafFilter("type", "article")])])], ()),
    ([BranchFilter("or", [leaf("it")], is_negated=True)], ()),
    ([BranchFilter("and", [LeafFilter("type", "article"), leaf("fr")])], ("fr",)),
    ([BranchFilter("and", [leaf("fr")], is_negated=True)], ()),
])
def test_languages_of_an_oqo(rows, languages):
    assert row_languages(rows) == languages


# ---------- unchanged ----------

SEARCHES = ["éducation", "énergie renouvelable", "éducation AND santé", "santé NOT éducation", "NOT éducation",
            '"politique publique" AND éducation', "l'école et éducation", "US AND éducation", "CO2 éducation"]


@pytest.mark.parametrize("q", SEARCHES)
def test_switch_off_or_no_language_is_byte_identical(shape, monkeypatch, q):
    no_language = bodies(q)
    assert in_french(bodies, q) != no_language
    monkeypatch.setattr(SETTINGS, "WORKS_ELIDED_ARTICLES", "off")
    assert json.dumps(bodies(q)) == json.dumps(no_language) == json.dumps(in_french(bodies, q))


@pytest.mark.parametrize("q", ['"éducation nationale"', '"éducation" AND "histoire"', "santé publique", "or",
                               'éducation "nationale', '"droit éducation"~3 AND santé'])
def test_searches_with_no_bare_word_to_elide_are_unchanged(shape, q):
    assert in_french(bodies, q) == bodies(q)


@pytest.mark.parametrize("q", ["éducation", "éducation AND santé", "éduc* AND histoire", "éducation*"])
def test_exact_and_wildcard_searches_are_unchanged(shape, q):
    assert in_french(bodies, q, "exact") == bodies(q, "exact")


def field_query(param, q):
    field = fields_dict[param]
    assert isinstance(field, SearchField)
    field.value = q
    return field.build_query().to_dict()


@pytest.mark.parametrize("q", ["éducation", "éducation AND santé"])
def test_names_affiliations_and_other_indexes_are_unchanged(shape, q):
    for param in ("raw_author_name.search", "raw_affiliation_strings.search"):
        assert in_french(field_query, param, q) == field_query(param, q)
    for index in ("authors", "sources", "institutions", "topics", "awards", "funders", "keywords"):
        assert in_french(full_search_query, index, q) == full_search_query(index, q)
    assert in_french(field_query, "title.search", q) != field_query("title.search", q)


# ---------- the forms written in ----------

def without_query_strings(node):
    if isinstance(node, list):
        return [without_query_strings(child) for child in node]
    if not isinstance(node, dict):
        return node
    if {"query_string", "multi_match"} & set(node) or "operator" in str(node.get("match", "")) and "boost" not in str(node):
        return "all words"
    return {key: without_query_strings(child) for key, child in node.items()}


@pytest.mark.parametrize("scope", ["title", "title_and_abstract"])
def test_a_plain_search_asks_for_all_words_with_their_forms_and_keeps_the_rest(shape, scope):
    typed, elided = text("énergie renouvelable", scope), in_french(text, "énergie renouvelable", scope)
    assert query_strings(elided) == [group("énergie") + " renouvelable"]  # other titles keep the typed words
    assert without_query_strings(elided) == without_query_strings(typed)  # the score boosts stay on the typed words


def test_words_may_still_match_in_different_fields(shape):
    def clauses(node):
        if isinstance(node, list):
            return [c for child in node for c in clauses(child)]
        return ([node["query_string"]] if "query_string" in node else clauses(list(node.values()))) if isinstance(node, dict) else []
    for q in ("éducation socio-économique rurale", "énergie renouvelable solaire"):
        for scope in ("title_and_abstract", "title_abstract_keywords"):
            found = clauses(in_french(text, q, scope))
            assert found and all(c["type"] == "cross_fields" for c in found)


@pytest.mark.parametrize("q, written", [
    ("éducation AND santé", group("éducation") + " AND santé"),
    ("santé NOT éducation", "santé NOT " + group("éducation")),
    ("(éducation OR santé) AND histoire", f"({group('éducation')} OR santé) AND {group('histoire')}"),
    ('"école publique" éducation', '"école publique" ' + group("éducation")),
    ("éducation! AND santé", group("éducation").replace("(éducation", "(éducation\\!") + " AND santé"),
    ("santé/éducation AND histoire", f"santé {group('éducation')} AND {group('histoire')}"),
])
def test_boolean_search(shape, q, written):
    assert query_strings(in_french(text, q)) == [written, query_strings(text(q))[1]]  # other titles keep the typed words


@pytest.mark.parametrize("q, written", [
    ("f() éducation && santé", "f " + group("éducation") + " santé"),   # none of it query syntax in a plain search
    ("santé (NOT éducation)", "santé not " + group("éducation")),
    ("éducation || santé", group("éducation") + " santé"),
])
def test_a_plain_search_stays_plain_words(q, written):
    assert [re.sub(r"\s+", " ", s) for s in query_strings(in_french(text, q))] == [written]


@pytest.mark.parametrize("operand", ["éducation", "(éducation OR santé)"])
def test_a_negated_search_is_the_complement(shape, operand):
    for q in (f"NOT {operand}", f"(NOT {operand})"):
        body = in_french(text, q)
        if "should" in body["bool"]:  # lean reads `(NOT x)` as plain words and adds its optional boosts, as before
            body = body["bool"]["must"][0]
        assert body == {"bool": {"must": [{"match_all": {}}], "must_not": [
            in_french(lambda: SearchOpenAlex(operand, secondary_field="abstract", combine_fields=True, works_text=True,
                                             alternate_titles=True, lean_boosts=False).build_query(True).to_dict())]}}


def test_other_spellings_keep_the_forms(shape):
    for q in ("CO2 AND éducation", "US AND éducation", "CO2! AND éducation", "l'école AND éducation"):
        written = query_strings(in_french(text, q))
        with_forms = [s for s in written if "d'éducation" in s]
        assert with_forms and len(with_forms) * 2 == len(written)  # the other half: other titles, on the typed words
        assert not any("’éducation" in s for s in written)
    assert any('"CO 2"' in s and "l'éducation" in s for s in query_strings(in_french(text, "CO2 éducation")))
    assert "U.S." in json.dumps(in_french(text, "US AND éducation"))


def test_a_long_text_gets_no_forms(shape):
    words = MAX_FORMS // len(ARTICLES["fr"])
    for join in (" ", " AND "):
        fits, too_long = join.join(["éducation"] * words), join.join(["éducation"] * (words + 1))
        assert in_french(text, fits) != text(fits)
        assert in_french(bodies, too_long) == bodies(too_long)


@pytest.mark.parametrize("q, start", [("éducation AND santé", ""), ("santé NOT éducation", "santé NOT "),
                                      ("CO2! AND éducation", "")])
def test_keywords_are_still_written_in(shape, q, start):
    main = query_strings(in_french(text, q, "title_abstract_keywords"))[0]
    assert start + f'({group("éducation")} OR keywords.id:"{K}education")' in main


def test_the_plain_keyword_rule_elides_its_words_too(shape):
    body = in_french(text, "éducation histoire", "title_abstract_keywords")
    if SETTINGS.WORKS_SEARCH_SHAPE != "lean":  # the text query stands beside the rule
        body = body["bool"]["must"][0]["bool"]["should"][1]
    written = query_strings(body)  # lean: the rule alone, as for typed words
    assert len(written) == 2 and "display_name:(l'éducation OR d'éducation)" in written[0] and "(histoire OR" in written[1]
    assert "alternate_titles" not in str(written)


@pytest.mark.parametrize("q", ["éducation histoire", "éducation AND histoire", "santé NOT éducation", "CO2 AND éducation"])
def test_the_forms_ask_title_and_abstract_alone_with_their_weights(shape, q):
    def clauses(node):
        if isinstance(node, list):
            return [c for child in node for c in clauses(child)]
        return ([node["query_string"]] if "query_string" in node else clauses(list(node.values()))) if isinstance(node, dict) else []
    found = [c for c in clauses(in_french(broad, q)) if "'éducation" in c["query"]]
    assert any("fulltext" in str(c.get("fields")) for c in found)
    for c in found:
        if not any(f.startswith(("fulltext", "alternate_titles")) for f in c["fields"]):
            assert group("éducation") in c["query"]  # another spelling never reads full text: no field to name
            continue
        own = " OR ".join(f"{name}:(l'éducation OR d'éducation){boost and '^' + boost}" for name, _, boost in
                          (f.partition("^") for f in c["fields"] if not f.startswith(("fulltext", "alternate_titles"))))
        assert f"(éducation OR {own})" in c["query"]


# ---------- the doors ----------

def test_group_by_sub_searches(shape):
    def body(language):
        params = {"search": "éducation", "filters": [{"title.search": "histoire"}, {"language": language}]}
        return json.dumps(search_and_filter(fields_dict, "works", params).to_dict(), ensure_ascii=False)
    assert "l'éducation" in body("fr") and "l'histoire" in body("fr") and "l'" not in body("fr|en")
    assert elided_articles.languages() == ()


def test_filters_view(shape):
    def body(language):
        ms, _ = filter_records_filters_view(
            fields_dict, [{"language": language}, {"title.search": "éducation"}], MultiSearch(index="works"), "works")
        return json.dumps(ms.to_dict(), ensure_ascii=False)
    assert "l'éducation" in body("fr") and "l'éducation" not in body("en")


@pytest.fixture
def sent(monkeypatch):
    # other test files leave a stub in sys.modules["settings"]; the OQL door imports it per request
    monkeypatch.setitem(sys.modules, "settings", SETTINGS)
    out = []

    def execute(search, *a, **kw):
        body = search.to_dict()
        out.append(body)
        hits = [{"_index": "works", "_id": f"W{i}", "_score": 9.5, "_source": {"id": f"https://openalex.org/W{i}"},
                 "sort": [9.5, i, f"https://openalex.org/W{i}"]} for i in range(1, body.get("size", 10) + 1)]
        return Response(search, {"took": 1, "timed_out": False,
                                 "hits": {"total": {"value": 99, "relation": "eq"}, "hits": hits}})
    monkeypatch.setattr(Search, "execute", execute)
    return out


def searches(node):
    """Every search clause of a body, with whether it is negated: the doors differ, as before, only in how they AND
    them with the language and the default view."""
    def walk(node, negated):
        if isinstance(node, list):
            return [found for child in node for found in walk(child, negated)]
        if not isinstance(node, dict):
            return []
        if "function_score" in node:
            return [[negated, node]]
        return [found for key, child in node.items() for found in walk(child, negated != (key == "must_not"))]
    return sorted(walk(node, False), key=json.dumps)


@pytest.mark.parametrize("rest, oql", [
    ("title.search:éducation", "title has (éducation)"),
    ("title_and_abstract.search:énergie renouvelable", "title/abstract has (énergie renouvelable)"),
    # OQL runs each side of its `and` on its own, so its twin is two filters
    ("title_and_abstract.search:éducation,title_and_abstract.search:santé", "title/abstract has (éducation and santé)"),
    ("title.search:!éducation", "title does not have (éducation)"),
])
@pytest.mark.parametrize("languages, oql_languages", [("fr", "fr"), ("fr|it", "(fr or it)")])
def test_rest_and_oql_send_one_query(client, sent, shape, rest, oql, languages, oql_languages):
    for url in (f"/works?filter=language:{languages},{rest}",
                f"/?oql=works where language is {oql_languages} and {oql}"):
        r = client.get(url)
        assert r.status_code == 200, r.data[:500]
    rest_body, oql_body = (json.dumps(searches(b["query"]), ensure_ascii=False) for b in sent)
    assert "l'éducation" in rest_body or "l'énergie" in rest_body
    assert rest_body == oql_body


@pytest.mark.parametrize("url", ["/works?filter=language:fr,title.search:éducation&per_page=1&cursor=",
                                 "/?oql=works where language is fr and title has (éducation)&per_page=1&cursor="])
def test_a_walk_keeps_the_query_it_began_with(client, sent, monkeypatch, url):
    def page(cursor, setting):
        monkeypatch.setattr(SETTINGS, "WORKS_ELIDED_ARTICLES", setting)
        r = client.get(url + cursor.replace("+", "%2B"))
        assert r.status_code == 200, r.data[:500]
        return r.json["meta"]["next_cursor"], "l'éducation" in json.dumps(sent[-1], ensure_ascii=False)

    old, was_elided = page("*", "off")
    assert not was_elided and read_mark(old) == ""
    assert page(old, "elided")[1] is False
    new, was_elided = page("*", "elided")
    assert was_elided and read_mark(new) == "elided"
    assert page(new, "off")[1] is True
