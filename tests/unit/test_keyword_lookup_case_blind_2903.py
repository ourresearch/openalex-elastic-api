"""The keyword lookup reaches a keyword typed in any case, with or without accents, and
with a hyphen, a dash or a space between words (oxjob #2903). No ES: the keywords index
is a small in-memory list answering the lookup's terms query."""
import json

import pytest

from core import keyword_search as ks
from core.search import works_keyword_search_query

KW = [
    ("lepidoptera", "Lepidoptera", ["butterflies and moths"]),
    ("escherichia-coli", "Escherichia coli", ["E. coli"]),
    ("world-war-ii", "World War II", ["WWII"]),
    ("e-learning", "e-learning", ["online learning"]),
    ("c-h-activation", "C–H activation", []),
    ("mexico", "Mexico", []),
    ("handball", "handball", []),
    ("s-adenosyl-methionine", "SAMe", ["S-adenosyl methionine"]),
    ("des", "DES", ["diethylstilbestrol"]),
    ("apple", "apple", ["apples"]),
    ("apple-inc", "Apple Inc.", ["Apple"]),
    ("a-system", "A system", []),
    ("job", "Job", ["Book of Job"]),
    ("host-plant", "host plant", ["host plants"]),
    ("traditional-chinese-medicine", "traditional Chinese medicine", ["TCM"]),
]


def url(slug):
    return f"https://openalex.org/keywords/{slug}"


class FakeKeywordsIndex:
    """Answers lookup()'s terms query from KW, as the keywords index would."""

    def search(self, index, body, request_timeout):
        terms = {}
        for clause in body["query"]["bool"]["should"]:
            (field, values), = clause["terms"].items()
            terms[field] = set(values)
        hits = []
        for slug, name, alts in KW:
            exact = name in terms.get("display_name.keyword", ()) or any(
                a in terms.get("display_name_alternatives.keyword", ()) for a in alts)
            lower = name.lower() in terms.get("display_name.lower", ()) or any(
                a.lower() in terms.get("display_name_alternatives.lower", ()) for a in alts)
            if exact or lower:
                hits.append({"_source": {"id": url(slug), "display_name": name, "display_name_alternatives": alts}})
        return {"hits": {"hits": hits}}


@pytest.fixture(autouse=True)
def fake_index(monkeypatch):
    idx = FakeKeywordsIndex()
    monkeypatch.setattr(ks.connections, "get_connection", lambda alias: idx)
    monkeypatch.setattr(ks, "_lookup_paused_until", 0.0)
    ks.keyword_record.cache_clear()
    yield idx
    ks.keyword_record.cache_clear()


def ids(span):
    """The keywords a span reaches typed as the whole search."""
    return ks.lookup([span], {span})[span]


@pytest.mark.parametrize("typed, slug", [
    ("lepidoptera", "lepidoptera"),
    ("LEPIDOPTERA", "lepidoptera"),
    ("escherichia coli", "escherichia-coli"),
    ("Escherichia Coli", "escherichia-coli"),
    ("world war ii", "world-war-ii"),
    ("e learning", "e-learning"),
    ("E-Learning", "e-learning"),
    ("C-H activation", "c-h-activation"),
    ("c—h activation", "c-h-activation"),
    ("Mexico", "mexico"),
    ("håndball", "handball"),
    ("méxico", "mexico"),
    ("host-plants", "host-plant"),
    ("Traditional Chinese Medicine", "traditional-chinese-medicine"),
])
def test_any_case_accent_or_hyphen_reaches_the_keyword(typed, slug):
    assert ids(typed) == [url(slug)]


def test_an_exact_spelling_wins_over_case_blind_ones():
    # "apple" names the fruit exactly, so Apple Inc.'s synonym "Apple" isn't added.
    assert ids("apple") == [url("apple")]


def test_accents_are_dropped_on_the_typed_side_only():
    # A name stored only with its accents is reached typed with them (1,552 keywords,
    # oxjob #2903 EXPLORE): the keywords index folds case, not accents.
    KW.append(("zurich", "Zürich", []))
    try:
        assert ids("Zürich") == ids("zürich") == [url("zurich")]
        assert ids("zurich") == []
    finally:
        KW.pop()


