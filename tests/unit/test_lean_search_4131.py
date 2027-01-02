"""WORKS_SEARCH_SHAPE=lean and WORKS_SEARCH_SPELLINGS=folded (oxjob #4131): the same works for less Elasticsearch
work. Both off = every body as before; a cursor walk keeps the query it started with."""
import hashlib
import json
import sys

import pytest
from elasticsearch_dsl import Search
from elasticsearch_dsl.response import Response
from flask import Flask

from core import keyword_search as ks
from core import rerank, search_variants
from core.cursor import decode_cursor, encode_cursor, read_mark
from core.search import full_search_query, scoped_search_query, works_keyword_search_query

K = "https://openalex.org/keywords/"
KW = {"climate change", "us", "co2", "&"}


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(ks, "lookup", lambda spans, standalone=(): {
        s: [K + s.lower().replace(" ", "-")] if s.lower() in KW else [] for s in spans})
    ks.keyword_record.cache_clear()
    for name, value in (("WORKS_SEARCH_SHAPE", "today"), ("WORKS_SEARCH_SPELLINGS", "copies"),
                        ("CITATION_SCALING", "sat"), ("CITATION_MAX_BOOST", 0.5), ("CITATION_PIVOT", 100)):
        monkeypatch.setattr(search_variants.settings, name, value, raising=False)
    yield
    ks.keyword_record.cache_clear()


@pytest.fixture
def lean(monkeypatch):
    monkeypatch.setattr(search_variants.settings, "WORKS_SEARCH_SHAPE", "lean")


@pytest.fixture
def folded(monkeypatch):
    monkeypatch.setattr(search_variants.settings, "WORKS_SEARCH_SPELLINGS", "folded")


def text(q, scope="title_and_abstract", kind="default"):
    return scoped_search_query(q, scope, kind, skip_citation_boost=True).to_dict()


def broad(q, kind="default"):
    return works_keyword_search_query(q, kind, with_fulltext=True, skip_citation_boost=True).to_dict()


def query_strings(body):
    if isinstance(body, dict):
        return [body["query_string"]] if "query_string" in body else query_strings(list(body.values()))
    return [q for x in body for q in query_strings(x)] if isinstance(body, list) else []


# ---------- off: byte-identical ----------

# sha1 of each search's five bodies on master 6fac6a08, before this change. A later change to today's query on
# purpose: put the new values in. (28 Dec: the nine plain ones, when a title's phrase became optional beside its
# required words. 29 Dec: all, when the sqrt boost, here the authors one, got its containsKey guard, #2481.
# 2 Jan: `US Army`, whose authors body also asks for the author U. S. Army, #4051.)
BEFORE = {
    "graphene": "829ee7a76e90",
    "zebra stripes": "c06504b38577",
    "climate change policy in africa": "69a7656ad096",
    "It": "2a70282fb5a2",
    "\"climate change\" AND policy": "86fc8e72e98f",
    "zebra OR horse": "4f28013c64f0",
    "\"zebra stripes\"": "1a9940579e01",
    "machin*": "e1f4145aefe1",
    "US Army": "d7a19a2407d4",
    "US AND CO2": "4806b6a0635f",
    "vitamin b12 deficiency": "c4cfd7548f48",
    "\"CO2 emissions\"": "7324a0362619",
    "Green's function": "16c66e1b9288",
    "Green's AND zebra": "36813bd01cf0",
    "การศึกษา ไทย": "038b1e3cac09",
    "zebra NOT horse": "34e84e498151",
    "climate change & CO2": "31d6c96d95fa",
    "\"smart phone\"~3": "a12042138a4b",
}


def digest(q):
    bodies = [scoped_search_query(q, "title", "default"), scoped_search_query(q, "title_and_abstract", "default"),
              scoped_search_query(q, "title_abstract_keywords", "exact"),
              works_keyword_search_query(q, "default", with_fulltext=True), full_search_query("authors", q)]
    return hashlib.sha1(json.dumps([b.to_dict() for b in bodies], sort_keys=True).encode()).hexdigest()[:12]


