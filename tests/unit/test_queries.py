import pytest
from elasticsearch_dsl import Search

from core.exceptions import APIQueryParamsError
from core.filter import filter_records
from core.search import (
    SearchOpenAlex,
    normalize_search_input,
    strip_singleton_wildcard_quotes,
    validate_search_terms,
    validate_top_level_search_wildcard,
    validate_wildcard_requires_exact,
    validate_wildcards,
    analyzer_subtokens,
    span_boolean_leaves,
    span_boolean_tree,
)
from core.sort import get_sort_fields
from core.utils import map_filter_params, map_sort_params
from works.fields import fields_dict


def test_search_full(client):
    s = Search()
    search_terms = "covid-19"
    search_oa = SearchOpenAlex(search_terms=search_terms)
    q = search_oa.build_query()
    s = s.query(q)
    assert s.to_dict() == {
        "query": {
            "function_score": {
                "functions": [
                    {
                        "field_value_factor": {
                            "field": "cited_by_count",
                            "factor": 1,
                            "modifier": "sqrt",
                            "missing": 1,
                        }
                    }
                ],
                "query": {
                    "bool": {
                        "should": [
                            {
                                "match": {
                                    "display_name": {
                                        "query": "covid-19",
                                        "operator": "and",
                                    }
                                }
                            },
                            {
                                "match_phrase": {
                                    "display_name": {"query": "covid-19", "boost": 2}
                                }
                            },
                        ]
                    }
                },
                "boost_mode": "multiply",
            }
        }
    }


def test_search_phrase(client):
    s = Search()
    search_terms = '"covid-19"'
    search_oa = SearchOpenAlex(search_terms=search_terms)
    q = search_oa.build_query()
    s = s.query(q)
    assert s.to_dict() == {
        "query": {
            "function_score": {
                "functions": [
                    {
                        "field_value_factor": {
                            "field": "cited_by_count",
                            "factor": 1,
                            "modifier": "sqrt",
                            "missing": 1,
                        }
                    }
                ],
                "query": {"match_phrase": {"display_name": {"query": '"covid-19"'}}},
                "boost_mode": "multiply",
            }
        }
    }


def test_search_with_display_name_sort(client):
    s = Search()
    search_terms = "covid-19"
    sort_args = "display_name"
    sort_params = map_sort_params(sort_args)
    search_oa = SearchOpenAlex(search_terms=search_terms)
    q = search_oa.build_query()
    s = s.query(q)
    sort_fields = get_sort_fields(fields_dict, None, sort_params)
    s = s.sort(*sort_fields)
    assert s.to_dict() == {
        "query": {
            "function_score": {
                "functions": [
                    {
                        "field_value_factor": {
                            "field": "cited_by_count",
                            "factor": 1,
                            "modifier": "sqrt",
                            "missing": 1,
                        }
                    }
                ],
                "query": {
                    "bool": {
                        "should": [
                            {
                                "match": {
                                    "display_name": {
                                        "query": "covid-19",
                                        "operator": "and",
                                    }
                                }
                            },
                            {
                                "match_phrase": {
                                    "display_name": {"query": "covid-19", "boost": 2}
                                }
                            },
                        ]
                    }
                },
                "boost_mode": "multiply",
            }
        },
        "sort": ["display_name.lower"],
    }


def test_filter_range_query(client):
    s = Search()
    filter_args = "publication_year:>2015,cited_by_count:<10"
    filter_params = map_filter_params(filter_args)
    s = filter_records(fields_dict, filter_params, s)
    assert s.to_dict() == {
        "query": {
            "bool": {
                "must": [
                    {"range": {"publication_year": {"gt": 2015}}},
                    {"range": {"cited_by_count": {"lt": 10}}},
                ]
            }
        }
    }


def test_filter_regular_query(client):
    s = Search()
    filter_args = (
        "host_venue.issn:2333-3334,host_venue.publisher:null,publication_year:2020"
    )
    filter_params = map_filter_params(filter_args)
    s = filter_records(fields_dict, filter_params, s)
    assert s.to_dict() == {
        "query": {
            "bool": {
                "must_not": [{"exists": {"field": "host_venue.publisher.lower"}}],
                "must": [
                    {"term": {"host_venue.issn.lower": "2333-3334"}},
                    {"term": {"publication_year": "2020"}},
                ],
            }
        }
    }


def test_filter_or_query(client):
    s = Search()
    filter_args = "host_venue.issn:2333-3334|5555-7777,publication_year:2020,publication_year:2021"
    filter_params = map_filter_params(filter_args)
    s = filter_records(fields_dict, filter_params, s)
    assert s.to_dict() == {
        "query": {
            "bool": {
                "should": [
                    {"term": {"host_venue.issn.lower": "2333-3334"}},
                    {"term": {"host_venue.issn.lower": "5555-7777"}},
                ],
                "minimum_should_match": 1,
                "must": [
                    {"term": {"publication_year": "2020"}},
                    {"term": {"publication_year": "2021"}},
                ],
            }
        }
    }


def test_filter_or_query_with_null():
    # `null` inside an OR-list must become a missing/exists clause, not a
    # literal "null" term that matches zero docs. Regression for oxjob #299
    # (language:en|null silently returned the same set as language:en).
    s = Search()
    filter_args = "language:en|null"
    filter_params = map_filter_params(filter_args)
    s = filter_records(fields_dict, filter_params, s)
    assert s.to_dict() == {
        "query": {
            "bool": {
                "filter": [
                    {
                        "bool": {
                            "should": [
                                {"terms": {"language.lower": ["en"]}},
                                {
                                    "bool": {
                                        "must_not": [
                                            {"exists": {"field": "language.lower"}}
                                        ]
                                    }
                                },
                            ],
                            "minimum_should_match": 1,
                        }
                    }
                ]
            }
        }
    }


def test_filter_or_query_null_only():
    # An OR-list that is all `null` collapses to a single missing clause.
    s = Search()
    filter_params = map_filter_params("language:null|null")
    s = filter_records(fields_dict, filter_params, s)
    assert s.to_dict() == {
        "query": {
            "bool": {
                "filter": [
                    {"bool": {"must_not": [{"exists": {"field": "language.lower"}}]}}
                ]
            }
        }
    }


def test_sort_query(client):
    s = Search()
    filter_args = "host_venue.publisher:wiley,publication_year:>2015"
    sort_args = "publication_date,cited_by_count:asc,host_venue.publisher:desc"
    filter_params = map_filter_params(filter_args)
    sort_params = map_sort_params(sort_args)

    s = filter_records(fields_dict, filter_params, s)

    # sort
    sort_fields = get_sort_fields(fields_dict, None, sort_params)
    s = s.sort(*sort_fields)

    assert s.to_dict() == {
        "query": {
            "bool": {
                "must": [
                    {"match_phrase": {"host_venue.publisher.lower": "wiley"}},
                    {"range": {"publication_year": {"gt": 2015}}},
                ]
            }
        },
        "sort": [
            "publication_date",
            "cited_by_count",
            {"host_venue.publisher.keyword": {"order": "desc"}},
        ],
    }