@pytest.mark.parametrize("typed", ["same", "Same", "job", "a system", "A System"])
def test_guard_keeps_short_words_acronyms_and_stop_word_edges_exact(typed):
    assert ids(typed) == []


def test_capitals_typed_as_stored_still_reach_an_acronym():
    assert ids("SAMe") == [url("s-adenosyl-methionine")]
    assert ids("Job") == [url("job")]
    # A word is also looked up in capitals, as before (variants()).
    assert ids("des") == [url("des")]


def test_plain_query_segments_a_lower_case_name():
    r = json.loads(ks.keyword_record("escherichia coli biofilm"))
    assert r["segments"] == [["escherichia coli", [url("escherichia-coli")]]]
    assert r["leftover"] == ["biofilm"]


def test_a_failed_lookup_is_not_cached(fake_index, monkeypatch):
    def boom(index, body, request_timeout):
        raise TimeoutError("keywords index slow")

    monkeypatch.setattr(fake_index, "search", boom)
    d = works_keyword_search_query("lepidoptera", skip_citation_boost=True).to_dict()
    assert "keywords.id" not in json.dumps(d)
    monkeypatch.setattr(ks.connections, "get_connection", lambda alias: FakeKeywordsIndex())
    # For LOOKUP_PAUSE_S the index isn't asked again; then the same query gets its keywords.
    d = works_keyword_search_query("lepidoptera", skip_citation_boost=True).to_dict()
    assert "keywords.id" not in json.dumps(d)
    monkeypatch.setattr(ks, "_lookup_paused_until", 0.0)
    d = works_keyword_search_query("lepidoptera", skip_citation_boost=True).to_dict()
    assert url("lepidoptera") in json.dumps(d)


def test_a_partial_answer_is_a_failed_lookup(fake_index, monkeypatch):
    real = fake_index.search

    def partial(index, body, request_timeout):
        js = real(index, body, request_timeout)
        js["hits"]["total"] = {"value": len(js["hits"]["hits"]) + 1}
        return js

    monkeypatch.setattr(fake_index, "search", partial)
    with pytest.raises(ks.LookupFailed):
        ks.lookup(["lepidoptera"])


def test_plus_signed_terms_keep_their_keywords():
    # The builder reads a leading + as text the analyzer drops; the sign goes inside the
    # group, dropped, so no stray `\\+` term sits between an operator and the group.
    d = works_keyword_search_query('+Lepidoptera +"host plant"', skip_citation_boost=True).to_dict()
    q = ks._find_query_string(d)["query"]
    assert q == (
        f'(Lepidoptera OR keywords.id:"{url("lepidoptera")}") '
        f'("host plant" OR keywords.id:"{url("host-plant")}")'
    )


def test_or_before_a_signed_term_stays_an_or():
    d = works_keyword_search_query('"host plant" OR +lepidoptera', skip_citation_boost=True).to_dict()
    q = ks._find_query_string(d)["query"]
    assert q.endswith(f'OR (lepidoptera OR keywords.id:"{url("lepidoptera")}")')


def test_not_keeps_its_keyword_out():
    # A whole-query NOT runs as a complement with no query_string; its keyword must not be
    # ORed back in (an outside review caught this in a first draft).
    d = json.dumps(works_keyword_search_query("NOT lepidoptera", skip_citation_boost=True).to_dict())
    assert url("lepidoptera") not in d.split("must_not")[0]


@pytest.mark.parametrize("typed", ["jobs", "same-", "a-system", "SAME,"])
def test_punctuation_and_plurals_dont_slip_past_the_guard(typed):
    assert ids(typed) == []


def test_a_long_name_with_inner_capitals_is_reached_in_lower_case():
    KW.append(("chatgpt", "ChatGPT", []))
    try:
        assert ids("chatgpt") == [url("chatgpt")]
    finally:
        KW.pop()