@pytest.mark.parametrize("q", BEFORE)
def test_off_every_body_is_as_before(q):
    assert digest(q) == BEFORE[q]


# ---------- lean ----------

def boosts(words, suffix="", phrases=True):
    title, abstract = f"display_name{suffix}", f"abstract{suffix}"
    out = [{"match": {title: {"query": words, "operator": "and", "boost": 3}}},
           {"match": {abstract: {"query": words, "operator": "and", "boost": 0.6}}}]
    if phrases:
        out += [{"match_phrase": {title: {"query": words, "boost": 3}}},
                {"match_phrase": {abstract: {"query": words, "boost": 0.5}}}]
    return out


def cross(words, fields):
    return {"multi_match": {"query": words, "fields": fields, "type": "cross_fields", "operator": "and"}}


def alternate(words, suffix=""):
    return {"match": {f"alternate_titles{suffix}": {"query": words, "operator": "and"}}}


@pytest.mark.parametrize("kind, s", [("default", ""), ("exact", ".no_stem")])
def test_lean_two_fields(lean, kind, s):
    assert text("zebra stripes", kind=kind) == {"bool": {
        "must": [{"dis_max": {"queries": [cross("zebra stripes", [f"display_name{s}", f"abstract{s}^0.1"]),
                                          alternate("zebra stripes", s)]}}],
        "should": boosts("zebra stripes", s)}}


def test_lean_three_fields_never_boosts_on_full_text(lean):
    assert broad("zebra stripes") == {"bool": {
        "must": [{"dis_max": {"queries": [
            cross("zebra stripes", ["display_name^1.5", "abstract^0.3", "fulltext^0.05"]),
            {"bool": {"must": [alternate("zebra stripes")], "boost": 1.5}}]}}],
        "should": boosts("zebra stripes")}}


def test_lean_one_word_has_no_phrase_boosts(lean):
    assert text("zebra")["bool"]["should"] == boosts("zebra", phrases=False)


def test_lean_keyword_rule_stands_alone_beside_the_boosts_and_the_bonus(lean):
    # what today's base (1.5, 0.3, 0.05 and full text's own match) and rule (1, 0.1, 0.05) add up to
    fields = ["display_name^2.5", "alternate_titles^2.5", "abstract^0.4", "fulltext^0.15"]
    ids = [K + "climate-change"]
    assert broad("climate change in africa") == {"bool": {
        "must": [{"bool": {"should": [cross("climate change", fields), {"terms": {"keywords.id": ids}}],
                           "minimum_should_match": 1}},
                 cross("africa", fields)],
        "should": boosts("climate change in africa") + [
            {"constant_score": {"filter": {"terms": {"keywords.id": ids}}, "boost": 10.0}}]}}


@pytest.mark.parametrize("q", ["climate change &", "climate change and/or", "climate change it's", "& climate change"])
def test_lean_keeps_the_base_when_the_analyzer_drops_a_part(lean, q):
    # a clause on `&` alone matches nothing, so the rule alone would find fewer works than today
    base, rule = broad(q)["bool"]["must"][0]["bool"]["should"]
    assert base["bool"]["should"] == boosts(q) and "keywords.id" in json.dumps(rule)


@pytest.mark.parametrize("q", ["US climate change", "Green's climate change", "co2 climate change",
                               "climate change การศึกษา"])
def test_lean_keeps_the_base_when_it_has_another_spelling_and_boosts_once(lean, q):
    body = broad(q)
    base, rule = body["bool"]["must"][0]["bool"]["should"]
    assert "must" in rule["bool"]
    assert base["bool"]["should"] == boosts(q)
    assert json.dumps(body).count('"match_phrase"') == 2  # once a work, not once a branch