# --- Wildcard detection tests ---


class TestHasWildcard:
    @pytest.mark.parametrize(
        "terms",
        [
            "machin*",
            "chem*stry",
            "wom?n",
            "roam~",
            "machine~2",
            '"climate change"~5',
        ],
    )
    def test_has_wildcard_true(self, terms):
        search_oa = SearchOpenAlex(search_terms=terms)
        assert search_oa.has_wildcard() is True

    @pytest.mark.parametrize(
        "terms",
        [
            "machine learning",
            "What is gene therapy?",
            "therapy?",
            "5 * 3",
            "covid-19",
            "hello world",
            "a*",       # too short prefix for *
            "th*",      # too short prefix for *
            "*ab",      # too short suffix for leading *
            "a~2",      # too short prefix for ~
            "go~1",     # too short prefix for ~
        ],
    )
    def test_has_wildcard_false(self, terms):
        search_oa = SearchOpenAlex(search_terms=terms)
        assert search_oa.has_wildcard() is False

    # #570: on the no-stem (exact) path, trailing `?` and adjacent `??` are
    # wildcards too — the narrow \w\?\w rule silently degraded them to a plain
    # match (live: `wo??n` = 12,408 = the token search `wo n`, vs ~5.8M as a
    # wildcard; found by alpha tester Rainer Krug).
    @pytest.mark.parametrize(
        "terms",
        [
            "wo??n",       # adjacent ?? (each ? flanked by the other, misses \w\?\w)
            "psoriati?",   # trailing ?
            "cancer?",     # trailing ?
            "wom?n",       # mid-word ? (already detected; must stay detected)
        ],
    )
    def test_has_wildcard_question_mark_no_stem(self, terms):
        search_oa = SearchOpenAlex(
            search_terms=terms,
            primary_field="display_name.no_stem",
            secondary_field="abstract.no_stem",
        )
        assert search_oa.has_wildcard() is True

    @pytest.mark.parametrize(
        "terms",
        [
            "therapy?",                # natural question — stemmed path stays plain
            "What is gene therapy?",
        ],
    )
    def test_question_mark_still_ignored_on_stemmed_fields(self, terms):
        search_oa = SearchOpenAlex(search_terms=terms)  # default: display_name
        assert search_oa.has_wildcard() is False

    def test_no_stem_question_wildcard_routes_to_query_string(self):
        """#570: `wo??n` on the exact path must reach ES as a wildcard, not a match."""
        search_oa = SearchOpenAlex(
            search_terms="wo??n", primary_field="display_name.no_stem"
        )
        q_dict = search_oa.primary_match_query().to_dict()
        assert "query_string" in q_dict
        assert q_dict["query_string"]["query"] == "wo??n"


class TestWildcardQueryRouting:
    def test_wildcard_produces_query_string(self):
        """Wildcard search terms should route through query_string."""
        search_oa = SearchOpenAlex(search_terms="machin*")
        q = search_oa.primary_match_query()
        q_dict = q.to_dict()
        assert "query_string" in q_dict
        assert q_dict["query_string"]["allow_leading_wildcard"] is False
        assert q_dict["query_string"]["query"] == "machin*"

    def test_wildcard_preserves_asterisk(self):
        """Wildcard characters should NOT be stripped from query."""
        search_oa = SearchOpenAlex(search_terms="machin*")
        q = search_oa.primary_match_query()
        q_dict = q.to_dict()
        assert "*" in q_dict["query_string"]["query"]

    def test_plain_search_produces_match(self):
        """Non-wildcard search should still use match + match_phrase (regression)."""
        search_oa = SearchOpenAlex(search_terms="machine learning")
        q = search_oa.primary_match_query()
        q_dict = q.to_dict()
        assert "bool" in q_dict
        # the words are required; the phrase only adds to the score (oxjob #4131)
        assert q_dict["bool"] == {
            "must": [{"match": {"display_name": {"query": "machine learning", "operator": "and"}}}],
            "should": [{"match_phrase": {"display_name": {"query": "machine learning", "boost": 2}}}],
        }

    def test_plain_search_keeps_the_phrase_optional_when_combined(self):
        """ANDed, ORed or negated with another query, the phrase must never become required (oxjob #4131)."""
        q = SearchOpenAlex(search_terms="machine learning").primary_match_query()
        other = SearchOpenAlex(search_terms="zebra stripes").primary_match_query()
        words = q.to_dict()["bool"]["must"][0]
        both = (q & other).to_dict()["bool"]
        assert words in both["must"] and not any("match_phrase" in c for c in both["must"])
        assert (q | other).to_dict()["bool"]["should"] == [q.to_dict(), other.to_dict()]
        assert (~q).to_dict() == {"bool": {"must_not": [words]}}

    def test_question_mark_punctuation_uses_match(self):
        """Trailing ? as punctuation should NOT trigger query_string."""
        search_oa = SearchOpenAlex(search_terms="What is gene therapy?")
        q = search_oa.primary_match_query()
        q_dict = q.to_dict()
        assert "bool" in q_dict
        assert "query_string" not in q_dict

    def test_boolean_with_wildcard_preserves_wildcard(self):
        """Boolean search with wildcards should preserve the wildcard chars."""
        search_oa = SearchOpenAlex(search_terms="machin* AND learn*")
        q = search_oa.primary_match_query()
        q_dict = q.to_dict()
        assert "query_string" in q_dict
        assert "machin*" in q_dict["query_string"]["query"]
        assert "learn*" in q_dict["query_string"]["query"]

    def test_wildcard_secondary_field_query_string(self):
        """Wildcard with primary+secondary fields should produce query_string for both."""
        search_oa = SearchOpenAlex(
            search_terms="machin*",
            secondary_field="abstract",
        )
        q = search_oa.primary_secondary_match_query()
        q_dict = q.to_dict()
        should = q_dict["bool"]["should"]
        for clause in should:
            assert "query_string" in clause
            assert clause["query_string"]["allow_leading_wildcard"] is False

    def test_wildcard_tertiary_field_query_string(self):
        """Wildcard with three fields should produce query_string for all three."""
        search_oa = SearchOpenAlex(
            search_terms="machin*",
            secondary_field="abstract",
            tertiary_field="fulltext",
        )
        q = search_oa.primary_secondary_tertiary_match_query()
        q_dict = q.to_dict()
        should = q_dict["bool"]["should"]
        assert len(should) == 3
        for clause in should:
            assert "query_string" in clause
            assert clause["query_string"]["allow_leading_wildcard"] is False


SHORT_PHRASE = '"machine learning"'
LONG_PHRASE_A = '"' + ("a" * 81) + '"'
LONG_PHRASE_B = '"' + ("b" * 81) + '"'
LONG_PHRASE_C = '"' + ("c" * 81) + '"'
LONG_PHRASE_D = '"' + ("d" * 81) + '"'
LONG_PHRASE_E = '"' + ("e" * 81) + '"'
LONG_PHRASE_F = '"' + ("f" * 81) + '"'