@pytest.mark.parametrize("with_fulltext", [False, True])
@pytest.mark.parametrize("search_type", ["default", "exact"])
def test_span_boolean_without_keywords_is_the_text_query_in_every_mode(monkeypatch, with_fulltext, search_type):
    from core.search import full_search_query, full_search_query_exact, scoped_search_query

    monkeypatch.setattr(ks, "lookup", lambda spans, *_: {s: [] for s in spans})
    q = '(graphene OR "carbon nanotube") AND NOT "host plant*" AND meta-analy*'
    with_kw = works_keyword_search_query(q, search_type, with_fulltext=with_fulltext, skip_citation_boost=True).to_dict()
    if with_fulltext:
        text = (full_search_query_exact(q, skip_citation_boost=True) if search_type == "exact"
                else full_search_query("works", q, skip_citation_boost=True)).to_dict()
    else:
        text = scoped_search_query(q, "title_and_abstract", search_type, skip_citation_boost=True).to_dict()
    assert with_kw == text


def test_keyword_search_filter_is_case_blind():
    from works.fields import fields_dict

    assert fields_dict["keyword.search"].custom_es_field == "keywords.display_name.lower"


def test_a_minus_typed_as_text_keeps_the_keywords_of_the_other_words():
    d = json.dumps(works_keyword_search_query("Lepidoptera -butterfly", skip_citation_boost=True).to_dict())
    assert url("lepidoptera") in d


@pytest.mark.parametrize("q", [
    '"traditional Chinese medicine" AND (meta-analy* OR "systematic review*")',
    'Lepidoptera AND "host plant*"',
])
def test_a_boolean_with_a_span_operand_keeps_keyword_matching(q):
    # oxjob #2860 runs a wildcard operand as its own intervals query; the other operands
    # still reach their keywords (it dropped them from the whole query).
    d = json.dumps(works_keyword_search_query(q, skip_citation_boost=True).to_dict())
    assert "intervals" in d
    slug = "traditional-chinese-medicine" if "Chinese" in q else "lepidoptera"
    assert url(slug) in d


def test_a_span_boolean_without_keywords_is_the_text_query(monkeypatch):
    from core.search import scoped_search_query

    monkeypatch.setattr(ks, "lookup", lambda spans, *_: {s: [] for s in spans})
    q = 'graphene AND "host plant*"'
    with_kw = works_keyword_search_query(q, skip_citation_boost=True).to_dict()
    text = scoped_search_query(q, "title_and_abstract", "default", skip_citation_boost=True).to_dict()
    assert with_kw == text


def test_keyword_id_filter_reads_a_capitalised_slug():
    from core.fields import TermField

    f = TermField(param="keywords.id", custom_es_field="keywords.id")
    f.value = "Lepidoptera"
    assert "https://openalex.org/keywords/lepidoptera" in json.dumps(f.build_query().to_dict())
    f.value = "https://openalex.org/keywords/Escherichia-Coli"
    assert f._get_formatted_value() == "https://openalex.org/keywords/escherichia-coli"


def test_an_excluded_keyword_earns_no_bonus():
    d = works_keyword_search_query('"host plant*" AND NOT lepidoptera', skip_citation_boost=True).to_dict()
    bonus = [c for c in d["bool"].get("should", []) if "constant_score" in c]
    assert all(url("lepidoptera") not in json.dumps(c) for c in bonus)


def test_a_one_word_synonym_is_reached_only_as_typed():
    KW.append(("reconstruction-era", "Reconstruction era", ["Reconstruction"]))
    try:
        assert ids("reconstruction") == []
        assert ids("Reconstruction") == [url("reconstruction-era")]
        assert ids("reconstruction era") == [url("reconstruction-era")]
    finally:
        KW.pop()


def test_a_word_inside_a_longer_run_reaches_a_capitalised_keyword_only_as_typed():
    # A lone lower-case word among others is too often a name in a list of authors.
    assert ks.lookup(["lepidoptera"])["lepidoptera"] == []
    rec = json.loads(ks.keyword_record("lepidoptera larvae"))
    assert all(url("lepidoptera") not in ids_ for _, ids_ in rec["segments"])
    rec = json.loads(ks.keyword_record("Lepidoptera larvae"))
    assert any(url("lepidoptera") in ids_ for _, ids_ in rec["segments"])
    # a phrase of two or more words folds wherever it sits
    rec = json.loads(ks.keyword_record("escherichia coli in poultry"))
    assert any(url("escherichia-coli") in ids_ for _, ids_ in rec["segments"])