def test_lean_stop_words_only_boosts_on_the_exact_fields(lean):
    assert text("To be")["bool"]["should"] == boosts("To be", ".no_stem")


@pytest.mark.parametrize("q", ['"climate change" AND policy', '"zebra stripes"', "zebra OR horse"])
def test_lean_leaves_boolean_and_quoted_searches(monkeypatch, q):
    before = text(q), broad(q)
    monkeypatch.setattr(search_variants.settings, "WORKS_SEARCH_SHAPE", "lean")
    assert (text(q), broad(q)) == before


def test_lean_leaves_title_only_and_other_entities(monkeypatch):
    def bodies():
        return [text("zebra stripes", "title")] + [
            full_search_query(i, "zebra stripes").to_dict() for i in ("authors", "institutions", "awards", "topics")]
    before = bodies()
    monkeypatch.setattr(search_variants.settings, "WORKS_SEARCH_SHAPE", "lean")
    assert bodies() == before


# ---------- folded ----------

@pytest.mark.parametrize("q, written", [
    ("US AND zebra", '(US OR "U.S."^0.5) AND zebra'),
    ('"CO2 emissions"', '("CO2 emissions" OR "CO 2 emissions")'),
    ("zebra OR Green's", 'zebra OR (Green\'s OR "Green’s")'),
    ('"US CO2 policy" AND zebra',
     '("US CO2 policy" OR "U.S. CO2 policy"^0.5 OR "US CO 2 policy" OR "U.S. CO 2 policy"^0.5) AND zebra'),
    ("(US AND UK) OR zebra", '((US OR "U.S."^0.5) AND (UK OR "U.K."^0.5)) OR zebra'),
    ("AI AND zebra", "(AI OR A.I.^0.5) AND zebra"),
    ('"quality of US life"',  # a phrase that needs its stop words, on the exact fields in both spellings
     '((display_name.no_stem:"quality of US life" OR abstract.no_stem:"quality of US life"^0.1) OR '
     '(display_name.no_stem:"quality of U.S. life" OR abstract.no_stem:"quality of U.S. life"^0.1)^0.5)'),
])
def test_folded_writes_each_spelling_beside_the_other(folded, q, written):
    main, alt = query_strings(text(q))
    assert main["query"] == written and main["fields"] == ["display_name", "abstract^0.1"]
    assert alt["default_field"] == "alternate_titles"


def test_folded_keeps_every_keyword(folded):
    main, alt = query_strings(text('US AND "climate change" AND CO2', "title_abstract_keywords"))
    assert main["query"] == (
        f'((US OR "U.S."^0.5) OR keywords.id:"{K}us") AND ("climate change" OR keywords.id:"{K}climate-change")'
        f' AND ((CO2 OR "CO 2") OR keywords.id:"{K}co2")')


def test_folded_never_puts_a_formula_or_acronym_spelling_on_full_text(folded):
    qs = query_strings(broad("US AND CO2 AND Green's"))
    on_full_text = [q["query"] for q in qs if any("fulltext" in f for f in q.get("fields", []))]
    assert on_full_text == [
        f'(US OR keywords.id:"{K}us") AND (CO2 OR keywords.id:"{K}co2") AND (Green\'s OR "Green’s")']
    assert any("U.S." in q["query"] for q in qs) and any('"CO 2"' in q["query"] for q in qs)


@pytest.mark.parametrize("q, kind", [
    ("US zebra", "default"),                 # plain words: no query_string
    ("zebra NOT CO2", "default"),            # no second spelling under NOT, as today
    ('"US CO2"~3 AND CO2', "default"),       # proximity
    ("machin* AND CO2", "exact"),            # wildcard, exact fields
    ("US AND zebra", "exact"),
    ("CO2! AND zebra", "default"),           # an escaped word can't be respelled safely
])
def test_folded_leaves_the_rest(monkeypatch, q, kind):
    before = text(q, kind=kind)
    monkeypatch.setattr(search_variants.settings, "WORKS_SEARCH_SPELLINGS", "folded")
    assert text(q, kind=kind) == before