class TestValidateSearchTerms:
    def test_empty_passes(self):
        validate_search_terms("")
        validate_search_terms(None)

    def test_plain_text_passes(self):
        validate_search_terms("machine learning neural networks")

    def test_short_phrases_or_passes(self):
        validate_search_terms(
            ' OR '.join([f'"phrase {i}"' for i in range(30)])
        )

    def test_two_long_phrases_pass(self):
        terms = ' OR '.join([LONG_PHRASE_A, LONG_PHRASE_B])
        validate_search_terms(terms)

    def test_three_long_phrases_at_boundary_pass(self):
        terms = ' OR '.join([LONG_PHRASE_A, LONG_PHRASE_B, LONG_PHRASE_C])
        validate_search_terms(terms)

    def test_four_long_phrases_rejected(self):
        terms = ' OR '.join([
            LONG_PHRASE_A, LONG_PHRASE_B, LONG_PHRASE_C, LONG_PHRASE_D,
        ])
        with pytest.raises(APIQueryParamsError) as exc:
            validate_search_terms(terms)
        assert "separate request" in str(exc.value.args[0])

    def test_six_long_phrases_rejected(self):
        terms = ' OR '.join([
            LONG_PHRASE_A, LONG_PHRASE_B, LONG_PHRASE_C,
            LONG_PHRASE_D, LONG_PHRASE_E, LONG_PHRASE_F,
        ])
        with pytest.raises(APIQueryParamsError) as exc:
            validate_search_terms(terms)
        assert "separate request" in str(exc.value.args[0])

    def test_many_short_with_few_long_passes(self):
        short = ' OR '.join([f'"q{i}"' for i in range(20)])
        long_part = ' OR '.join([LONG_PHRASE_A, LONG_PHRASE_B])
        validate_search_terms(f"{short} OR {long_part}")

    def test_phrase_at_threshold_not_counted_long(self):
        exactly_80 = '"' + ("x" * 80) + '"'
        terms = ' OR '.join([exactly_80] * 10)
        validate_search_terms(terms)

    def test_unquoted_long_strings_ignored(self):
        validate_search_terms(("z" * 500) + " OR " + ("y" * 500))

    def test_validate_search_terms_rejects_leading_wildcard(self):
        with pytest.raises(APIQueryParamsError):
            validate_search_terms("*phone")


class TestValidateWildcards:
    """oxjob #337: unsupported wildcard shapes must fail loud + kind, not reach ES
    as a raw parse error (leading) or silently degrade to a literal (short prefix)."""

    def test_empty_and_non_str_pass(self):
        validate_wildcards("")
        validate_wildcards(None)
        validate_wildcards(123)

    def test_plain_text_passes(self):
        validate_wildcards("machine learning")

    def test_supported_wildcards_pass(self):
        # trailing >=3-char prefix, mid-word, single-char ?
        validate_wildcards("phone*")
        validate_wildcards("behavi*or")
        validate_wildcards("wom?n")
        validate_wildcards("title has chem*stry")

    def test_trailing_question_mark_passes(self):
        # a real "?" used as punctuation is not a leading/short wildcard
        validate_wildcards("what is this?")
        validate_wildcards("why? because")

    def test_bare_star_and_question_pass(self):
        # length-1 tokens are not treated as wildcards today; don't newly reject them
        validate_wildcards("who * what")
        validate_wildcards("who ? what")

    @pytest.mark.parametrize("terms", ["*phone", "?cycle", "*cycle", "find *phone now"])
    def test_leading_wildcard_rejected(self, terms):
        with pytest.raises(APIQueryParamsError) as exc:
            validate_wildcards(terms)
        assert "Leading wildcard" in str(exc.value.args[0])

    @pytest.mark.parametrize("terms", ["ab*", "a*", "ab*cd", "go ab* now"])
    def test_short_prefix_wildcard_rejected(self, terms):
        with pytest.raises(APIQueryParamsError) as exc:
            validate_wildcards(terms)
        assert "at least 3 leading characters" in str(exc.value.args[0])

    @pytest.mark.parametrize("terms", ['"bar*"', '"wom?n"', '"behavi*or"'])
    def test_single_word_wildcard_in_quotes_passes(self, terms):
        # zd#9063: quotes around a single word are a no-op (a one-token phrase is just
        # the word), so a single quoted wildcard is accepted -- it's unwrapped upstream
        # by strip_singleton_wildcard_quotes and runs on the no-stem field. Per-token
        # shape rules are still enforced (see below).
        validate_wildcards(terms)

    @pytest.mark.parametrize(
        "terms,needle",
        [
            ('"ab*"', "at least 3 leading characters"),  # short prefix inside quotes
            ('"*ology"', "Leading wildcard"),            # leading wildcard inside quotes
        ],
    )
    def test_single_word_wildcard_in_quotes_shape_still_checked(self, terms, needle):
        with pytest.raises(APIQueryParamsError) as exc:
            validate_wildcards(terms)
        assert needle in str(exc.value.args[0])

    def test_multiword_wildcard_phrase_as_one_or_arm_passes(self):
        # oxjob #2860: a multi-word quoted wildcard that is one OR-arm runs as its own
        # intervals operand now, so it is checked as if it were the whole search.
        validate_wildcards('"smart* phone" OR surgery')

    @pytest.mark.parametrize("terms", ['"smart* phone"', '"smart phone*"', '"smart wom?n"'])
    def test_adjacency_wildcard_phrase_passes(self, terms):
        # oxjob #355 Goal A: a MULTI-token quoted wildcard phrase WITHOUT proximity is an
        # adjacency phrase, compiled to an ES intervals query (ordered, max_gaps=0), so
        # validation must NOT reject it.
        validate_wildcards(terms)

    def test_abc_star_passes_but_ab_star_fails(self):
        validate_wildcards("abc*")  # 3-char prefix ok
        with pytest.raises(APIQueryParamsError):
            validate_wildcards("ab*")

    @pytest.mark.parametrize("terms", ['"smart phone*"~3', '"smart wom?n"~3'])
    def test_wildcard_in_quoted_proximity_passes(self, terms):
        # oxjob #355: a wildcard inside a quoted PROXIMITY phrase is supported (it
        # compiles to an ES intervals query), so validation must NOT reject it.
        validate_wildcards(terms)

    @pytest.mark.parametrize(
        "terms,needle",
        [
            ('"smart *phone"~3', "Leading wildcard"),
            ('"smart ab*"~3', "at least 3 leading characters"),
        ],
    )
    def test_bad_wildcard_shape_in_proximity_still_rejected(self, terms, needle):
        # #337's leading / short-prefix rejections still apply inside a proximity phrase.
        with pytest.raises(APIQueryParamsError) as exc:
            validate_wildcards(terms)
        assert needle in str(exc.value.args[0])