@pytest.mark.parametrize("q, alone", [
    ('lepidoptera AND "host plant"', True),
    ('"host plant" OR lepidoptera', True),
    ("(moths OR lepidoptera) AND larvae", True),
    ("NOT lepidoptera", True),
    ('lepidoptera larvae AND "host plant"', False),
    ('"host plant" AND larvae lepidoptera', False),
])
def test_a_boolean_operand_stands_alone(q, alone):
    rec = json.loads(ks.keyword_record(q))
    got = any(t == "lepidoptera" and url("lepidoptera") in ids_ for _, _, t, ids_ in rec["leaves"])
    assert got is alone


@pytest.mark.parametrize("with_fulltext", [False, True])
@pytest.mark.parametrize("search_type", ["default", "exact"])
@pytest.mark.parametrize("before, after", [("", "\n"), ("\n", ""), (" ", " "), ("", " \r\n\t"), ("\u00a0", "\ufeff ")])
def test_space_around_a_pasted_boolean_keeps_its_keywords(before, after, search_type, with_fulltext):
    # oxjob #4395: the text query is trimmed and the keyword rule's text was not, so a search pasted
    # with a line break at its end dropped every keyword (an export of 432 works gave 360).
    q = '(lepidoptera OR "host plant")\nAND\n(\n larva\n OR pupa\n)'

    def query(text):
        return works_keyword_search_query(text, search_type, with_fulltext=with_fulltext, skip_citation_boost=True).to_dict()

    assert url("lepidoptera") in json.dumps(query(q))
    assert query(before + q + after) == query(q)


@pytest.mark.parametrize("with_fulltext", [False, True])
@pytest.mark.parametrize("search_type", ["default", "exact"])
@pytest.mark.parametrize("typed", [
    '(lepidoptera OR "host plant") OR "zzqx/zzqy interface"',
    '(lepidoptera OR "host plant") OR zzqx/zzqy',
    '(lepidoptera OR "host plant") AND title:larva',
    '(lepidoptera OR "host plant") AND [larva]',
    '(lepidoptera OR "host plant") AND <i>larva</i>',
    '(lepidoptera OR "host plant") AND a<b',
    '(lepidoptera OR "host plant") AND "larva',
    '(lepidoptera OR "host plant") AND (larva',
    '(lepidoptera OR "host plant") AND larva)',
    '(lepidoptera OR "host plant") AND 100~MHz',
    '(lepidoptera OR "host plant") AND',
    '(lepidoptera OR "host plant") AND larva\\',
    'OR (lepidoptera OR "host plant")',
    '"lepidoptera/host plant" OR mexico',
    'lepidoptera "host plant" "larva',
])
def test_a_boolean_the_cleaner_repairs_keeps_its_keywords(typed, search_type, with_fulltext):
    # oxjob #4400: the keyword rule found its keywords on the typed text, while the query_string ran the
    # cleaner's text (a `/` or `:` made a space, an unpaired quote or parenthesis or a dangling AND gone).
    # The two differed, so every keyword was dropped: `... OR "zzqx/zzqy interface"` counted 69, and 76
    # with the slash typed as a space. Both forms run the same text, so they now build the same query.
    from core.search import repaired_query_string_text

    def query(text):
        return works_keyword_search_query(text, search_type, with_fulltext=with_fulltext, skip_citation_boost=True).to_dict()

    assert 'keywords.id:\\"' in json.dumps(query(typed))
    assert query(typed) == query(repaired_query_string_text(typed))


def test_the_cleaner_is_the_repairs_then_the_escape():
    from core.search import clean_query_string_text, escape_undocumented_lucene, repaired_query_string_text

    for typed in ['a/b AND +c', '"x OR (y', 'NOT -dog AND', 'x AND y OR z^2']:
        assert clean_query_string_text(typed) == escape_undocumented_lucene(repaired_query_string_text(typed))