# ---------- cursors ----------

SORT = [65.0, 3, "it's ]  # lean"]  # a value that looks like a mark


def test_a_marked_cursor_decodes_and_an_unmarked_one_is_as_before():
    assert decode_cursor(encode_cursor(SORT, "lean folded")) == decode_cursor(encode_cursor(SORT)) == SORT
    assert read_mark(encode_cursor(SORT, "lean folded")) == "lean folded"
    assert read_mark(encode_cursor(SORT)) == read_mark("garbage") == read_mark("*") == ""


@pytest.mark.parametrize("setting", ["today", "lean"])
@pytest.mark.parametrize("cursor, group_by, shape", [
    (None, None, None), ("*", None, None),               # None: the setting's
    (encode_cursor(SORT), None, "today"), (encode_cursor(SORT, "lean"), None, "lean"),
    (encode_cursor("https://openalex.org/T1"), "topics.id", None),
    ("not a cursor", None, "today"), ("rr.garbage", None, "today"),
])
def test_a_cursor_page_runs_the_query_its_walk_started_with(monkeypatch, setting, cursor, group_by, shape):
    monkeypatch.setattr(search_variants.settings, "WORKS_SEARCH_SHAPE", setting)
    with Flask("x").app_context():
        search_variants.follow_cursor({"cursor": cursor, "group_by": group_by})
        assert search_variants.works_search_shape() == (shape or setting)


def test_a_rerank_cursor_carries_the_query_too(monkeypatch):
    key = rerank.CACHE_PREFIX + "k"
    old = rerank.encode_rerank_cursor(25, key)
    monkeypatch.setattr(search_variants.settings, "WORKS_SEARCH_SHAPE", "lean")
    new = rerank.encode_rerank_cursor(25, key)
    assert rerank.decode_rerank_cursor(new) == rerank.decode_rerank_cursor(old) == {"o": 25, "k": key}
    assert (rerank.rerank_cursor_mark(old), rerank.rerank_cursor_mark(new)) == ("", "lean")


def test_both_settings_are_in_the_rerank_cache_key(monkeypatch):
    with Flask("x").test_request_context("/works?search=zebra") as ctx:
        keys = {rerank.cache_key(ctx.request, "works")}
        monkeypatch.setattr(search_variants.settings, "WORKS_SEARCH_SHAPE", "lean")
        keys.add(rerank.cache_key(ctx.request, "works"))
        monkeypatch.setattr(search_variants.settings, "WORKS_SEARCH_SPELLINGS", "folded")
        keys.add(rerank.cache_key(ctx.request, "works"))
    assert len(keys) == 3


@pytest.mark.parametrize("url", ["/works?search=zebra stripes&per_page=1&cursor=",
                                 "/?oql=works where fulltext has (zebra stripes)&per_page=1&cursor="])
def test_a_walk_survives_the_setting_changing_both_ways(client, monkeypatch, url):
    # other test files leave a stub in sys.modules["settings"]; the OQL door imports it per request
    monkeypatch.setitem(sys.modules, "settings", search_variants.settings)
    sent = []

    def execute(search, *a, **kw):
        body = search.to_dict()
        sent.append(body)
        hits = [{"_index": "works", "_id": f"W{i}", "_score": 9.5, "_source": {"id": f"https://openalex.org/W{i}"},
                 "sort": [9.5, i, f"https://openalex.org/W{i}"]} for i in range(1, body.get("size", 10) + 1)]
        return Response(search, {"took": 1, "timed_out": False,
                                 "hits": {"total": {"value": 99, "relation": "eq"}, "hits": hits}})
    monkeypatch.setattr(Search, "execute", execute)

    def page(cursor, setting):
        monkeypatch.setattr(search_variants.settings, "WORKS_SEARCH_SHAPE", setting)
        r = client.get(url + cursor.replace("+", "%2B"))
        assert r.status_code == 200, r.data[:500]
        lean_query = "0.6" in json.dumps(sent[-1]["query"])  # the abstract boost only lean has
        return r.json["meta"]["next_cursor"], lean_query

    old, was_lean = page("*", "today")
    assert not was_lean and read_mark(old) == ""
    old, was_lean = page(old, "lean")   # the walk began on today's query
    assert not was_lean and read_mark(old) == ""
    new, was_lean = page("*", "lean")
    assert was_lean and read_mark(new) == "lean"
    new, was_lean = page(new, "today")  # switched back mid-walk
    assert was_lean and read_mark(new) == "lean"
    assert sent[-1]["search_after"] == [9.5, 1, "https://openalex.org/W1"]