class TestStripSingletonWildcardQuotes:
    """zd#9063: quotes around a single word are a no-op in the OCS search contract,
    so a single quoted wildcard is unwrapped to its bare form (ES query_string drops
    a wildcard inside quotes; the bare form runs on the no-stem field)."""

    @pytest.mark.parametrize(
        "given,expected",
        [
            ('"machin*"', "machin*"),
            ('"wom?n"', "wom?n"),
            ('("manufactur*")', "(manufactur*)"),       # the zd#9063 query, parens kept
            ('"bar*" OR "comput*"', "bar* OR comput*"),  # each arm unwrapped
            ('"behavi*or"', "behavi*or"),                # embedded wildcard, no whitespace
        ],
    )
    def test_unwraps_single_word_wildcard(self, given, expected):
        assert strip_singleton_wildcard_quotes(given) == expected

    @pytest.mark.parametrize(
        "given",
        [
            '"manufacturing"',        # single word, NO wildcard -> left alone
            '"smart* phone"',         # multi-word phrase -> real adjacency semantics
            '"smart phone*"~3',       # proximity -> intervals honors the wildcard
            '"bar*"~3',               # single-word proximity (~ neighbor) -> untouched
            '"smart"~3~"comput*"',    # binary proximity -> both operands untouched
            "machin*",                # already bare
            "",
        ],
    )
    def test_leaves_other_shapes_unchanged(self, given):
        assert strip_singleton_wildcard_quotes(given) == given

    def test_non_string_passthrough(self):
        assert strip_singleton_wildcard_quotes(None) is None


class TestWildcardRequiresExact:
    """oxjob #364: a wildcard on a stemmed `.search` field is silently wrong (stemming
    at index time removes the literal prefix), so it must be rejected with a fix-it
    pointing at the no-stem `.search.exact` field. Works-only."""

    @pytest.mark.parametrize(
        "param,exact",
        [
            ("default.search", "default.search.exact"),
            ("title.search", "title.search.exact"),
            ("abstract.search", "abstract.search.exact"),
            ("fulltext.search", "fulltext.search.exact"),
            ("display_name.search", "display_name.search.exact"),
            ("title_and_abstract.search", "title_and_abstract.search.exact"),
        ],
    )
    def test_stemmed_wildcard_rejected_names_exact(self, param, exact):
        with pytest.raises(APIQueryParamsError) as exc:
            validate_wildcard_requires_exact(param, "studies*", "works-v33")
        msg = str(exc.value.args[0])
        assert exact in msg and "exact (no-stem)" in msg

    @pytest.mark.parametrize(
        "param",
        [
            "default.search.exact",
            "title.search.exact",
            "abstract.search.exact",
            "fulltext.search.exact",
            "display_name.search.exact",
            "title_and_abstract.search.exact",
        ],
    )
    def test_exact_field_wildcard_passes(self, param):
        validate_wildcard_requires_exact(param, "studies*", "works-v33")

    def test_no_wildcard_passes(self):
        validate_wildcard_requires_exact("title.search", "machine learning", "works-v33")

    def test_question_mark_wildcard_rejected(self):
        with pytest.raises(APIQueryParamsError):
            validate_wildcard_requires_exact("title.search", "wom?n", "works-v33")

    def test_non_works_index_not_gated(self):
        # Other entities have no no-stem search path; don't break their wildcards.
        validate_wildcard_requires_exact("display_name.search", "foo*", "authors-v1")
        validate_wildcard_requires_exact("default.search", "foo*", "sources-v1")

    def test_field_without_exact_sibling_not_gated(self):
        # keyword/raw_* `.search` fields have no `.search.exact` sibling.
        validate_wildcard_requires_exact("keyword.search", "foo*", "works-v33")
        validate_wildcard_requires_exact("raw_author_name.search", "foo*", "works-v33")

    def test_quoted_proximity_wildcard_not_gated(self):
        # `"smart phone*"~3` routes to a no-stem ES intervals query (oxjob #355);
        # the wildcard is inside quotes, so the stemmed-field gate must not fire.
        validate_wildcard_requires_exact("title.search", '"smart phone*"~3', "works-v33")


class TestTopLevelSearchWildcard:
    """oxjob #364: the top-level `?search=` path is stemmed by default; a wildcard there
    must require the exact route (the `search.exact=` param)."""

    def test_stemmed_top_level_wildcard_rejected(self):
        with pytest.raises(APIQueryParamsError) as exc:
            validate_top_level_search_wildcard("studies*", "works-v33", is_exact=False)
        assert "search.exact=" in str(exc.value.args[0])

    def test_exact_route_passes(self):
        validate_top_level_search_wildcard("studies*", "works-v33", is_exact=True)

    def test_no_wildcard_passes(self):
        validate_top_level_search_wildcard("climate change", "works-v33", is_exact=False)

    def test_non_works_not_gated(self):
        validate_top_level_search_wildcard("studies*", "authors-v1", is_exact=False)


class TestProximityWildcard:
    """oxjob #355: `"smart phone*"~3` (wildcard inside a quoted proximity phrase) must
    compile to an ES `intervals` query — query_string silently drops the wildcard."""

    def test_has_proximity_wildcard_true(self):
        assert SearchOpenAlex(search_terms='"smart phone*"~3').has_proximity_wildcard()
        assert SearchOpenAlex(search_terms='"smart wom?n"~3').has_proximity_wildcard()

    @pytest.mark.parametrize(
        "terms",
        ['"smart phone"~3', "phone*", "machine learning", '"smart phone*"', "smart*"],
    )
    def test_has_proximity_wildcard_false(self, terms):
        # plain proximity, plain wildcard, plain text, wildcard-in-quotes-without-prox,
        # and a bare wildcard token all stay off the PROXIMITY path (the adjacency
        # `"smart phone*"` case has its own has_adjacent_wildcard_phrase route).
        assert not SearchOpenAlex(search_terms=terms).has_proximity_wildcard()

    def test_builds_intervals_with_prefix_rule(self):
        oa = SearchOpenAlex(
            search_terms='"smart phone*"~3', primary_field="display_name.no_stem"
        )
        q = oa.build_query(skip_citation_boost=True).to_dict()
        field = q["intervals"]["display_name.no_stem"]
        all_of = field["all_of"]
        assert all_of["ordered"] is False
        assert all_of["max_gaps"] == 3  # max_gaps maps 1:1 to slop N (spike-pinned)
        assert all_of["intervals"] == [
            {"match": {"query": "smart"}},
            {"prefix": {"prefix": "phone"}},
        ]

    def test_midword_question_mark_uses_wildcard_rule(self):
        oa = SearchOpenAlex(
            search_terms='"smart wom?n"~3', primary_field="display_name"
        )
        rules = oa.build_query(skip_citation_boost=True).to_dict()[
            "intervals"]["display_name"]["all_of"]["intervals"]
        assert rules[1] == {"wildcard": {"pattern": "wom?n"}}

    def test_combine_fields_ors_with_boost(self):
        # title_and_abstract.search.exact path: primary + secondary, OR'd, secondary boosted.
        oa = SearchOpenAlex(
            search_terms='"smart phone*"~3',
            primary_field="display_name.no_stem",
            secondary_field="abstract.no_stem",
            combine_fields=True,
        )
        q = oa.build_query(skip_citation_boost=True).to_dict()
        should = q["bool"]["should"]
        assert len(should) == 2
        assert "display_name.no_stem" in should[0]["intervals"]
        sec = should[1]["intervals"]["abstract.no_stem"]
        assert sec["boost"] == 0.10
        assert "query_string" not in str(q)  # wildcard NOT dropped to query_string