# ---------- what the outside review found (27 Dec 2026) ----------

def body(q):
    return json.dumps(works_keyword_search_query(q, "title_and_abstract").to_dict())


@pytest.mark.parametrize("text,kept", [
    ("cancer", True), ("the cancer", True), ("b12", True), ("élan", True), ("气候", True),
    ("and'/'or", False), ("&", False), ("and/or", False), ("it's", False), ("the", False), ("'and' 'or'", False), ("²", False),
])
def test_only_a_word_standing_alone_is_sure_to_be_indexed(text, kept):
    assert ks._has_indexed_word(text) is kept


def test_a_rerank_order_cached_before_is_still_found_and_a_lean_walk_keeps_its_own(monkeypatch):
    app = Flask(__name__)
    with app.test_request_context("/works?search=climate"):
        from flask import request
        s = rerank.settings
        before = json.dumps(["works", s.JEV_MODEL, s.RERANK_WINDOW, s.CITATION_SCALING, s.SEARCH_KEYWORDS,
                             [["search", "climate"]], None], sort_keys=True, default=str)
        today_key = rerank.cache_key(request, "works")
        assert today_key == rerank.CACHE_PREFIX + hashlib.sha1(before.encode()).hexdigest()
        monkeypatch.setattr(search_variants.settings, "WORKS_SEARCH_SHAPE", "lean")
        lean_key = rerank.cache_key(request, "works")
        assert lean_key != today_key
        search_variants.follow_cursor({"cursor": encode_cursor([1.0, "W1"])})  # an unmarked walk: today's query
        assert rerank.cache_key(request, "works") == today_key
        monkeypatch.setattr(search_variants.settings, "WORKS_SEARCH_SHAPE", "today")
        search_variants.follow_cursor({"cursor": encode_cursor([1.0, "W1"], "lean")})
        assert rerank.cache_key(request, "works") == lean_key


@pytest.mark.parametrize("q", ["climate OR (NOT US AND carbon)", '"climate policy" NOT US', "CO2 AND 10.1038/nature12373"])
def test_not_and_cut_words_keep_the_copies(q, monkeypatch):
    copies = body(q)
    monkeypatch.setattr(search_variants.settings, "WORKS_SEARCH_SPELLINGS", "folded")
    assert body(q) == copies


@pytest.mark.parametrize("q", ["climate AND !US", '"climate change" AND !US', 'climate AND CO2!'])
def test_a_spelling_that_cannot_be_written_in_keeps_the_copies(q, monkeypatch):
    copies = body(q)
    monkeypatch.setattr(search_variants.settings, "WORKS_SEARCH_SPELLINGS", "folded")
    assert body(q) == copies


def test_keywords_are_left_out_rather_than_a_spelling_lost(monkeypatch):
    monkeypatch.setattr(search_variants.settings, "WORKS_SEARCH_SPELLINGS", "folded")
    from core.search import SearchOpenAlex
    real = SearchOpenAlex.fold_spellings
    monkeypatch.setattr(SearchOpenAlex, "fold_spellings",
                        lambda self, text, kinds: None if "keywords.id" in text else real(self, text, kinds))
    assert 'U.S.' in body('"climate change" AND US')