class TestAdjacentWildcard:
    """oxjob #355 Goal A: `"smart* phone"` (multi-token quoted wildcard phrase, NO
    proximity) is adjacency — it must compile to an ES `intervals` query with
    ordered=true, max_gaps=0, not be dropped to query_string (which loses the wildcard)."""

    @pytest.mark.parametrize("terms", ['"smart* phone"', '"smart phone*"', '"smart wom?n"'])
    def test_has_adjacent_wildcard_phrase_true(self, terms):
        assert SearchOpenAlex(search_terms=terms).has_adjacent_wildcard_phrase()

    @pytest.mark.parametrize(
        "terms",
        # single quoted wildcard token (#364's path), plain exact phrase, proximity
        # wildcard (its own path), plain wildcard, plain text.
        ['"studies*"', '"smart phone"', '"smart phone*"~3', "phone*", "machine learning"],
    )
    def test_has_adjacent_wildcard_phrase_false(self, terms):
        assert not SearchOpenAlex(search_terms=terms).has_adjacent_wildcard_phrase()

    def test_builds_ordered_intervals_with_prefix_rule(self):
        oa = SearchOpenAlex(
            search_terms='"smart* phone"', primary_field="display_name.no_stem"
        )
        q = oa.build_query(skip_citation_boost=True).to_dict()
        all_of = q["intervals"]["display_name.no_stem"]["all_of"]
        assert all_of["ordered"] is True
        assert all_of["max_gaps"] == 0
        assert all_of["intervals"] == [
            {"prefix": {"prefix": "smart"}},
            {"match": {"query": "phone"}},
        ]

    def test_trailing_prefix_token_uses_prefix_rule(self):
        oa = SearchOpenAlex(
            search_terms='"smart phone*"', primary_field="display_name.no_stem"
        )
        rules = oa.build_query(skip_citation_boost=True).to_dict()[
            "intervals"]["display_name.no_stem"]["all_of"]["intervals"]
        assert rules == [
            {"match": {"query": "smart"}},
            {"prefix": {"prefix": "phone"}},
        ]

    def test_combine_fields_ors_with_boost(self):
        oa = SearchOpenAlex(
            search_terms='"smart* phone"',
            primary_field="display_name.no_stem",
            secondary_field="abstract.no_stem",
            combine_fields=True,
        )
        q = oa.build_query(skip_citation_boost=True).to_dict()
        should = q["bool"]["should"]
        assert len(should) == 2
        assert "display_name.no_stem" in should[0]["intervals"]
        assert should[1]["intervals"]["abstract.no_stem"]["boost"] == 0.10
        assert "query_string" not in str(q)  # wildcard NOT dropped to query_string


class TestSplitWildcardToken:
    """oxjob #1260: a wildcard on a token the analyzer splits (`e-cigarette*`, `x-ray*`,
    `APP/PS1*`) must compile to an adjacency `intervals` query over its sub-tokens
    (match `e` + prefix `cigarette`). query_string ran a literal `e-cigarette` prefix,
    which matches no indexed term -> 0 hits, silently (live: 0 vs 10,850 for the
    pre-split `"e cigarette*"`)."""

    @pytest.mark.parametrize(
        "word,parts",
        [
            ("e-cigarette*", ["e", "cigarette*"]),
            ("APP/PS1*", ["APP", "PS1*"]),
            ("state-of-the-art", ["state", "of", "the", "art"]),
            ("smart*", ["smart*"]),
            ("don't*", ["don't*"]),        # UAX#29 MidNumLet: apostrophe keeps the token
            ("1.5*", ["1.5*"]),            # ... and a dot between digits
            ("pre_print*", ["pre_print*"]),  # ExtendNumLet: underscore keeps it
        ],
    )
    def test_analyzer_subtokens_mirror_standard_tokenizer(self, word, parts):
        # Pinned against `_analyze` on works-v34 `display_name.no_stem`.
        assert analyzer_subtokens(word) == parts

    @pytest.mark.parametrize("terms", ["e-cigarette*", "x-ray*", "t-cell*", "APP/PS1*", "wom-?n"])
    def test_has_split_wildcard_token_true(self, terms):
        # On the exact field: on a stemmed one, the `?` after the hyphen in `wom-?n` is a
        # question mark, not a wildcard (oxjob #1327).
        oa = SearchOpenAlex(search_terms=terms, primary_field="display_name.no_stem")
        assert oa.has_split_wildcard_token()

    @pytest.mark.parametrize(
        "terms",
        # atomic wildcard token, plain hyphen token (no wildcard), quoted phrases (their
        # own routes), multi-word unquoted, Lucene-leading `-`.
        ["smart*", "e-cigarette", '"e-cigarette* use"', "e-cigarette* use", "-phone*"],
    )
    def test_has_split_wildcard_token_false(self, terms):
        assert not SearchOpenAlex(search_terms=terms).has_split_wildcard_token()

    def test_bare_split_token_builds_adjacency_intervals(self):
        oa = SearchOpenAlex(search_terms="e-cigarette*", primary_field="display_name.no_stem")
        q = oa.build_query(skip_citation_boost=True).to_dict()
        all_of = q["intervals"]["display_name.no_stem"]["all_of"]
        assert all_of["ordered"] is True
        assert all_of["max_gaps"] == 0
        assert all_of["intervals"] == [
            {"match": {"query": "e"}},
            {"prefix": {"prefix": "cigarette"}},
        ]
        assert "query_string" not in str(q)

    def test_singleton_quoted_form_is_unwrapped_to_same_query(self):
        # `"e-cigarette*"` is unwrapped upstream (zd#9063) -> identical to the bare form.
        bare = SearchOpenAlex(search_terms="e-cigarette*", primary_field="display_name.no_stem")
        quoted = SearchOpenAlex(
            search_terms=strip_singleton_wildcard_quotes('"e-cigarette*"'),
            primary_field="display_name.no_stem",
        )
        assert bare.build_query(skip_citation_boost=True).to_dict() == \
            quoted.build_query(skip_citation_boost=True).to_dict()

    def test_split_token_inside_adjacency_phrase_nests_ordered_rule(self):
        oa = SearchOpenAlex(search_terms='"e-cigarette* use"', primary_field="display_name.no_stem")
        rules = oa.build_query(skip_citation_boost=True).to_dict()[
            "intervals"]["display_name.no_stem"]["all_of"]["intervals"]
        assert rules == [
            {"all_of": {"ordered": True, "max_gaps": 0, "intervals": [
                {"match": {"query": "e"}},
                {"prefix": {"prefix": "cigarette"}},
            ]}},
            {"match": {"query": "use"}},
        ]

    def test_split_token_inside_proximity_keeps_inner_adjacency(self):
        # Outer NEAR is unordered/max_gaps=3; the hyphenated token stays an ordered,
        # gap-0 unit inside it (otherwise `e` could float 3 words away from `cigarette`).
        oa = SearchOpenAlex(search_terms='"e-cigarette* smoking"~3', primary_field="display_name.no_stem")
        all_of = oa.build_query(skip_citation_boost=True).to_dict()[
            "intervals"]["display_name.no_stem"]["all_of"]
        assert all_of["ordered"] is False and all_of["max_gaps"] == 3
        inner = all_of["intervals"][0]["all_of"]
        assert inner["ordered"] is True and inner["max_gaps"] == 0

    def test_plain_split_token_in_phrase_gets_explicit_adjacency(self):
        # A bare intervals `match` on multi-term text is unordered with unlimited gaps by
        # default, so even a NON-wildcard hyphen token needs the nested ordered rule.
        oa = SearchOpenAlex(search_terms='"state-of-the-art device*"', primary_field="display_name.no_stem")
        rules = oa.build_query(skip_citation_boost=True).to_dict()[
            "intervals"]["display_name.no_stem"]["all_of"]["intervals"]
        assert rules[0]["all_of"]["ordered"] is True
        assert [r["match"]["query"] for r in rules[0]["all_of"]["intervals"]] == ["state", "of", "the", "art"]
        assert rules[1] == {"prefix": {"prefix": "device"}}

    def test_combine_fields_ors_with_boost(self):
        oa = SearchOpenAlex(
            search_terms="e-cigarette*",
            primary_field="display_name.no_stem",
            secondary_field="abstract.no_stem",
            combine_fields=True,
        )
        q = oa.build_query(skip_citation_boost=True).to_dict()
        should = q["bool"]["should"]
        assert len(should) == 2
        assert "display_name.no_stem" in should[0]["intervals"]
        assert should[1]["intervals"]["abstract.no_stem"]["boost"] == 0.10

    @pytest.mark.parametrize("terms", ["e-cigarette*", "x-ray*", "t-cell*", '"e-cigarette*"', '"e-cigarette* use"'])
    def test_hyphenated_wildcard_with_3char_subtoken_passes_validation(self, terms):
        validate_wildcards(terms)

    def test_short_subtoken_prefix_rejected_with_split_explanation(self):
        with pytest.raises(APIQueryParamsError) as exc:
            validate_wildcards("covid-19*")
        msg = str(exc.value.args[0])
        assert "at least 3 leading characters" in msg
        assert 'splits "covid-19*" into the words "covid", "19*"' in msg

    def test_two_wildcard_budget_measures_effective_prefix(self):
        # `x-ray*` anchors on `ray` (3) — under the 4-char two-wildcard floor.
        with pytest.raises(APIQueryParamsError) as exc:
            validate_wildcards('"x-ray* t-cell*"')
        assert "at least 4 leading characters" in str(exc.value.args[0])
        validate_wildcards('"x-rays* t-cell*"')  # `rays` (4) + `cell` (4) is fine


class TestBooleanSpanOperands:
    """oxjob #2860: inside a Boolean, an operand only an `intervals` query reads right (a
    wildcard on a hyphenated word, a wildcard in a quoted proximity or adjacency phrase,
    binary proximity) ran on query_string with the rest, which dropped the wildcard or
    ran a prefix no indexed term has: `(meta-analy* OR zzzqqq)` = 0 vs 806,972 live.
    Such a Boolean is now read into a tree and each operand built on its own."""

    TA = dict(primary_field="display_name.no_stem", secondary_field="abstract.no_stem", combine_fields=True)

    @pytest.mark.parametrize(
        "terms,tree",
        [
            ("(vap* OR e-cig*)", ("or", [("leaf", "vap*", False), ("leaf", "e-cig*", False)], False)),
            ("(meta-analy* OR zzzqqq)", ("or", [("leaf", "meta-analy*", False), ("leaf", "zzzqqq", False)], False)),
            ("(e-cigarette* OR zzzqqq)", ("or", [("leaf", "e-cigarette*", False), ("leaf", "zzzqqq", False)], False)),
            ("covid-19 AND long-term*", ("and", [("leaf", "covid-19", False), ("leaf", "long-term*", False)], False)),
            ('("systematic review" OR meta-analy*)',
             ("or", [("leaf", '"systematic review"', False), ("leaf", "meta-analy*", False)], False)),
            ("(meta-analy* AND randomi*)", ("and", [("leaf", "meta-analy*", False), ("leaf", "randomi*", False)], False)),
            ('("developing countr*"~0 OR zzzqqq)',
             ("or", [("leaf", '"developing countr*"~0', False), ("leaf", "zzzqqq", False)], False)),
            ('("smart phone*"~3 OR zzzqqq)', ("or", [("leaf", '"smart phone*"~3', False), ("leaf", "zzzqqq", False)], False)),
            ('("systematic review*"~0 OR meta-analy* OR metaanaly*)',
             ("or", [("leaf", '"systematic review*"~0', False), ("leaf", "meta-analy*", False),
                     ("leaf", "metaanaly*", False)], False)),
            # a bare run with a split token: its words AND, so the token runs alone
            ("e-cigarette* use", ("and", [("leaf", "e-cigarette*", False), ("leaf", "use", False)], False)),
            ("covid NOT meta-analy*", ("and", [("leaf", "covid", False), ("leaf", "meta-analy*", True)], False)),
            ('("smart"~3~"phone*" OR zzzqqq)', ("or", [("leaf", '"smart"~3~"phone*"', False), ("leaf", "zzzqqq", False)], False)),
            ('("smart* phone" OR zzzqqq)', ("or", [("leaf", '"smart* phone"', False), ("leaf", "zzzqqq", False)], False)),
            ("NOT (meta-analy* OR x)", ("or", [("leaf", "meta-analy*", False), ("leaf", "x", False)], True)),
            ("a AND (b OR e-cig*) NOT c",
             ("and", [("leaf", "a", False), ("or", [("leaf", "b", False), ("leaf", "e-cig*", False)], False),
                      ("leaf", "c", True)], False)),
            # an unpaired parenthesis and a dangling operator are repaired as query_string's cleaner does
            ("(meta-analy* OR", ("leaf", "meta-analy*", False)),
            ("(meta-analy*)", ("leaf", "meta-analy*", False)),
            # NOT binds the next word only, as the engine reads `NOT dog cat` (core/search_negation.py)
            ("NOT covid-19 long-term*", ("and", [("leaf", "covid-19", True), ("leaf", "long-term*", False)], False)),
            # punctuation alone is no word
            ("meta-analy* & review", ("and", [("leaf", "meta-analy*", False), ("leaf", "review", False)], False)),
            ("NOT (NOT meta-analy*)", ("leaf", "meta-analy*", False)),
        ],
    )
    def test_tree(self, terms, tree):
        assert span_boolean_tree(terms) == tree

    @pytest.mark.parametrize(
        "terms",
        [
            # the metric's controls: no operand needs intervals, so nothing changes
            '("developing countries"~2 OR zzzqqq)', "(metaanaly* OR zzzqqq)", "vap*", "e-cig*",
            # one shape as the whole search keeps its own intervals route
            "meta-analy*", '"smart phone*"~3', '"smart* phone"', '"smart"~3~"phone"',
            # plain Booleans and searches
            "kelp OR urchin AND otter", '"climate change" AND (policy OR law)', "covid-19", "",
        ],
    )
    def test_not_a_span_boolean(self, terms):
        assert span_boolean_tree(terms) is None

    @pytest.mark.parametrize("terms", ["x-ray* AND OR y", '("a b"~3~"c"~"d*" OR x)', "() AND meta-analy*"])
    def test_unreadable_span_boolean_is_a_400_not_a_silent_answer(self, terms):
        with pytest.raises(APIQueryParamsError) as exc:
            span_boolean_tree(terms)
        assert "can't read" in str(exc.value.args[0])
        with pytest.raises(APIQueryParamsError):
            validate_wildcards(terms)

    def test_or_of_split_token_builds_intervals_operand(self):
        q = SearchOpenAlex(search_terms="(meta-analy* OR zzzqqq)", **self.TA).build_query(
            skip_citation_boost=True).to_dict()
        should = q["bool"]["should"]
        assert q["bool"]["minimum_should_match"] == 1 and len(should) == 2
        title = should[0]["bool"]["should"][0]["intervals"]["display_name.no_stem"]["all_of"]
        assert title["ordered"] is True and title["max_gaps"] == 0
        assert title["intervals"] == [{"match": {"query": "meta"}}, {"prefix": {"prefix": "analy"}}]
        # the plain operand still runs as a plain search of its own
        assert "meta-analy" not in str(should[1])

    def test_proximity_wildcard_operand_keeps_its_wildcard(self):
        q = SearchOpenAlex(search_terms='("developing countr*"~0 OR zzzqqq)', **self.TA).build_query(
            skip_citation_boost=True).to_dict()
        rule = q["bool"]["should"][0]["bool"]["should"][0]["intervals"]["display_name.no_stem"]["all_of"]
        assert rule["ordered"] is False and rule["max_gaps"] == 0
        assert rule["intervals"] == [{"match": {"query": "developing"}}, {"prefix": {"prefix": "countr"}}]

    def test_and_and_not_operands(self):
        q = SearchOpenAlex(search_terms="covid NOT meta-analy*", **self.TA).build_query(
            skip_citation_boost=True).to_dict()
        must = q["bool"]["must"]
        assert len(must) == 2
        negated = next(m["bool"] for m in must if "must_not" in m.get("bool", {}))
        assert negated["must"] == [{"match_all": {}}]
        assert "intervals" in str(negated["must_not"])

    def test_each_operand_gets_the_alternate_titles_variant(self):
        # As the OQL executor builds each leaf: every operand is found in any title.
        q = SearchOpenAlex(
            search_terms="(meta-analy* OR zzzqqq)", alternate_titles=True, **self.TA
        ).build_query(skip_citation_boost=True).to_dict()
        for operand in q["bool"]["should"]:
            assert "alternate_titles.no_stem" in str(operand["dis_max"])

    def test_citation_boost_wraps_the_whole_boolean_once(self):
        q = SearchOpenAlex(search_terms="(meta-analy* OR zzzqqq)", **self.TA).build_query().to_dict()
        assert str(q).count("function_score") == 1

    def test_plain_arms_collapse_into_one_query_string(self):
        # A long Boolean with one span operand stays two queries, not one per term.
        # letters only: a letters-and-digits word adds its own formula spelling (oxjob #365)
        words = [f"term{a}{b}" for a in "abcde" for b in "abcdefghij"]
        terms = "(" + " OR ".join(words) + " OR e-cig*)"
        q = SearchOpenAlex(search_terms=terms, **self.TA).build_query(skip_citation_boost=True).to_dict()
        should = q["bool"]["should"]
        assert len(should) == 2
        assert str(should).count("query_string") == 1
        assert "termej" in str(should[1])

    def test_negated_arm_stays_apart(self):
        # Lucene reads `a OR NOT b` as `a AND NOT b`, so a negated arm never joins the plain ones.
        q = SearchOpenAlex(search_terms="(a OR b OR NOT c OR e-cig*)", **self.TA).build_query(
            skip_citation_boost=True).to_dict()
        should = q["bool"]["should"]
        assert len(should) == 3
        assert any("must_not" in str(arm) for arm in should)

    def test_half_space_word_in_span_boolean_builds(self):
        # The typed text keeps its joiner; each operand spells its own half-space word.
        q = SearchOpenAlex(search_terms="(\u0645\u06cc\u200c\u0634\u0648\u062f OR meta-analy*)", **self.TA)
        assert "intervals" in str(q.build_query(skip_citation_boost=True).to_dict())

    @pytest.mark.parametrize(
        "terms",
        ["(vap* OR e-cig*)", '("developing countr*"~0 OR zzzqqq)', "a AND (b OR e-cig*) NOT c",
         '("smart* phone" OR zzzqqq)', "covid-19 AND long-term*"],
    )
    def test_operands_never_reenter(self, terms):
        for operand in span_boolean_leaves(span_boolean_tree(terms)):
            assert span_boolean_tree(operand) is None

    def test_parenthesized_tokens_are_structure_not_one_token(self):
        assert not SearchOpenAlex(search_terms="(a*)OR(b*)", primary_field="display_name.no_stem").has_split_wildcard_token()
        assert not SearchOpenAlex(search_terms="e-cig\\*", primary_field="display_name.no_stem").has_split_wildcard_token()

    def test_plain_boolean_query_unchanged(self):
        # No intervals operand: the one query_string, as before.
        q = SearchOpenAlex(search_terms="(metaanaly* OR zzzqqq)", **self.TA).build_query(
            skip_citation_boost=True).to_dict()
        assert "query_string" in q

    @pytest.mark.parametrize(
        "terms",
        ['("smart* phone" OR surgery)', '("smart"~3~"phone*" OR x)', "(vap* OR e-cig*)", "covid-19 AND long-term*"],
    )
    def test_operands_pass_validation(self, terms):
        validate_wildcards(terms)

    def test_each_operand_keeps_its_own_wildcard_rules(self):
        # The split-token short-prefix rule still applies to an operand in a Boolean.
        with pytest.raises(APIQueryParamsError) as exc:
            validate_wildcards("(covid-19* OR x)")
        assert 'splits "covid-19*"' in str(exc.value.args[0])


class TestBinaryProximity:
    """oxjob #355 Goal B: `"A"~N~"B"` (two separate quoted operands NEAR each other,
    OQL `"A" within N words of "B"`) compiles to an ES `intervals` query with one
    sub-interval per operand, combined ordered=false/max_gaps=N. No wildcard required;
    `match_phrase`+slop can't express it (slop is whole-phrase)."""

    @pytest.mark.parametrize(
        "terms",
        ['"smart"~3~"phone"', '"machine learning"~5~"neural network"', '"smart*"~3~"phone"'],
    )
    def test_has_binary_proximity_true(self, terms):
        assert SearchOpenAlex(search_terms=terms).has_binary_proximity()

    @pytest.mark.parametrize(
        "terms",
        # single-phrase proximity, adjacency, plain wildcard, plain text — none binary.
        ['"smart phone"~3', '"smart* phone"', "phone*", "machine learning", '"smart"~3'],
    )
    def test_has_binary_proximity_false(self, terms):
        assert not SearchOpenAlex(search_terms=terms).has_binary_proximity()

    def test_single_word_operands(self):
        oa = SearchOpenAlex(
            search_terms='"smart"~3~"phone"', primary_field="display_name.no_stem"
        )
        all_of = oa.build_query(skip_citation_boost=True).to_dict()[
            "intervals"]["display_name.no_stem"]["all_of"]
        assert all_of["ordered"] is False
        assert all_of["max_gaps"] == 3
        assert all_of["intervals"] == [
            {"match": {"query": "smart"}},
            {"match": {"query": "phone"}},
        ]

    def test_multiword_phrase_operands_become_adjacency_subintervals(self):
        oa = SearchOpenAlex(
            search_terms='"machine learning"~5~"neural network"',
            primary_field="display_name.no_stem",
        )
        all_of = oa.build_query(skip_citation_boost=True).to_dict()[
            "intervals"]["display_name.no_stem"]["all_of"]
        assert all_of["ordered"] is False and all_of["max_gaps"] == 5
        assert all_of["intervals"] == [
            {"all_of": {"ordered": True, "max_gaps": 0, "intervals": [
                {"match": {"query": "machine"}}, {"match": {"query": "learning"}}]}},
            {"all_of": {"ordered": True, "max_gaps": 0, "intervals": [
                {"match": {"query": "neural"}}, {"match": {"query": "network"}}]}},
        ]

    def test_wildcard_operand_uses_prefix_rule(self):
        oa = SearchOpenAlex(
            search_terms='"smart*"~3~"phone"', primary_field="display_name.no_stem"
        )
        rules = oa.build_query(skip_citation_boost=True).to_dict()[
            "intervals"]["display_name.no_stem"]["all_of"]["intervals"]
        assert rules[0] == {"prefix": {"prefix": "smart"}}
        assert "query_string" not in str(oa.build_query(skip_citation_boost=True).to_dict())


class TestIntervalsWildcardBudget:
    """oxjob #355 perf guard: cap prefix-expansion cost inside one `intervals` query.
    >=2 wildcards multiply postings expansion (`"pro* pro*"` ~265ms live on works-v33);
    bound it to <=2 wildcards, each trailing-`*` prefix >=4 chars when two are present.
    A lone wildcard is untouched (keeps #337's >=3-char floor)."""

    @pytest.mark.parametrize(
        "terms",
        ['"smart phone*"~3', '"smart* phone"', '"comp* scie*"', '"prot*"~4~"pret*"',
         '"machine learning"~5~"neural network"'],
    )
    def test_within_budget_passes(self, terms):
        validate_wildcards(terms)  # no raise

    @pytest.mark.parametrize("terms", ['"big* cat* dog*"', '"a* b* c*"'])
    def test_three_or_more_wildcards_rejected(self, terms):
        with pytest.raises(APIQueryParamsError) as exc:
            validate_wildcards(terms)
        assert "wildcard" in str(exc.value).lower()

    @pytest.mark.parametrize(
        "terms", ['"pro* pro*"', '"pre* pro*"', '"pro*"~3~"pre*"'])
    def test_two_short_prefixes_rejected(self, terms):
        with pytest.raises(APIQueryParamsError) as exc:
            validate_wildcards(terms)
        assert "4 leading characters" in str(exc.value)

    @pytest.mark.parametrize("terms", ['"prot* prot*"', '"comp* scie*"', '"prot*"~3~"pret*"'])
    def test_two_long_prefixes_allowed(self, terms):
        validate_wildcards(terms)  # no raise


class TestSearchInputNormalization:
    """oxjob #191.2 Case 6a: curly quotes / whitespace lookalikes must not
    silently degrade phrase + boolean searches to keyword searches."""

    def test_passthrough_plain_ascii(self):
        assert normalize_search_input('"climate change"') == '"climate change"'
        assert normalize_search_input("machine learning") == "machine learning"

    def test_handles_empty_and_non_str(self):
        assert normalize_search_input("") == ""
        assert normalize_search_input(None) is None

    def test_curly_double_quotes_to_straight(self):
        assert normalize_search_input("“climate change”") == '"climate change"'

    @pytest.mark.parametrize(
        "curly",
        [
            "“climate change adaptation”",
            '“BENZYL ALCOHOL” AND (“δp” OR “δd”)',
        ],
    )
    def test_curly_phrase_detected_as_phrase(self, curly):
        """Curly-quoted query must be recognized as a phrase, not keywords."""
        assert SearchOpenAlex(search_terms=curly).has_phrase() is True

    def test_curly_phrase_query_equals_straight_phrase_query(self):
        """The whole point: curly == straight result query (no degradation)."""
        curly = SearchOpenAlex(search_terms="“climate change”").build_query()
        straight = SearchOpenAlex(search_terms='"climate change"').build_query()
        assert curly.to_dict() == straight.to_dict()

    def test_curly_boolean_detected(self):
        """Boolean operators around curly quotes still trigger boolean path."""
        oa = SearchOpenAlex(search_terms='“a” AND “b”')
        assert oa.is_boolean_search() is True
        assert oa.has_phrase() is True

    def test_apostrophe_not_treated_as_phrase(self):
        """Single curly apostrophe (children's) must NOT become a phrase."""
        oa = SearchOpenAlex(search_terms="children’s literature")
        assert oa.search_terms == "children's literature"
        assert oa.has_phrase() is False
        plain = SearchOpenAlex(search_terms="children's literature")
        assert oa.build_query().to_dict() == plain.build_query().to_dict()

    @pytest.mark.parametrize("ws", [" ", " ", " "])
    def test_space_lookalikes_become_space(self, ws):
        assert (
            normalize_search_input(f'"climate{ws}change"') == '"climate change"'
        )

    @pytest.mark.parametrize("zw", ["​", "‌", "‍", "﻿", "­"])
    def test_zero_width_chars_removed(self, zw):
        assert normalize_search_input(f"climate{zw}change") == "climatechange"
