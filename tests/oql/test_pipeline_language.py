"""The pipeline language (oxjob #1530; spec #1512 SYNTAX.md and work/oql_draft.md).

`get works where ...; then group those works by ...; then summarize using ...` parses to
OQO splits (`group_by`) and a `calculate` list, renders back in the pipeline style,
and every limit or type slip is a loud error with a fix.
"""
import os

import pytest
import yaml

from query_translation.diagnostics import OQLError
from query_translation.oql_lang import parse, render
from query_translation.oqo import OQO, GroupBy, Measure, MeasureFilter
from query_translation.oqo_canonicalizer import canonicalize_oqo

CORPUS = os.path.join(os.path.dirname(__file__), "..", "..", "docs", "oql", "corpus.yaml")

from tests.oql._echo import modern


def _canon(q):
    return canonicalize_oqo(parse(q))


def _flat(text):
    """The one-line form of a (possibly multi-line) canonical render."""
    return " ".join(text.replace(";\n", "; ").split())


# The #1512 examples that don't walk (work/oql_draft.md 1-3, 6, 9, 10, 13-17; ids
# for names). Each is already canonical, so it must echo itself. The ones that list
# values, searches or conditions now echo as `compare` (tests/oql/test_compare.py).
EXAMPLES = [
    "get works where country is (KE) and year >= (2015); then group those works by year; "
    "then summarize using percent open access",
    "get works where institution is (I63966007); then group those works by open access "
    "status; then summarize using count, mean FWCI",
    "get works where institution is (I63966007); then group those works by author; then "
    "summarize using mean FWCI",
    "get works where title-abstract has (kelp); then group those works by author where "
    "count of those works > (10) and co-author is not (A5023888391)",
    "get works where country is (KE) and year >= (2015); then group those works by funder; "
    "then summarize using count, mean citations",
    "get works where topic is in (col_abc123); then group those works by institution where "
    "collaborator is not (I63966007); then summarize using count",
]


@pytest.mark.parametrize("q", EXAMPLES)
def test_example_echoes_itself(q):
    oqo = _canon(q)
    assert oqo.uses_pipeline
    assert _flat(render(oqo)) == modern(q)


@pytest.mark.parametrize("q", EXAMPLES)
def test_example_round_trips(q):
    oqo = _canon(q)
    assert _canon(render(oqo)).to_dict() == oqo.to_dict()
    assert OQO.from_dict(oqo.to_dict()).to_dict() == oqo.to_dict()


def test_example_15_plain_authors_query_stays_classic_until_launch():
    q = "get authors where last known institution is (I136199984) and h-index > (50)"
    oqo = _canon(q)
    assert not oqo.uses_pipeline
    assert render(oqo) == ("authors where last known institution is (I136199984) "
                           "and h-index > (50)")
    assert render(oqo, style="pipeline") == modern(q)


def test_oqo_shape():
    oqo = _canon(EXAMPLES[3])
    g = oqo.group_by[0]
    assert g.column_id == "authorships.author.id"
    assert isinstance(g.where.filters[1], MeasureFilter) or isinstance(
        g.where.filters[0], MeasureFilter)
    assert {f.to_dict().get("column_id") for f in g.where.filters} >= {"co_author"}
    oqo = _canon(EXAMPLES[1])
    assert oqo.calculate == [Measure("count"), Measure("mean", "fwci")]
    assert [m.key for m in oqo.calculate] == ["count", "mean_fwci"]


def test_bins_and_values():
    oqo = _canon("get works where institution is (I1); then group those works into "
                 "citation count bins at (1, 10, 100); then group those works again into "
                 "FWCI bins of (0.5)")
    assert oqo.group_by[0] == GroupBy(column_id="cited_by_count", bins={"at": [1, 10, 100]})
    assert oqo.group_by[1] == GroupBy(column_id="fwci", bins={"of": 0.5})
    assert _flat(render(oqo)) == modern(
        "get works where institution is (I1); then group those works into citation count "
        "bins at (1, 10, 100); then group those works again into FWCI bins of (0.5)")


@pytest.mark.parametrize("typed,canonical", [
    # `again`, `those works`, `;` are optional on input; canonical adds them
    ("get works where year > (2020) then group by year then group by type",
     "get works where year > (2020); then group those works by year; then group those "
     "works again by type"),
    # the classic group-by plus a calculation
    ("works where published after 2020 group by year; then summarize using count",
     "get works where year > (2020); then group those works by year; then summarize using count"),
    ("get works where year > (2020); then group by year; then summarize using average FWCI and "
     "number of works",
     "get works where year > (2020); then group those works by year; then summarize using mean "
     "FWCI, count"),
    # on author groups, `author is ...` can only mean each group's own author
    ("get works where year > (2020); then group those works by author where author is "
     "not in (col_abc)",
     "get works where year > (2020); then group those works by author where that author "
     "is not in (col_abc)"),
])
def test_lenient_input_renders_canonical(typed, canonical):
    assert _flat(render(_canon(typed), style="pipeline")) == modern(canonical)


def test_the_launch_switch_renders_every_query_as_a_pipeline(monkeypatch):
    # the launch sets OQL_CANONICAL_STYLE=pipeline (read into CANONICAL_STYLE)
    from query_translation import oql_lang
    monkeypatch.setattr(oql_lang, "CANONICAL_STYLE", "pipeline")
    assert _flat(render(_canon("works where published since 2020 group by year, type"))) == modern(
        "get works where year >= (2020); then group those works by year; then group "
        "those works again by type")
    assert render(_canon("works where type is not (review)")) == modern(
        "get works where type is not (review)")


def test_a_plain_query_in_the_pipeline_style_keeps_its_url_and_builder_tree(monkeypatch):
    # the website's builder reads oql_render_v2; the flip changes only the text, and a
    # plain query keeps today's executor, so it gets no pipeline check (#1536)
    from flask import Flask
    from query_translation import oql_lang
    from query_translation.validator import ValidationResult
    from query_translation.views import render_all_formats
    monkeypatch.setattr(oql_lang, "CANONICAL_STYLE", "pipeline")
    oqo = parse("works where published since 1976 group by topic, year")
    with Flask(__name__).test_request_context("/"):
        out = render_all_formats(oqo, ValidationResult(valid=True, errors=[], warnings=[]),
                                 sort_operands=False)
    assert out["oql_oneline"] == modern(
        "get works where year >= (1976); then group those works by topic; then group "
        "those works again by year")
    assert out["oql_render_v2"]["lines"]
    assert out["oxurl"].startswith("/works?")
    assert "check" not in out and out["validation"]["errors"] == []


def test_classic_queries_render_classic():
    assert render(_canon("works where published since 2020 group by year, type")) == (
        "works where year >= (2020) group by year, type")


@pytest.mark.parametrize("typed,pipeline", [
    ("works where type is not (review)", "get works where type is not (review)"),
    ("works where institution is (not I1 and not I2)",
     "get works where institution is not (I1 or I2)"),
    ("works where institution is not in collection (col_abc)",
     "get works where institution is not in (col_abc)"),
    ("works where title-abstract has ((asthma OR wheeze) NOT (pediatric OR child))",
     "get works where title-abstract has ((asthma OR wheeze) NOT (child OR pediatric))"),
    ("works where published since 2020 sample 100 seed 4",
     "get works where year >= (2020); then sample (100) of those works with seed (4)"),
])
def test_pipeline_style(typed, pipeline):
    oqo = _canon(typed)
    assert _flat(render(oqo, style="pipeline")) == modern(pipeline)
    assert _canon(pipeline).to_dict() == oqo.to_dict()


def test_in_sets():
    assert _canon("get works where institution is in (I1, I2)").to_dict() ==\
        _canon("works where institution is (I1 or I2)").to_dict()
    assert _canon("get works where topic is in (col_x)").filter_rows[0].operator ==\
        "in collection"


def test_every_corpus_row_round_trips_in_pipeline_style():
    rows = yaml.safe_load(open(CORPUS))["rows"]
    n = 0
    for r in rows:
        q = r.get("oql")
        try:
            oqo = _canon(q) if q else None
        except Exception:
            continue
        if oqo is None:
            continue
        out = render(oqo, style="pipeline")
        assert _canon(out).to_dict() == oqo.to_dict(), (r["id"], q, out)
        n += 1
    assert n > 100


# -- loud errors with fixes (ACCEPTANCE test 3) ----------------------------------
def _err(q):
    with pytest.raises(OQLError) as ei:
        parse(q)
    e = ei.value
    assert e.fixit, e.code
    return e


def test_fourth_split():
    e = _err("get works where year > (2020); then group those works by year; then group "
             "those works again by type; then group those works again by language; then "
             "group those works again by country")
    assert e.code == "OQL_TOO_MANY_SPLITS" and "3" in e.message


def test_list_over_100():
    ids = ", ".join(f"I{i}" for i in range(1, 102))
    e = _err(f"get works where year > (2020); then group those works by institution in ({ids})")
    assert e.code == "OQL_LIST_TOO_LONG" and "100" in e.message


def test_search_over_5_operators():
    e = _err('get works where year > (2020); then group those works by title-abstract '
             'search in ((a OR b OR c OR d OR e OR f OR g))')
    assert e.code == "OQL_SEARCH_TOO_COMPLEX" and "5" in e.message


def test_search_at_5_operators_is_fine():
    parse('get works where year > (2020); then group those works by title-abstract '
          'search in ((a OR b OR c OR d OR e OR f))')


def test_decimal_needs_bins():
    e = _err("get works where year > (2020); then group those works by FWCI")
    assert e.code == "OQL_DECIMAL_NEEDS_BINS" and "bins" in e.fixit


def test_wrong_set_noun():
    e = _err("get works where year > (2020); then group those authors by year")
    assert e.code == "OQL_WRONG_SET" and "those works" in e.fixit


def test_walk_parses_since_rung_2():
    # walks shipped in oxjob #1535 (tests/oql/test_walks.py has the rest)
    o = parse("get works where year > (2020); then get each author of those works")
    assert [w.to_dict() for w in o.walks] == [
        {"column_id": "authorships.author.id", "each": True}]


def test_step_after_calculate():
    e = _err("get works where year > (2020); then summarize using count; then group those works "
             "by year")
    assert e.code == "OQL_STEP_AFTER_SUMMARY"


@pytest.mark.parametrize("q,code", [
    ("get works where year > (2020); then summarize using mean type", "OQL_BAD_MEASURE"),
    ("get works where year > (2020); then summarize using percent year", "OQL_BAD_MEASURE"),
    ("get works where year > (2020); then summarize using total", "OQL_BAD_MEASURE"),
    ("get works where year > (2020); then group those works by year where h-index > (20)",
     "OQL_BAD_GROUP_FILTER"),
    ("get works where year > (2020); then group those works by institution where "
     "co-author is not (A1)", "OQL_BAD_GROUP_FILTER"),
    ("get works where year > (2020); then group those works by author where count of "
     "those works > (x)", "OQL_BAD_NUMBER"),
    ("get works where year > (2020); then group those works into type bins at (1, 2)",
     "OQL_BAD_BINS"),
    ("get works where year > (2020); then group those works into citation count bins at "
     "(10, 1)", "OQL_BAD_BINS"),
    ("get works where year > (2020); then frobnicate", "OQL_UNKNOWN_STEP"),
])
def test_more_loud_errors(q, code):
    assert _err(q).code == code


def test_a_groups_own_field_in_calculate():
    # the same reading a group filter gives a non-calculation field: the group's own value
    q = ("get works where source is (S137773608); then group those works by author; then "
         "summarize using count, h-index, works count")
    oqo = _canon(q)
    assert oqo.calculate[1] == Measure("value", "summary_stats.h_index")
    assert oqo.calculate[1].key == "summary_stats_h_index"
    assert _flat(render(oqo)) == modern(q)
    from query_translation.validator import validate_oqo
    assert validate_oqo(oqo).valid


def oqo_thing(oqo):
    from query_translation.oql_lang import THING_BY_COLUMN
    from query_translation.walks import singular
    return singular(THING_BY_COLUMN[oqo.group_by[0].column_id])


@pytest.mark.parametrize("q,column,word", [
    # a name, code or text of the groups' own (the map's cow path, oxjob #1555): never
    # calculated, so only the group's own value fits
    ("get works where year > (2020); then group those works by author; then summarize "
     "using count and last known institution", "last_known_institutions.lineage", "last known institution"),
    ("get works where year > (2020); then group those works by author; then summarize "
     "using count and institution country", "last_known_institutions.country_code",
     "last known institution country"),  # the old word reads, the new one is echoed (oxjob #2726)
    ("get works where year > (2020); then group those works by institution; then summarize "
     "using count and country", "country_code", "country"),
    ("get works where year > (2020); then group those works by source; then summarize "
     "using count and ISSN", "issn", "ISSN"),
])
def test_a_groups_own_name_or_code_in_summarize(q, column, word):
    from query_translation.oql_pipeline import render_pipeline_line
    from query_translation.validator import validate_oqo
    oqo = _canon(q)
    assert oqo.calculate[1] == Measure("value", column)
    assert validate_oqo(oqo).valid
    echo = render_pipeline_line(oqo)
    assert echo.endswith(f"summarize each {oqo_thing(oqo)} using count and {word}")
    assert _canon(echo) == oqo


@pytest.mark.parametrize("q,fix", [
    # yes/no fields the works have too: the works' share, as before
    ("get works where year > (2020); then group those works by source; then summarize "
     "using count and DOAJ", "percent DOAJ"),
    # no split by the things that have it: say which split shows it
    ("get works where year > (2020); then summarize using count and country",
     "group those works by institution; finally, summarize using count and country"),
])
def test_a_groups_own_field_refusals_say_the_fix(q, fix):
    e = _err(q)
    assert e.code == "OQL_BAD_MEASURE" and fix in e.fixit


def test_own_value_cells():
    """A group's own field is one readable cell: numbers and yes/no as stored, an ID as
    its name, a code as its name, several joined with "; "."""
    from query_translation.analytics import own_value
    lki = {"last_known_institutions": [
        {"id": "https://openalex.org/I201448701", "display_name": "University of Washington",
         "country_code": "US"},
        {"id": "https://openalex.org/I1", "display_name": "Fred Hutch", "country_code": "US"}]}
    assert own_value({"summary_stats": {"h_index": 41}}, "summary_stats.h_index", "authors") == 41
    assert own_value(lki, "last_known_institutions.id", "authors") ==\
        "University of Washington; Fred Hutch"
    assert own_value(lki, "last_known_institutions.country_code", "authors") == "United States"
    assert own_value({"country_code": "GB"}, "country_code", "institutions") == "United Kingdom"
    assert own_value({"issn": ["0028-0836", "1476-4687"]}, "issn", "sources") ==\
        "0028-0836; 1476-4687"
    assert own_value({"is_oa": False}, "is_oa", "sources") is False
    assert own_value(None, "issn", "sources") is None
    assert own_value({"last_known_institutions": []}, "last_known_institutions.id", "authors") is None


def test_a_field_of_both_needs_a_calculation():
    # works and authors both have a citation count: ambiguous, so it needs mean / sum
    e = _err("get works where year > (2020); then group those works by author; then "
             "summarize using citation count")
    assert e.code == "OQL_BAD_MEASURE" and "mean citation count" in e.fixit


def test_own_field_without_a_split_of_those_things():
    e = _err("get works where year > (2020); then summarize using count, h-index")
    assert e.code == "OQL_BAD_MEASURE" and "group those works by author" in e.fixit


def test_min_max_date():
    q = ("get works where year > (2020); then group those works by publisher; then "
         "summarize using count, max date, min date")
    oqo = _canon(q)
    assert [m.measure for m in oqo.calculate] == ["count", "max", "min"]
    assert _flat(render(oqo)) == modern(q)
    from query_translation.validator import validate_oqo
    assert validate_oqo(oqo).valid


def test_a_field_with_no_split_says_how_to_list_instead():
    # `get sources where ...; then summarize using 2-year mean citedness` usually wants the list
    e = _err("get authors where h-index > (50); then summarize using h-index")
    assert e.code == "OQL_BAD_MEASURE" and "drop the summary step" in e.fixit
    e = _err("get works where year > (2020); then group those works by year; then "
             "summarize using citation count")
    assert "drop the summary step" not in e.fixit


def test_mean_of_a_date_is_an_error():
    assert _err("get works where year > (2020); then summarize using mean date").code == "OQL_BAD_MEASURE"


def test_wrong_type_id_is_a_validation_error():
    from query_translation.validator import validate_oqo
    r = validate_oqo(_canon("get works where year > (2020); then group those works by "
                            "institution in (A5023888391, I63966007)"))
    assert not r.valid
    assert any("institutions ID" in e.message for e in r.errors)


def test_validator_accepts_examples():
    from query_translation.validator import validate_oqo
    for q in EXAMPLES:
        r = validate_oqo(_canon(q))
        assert r.valid, (q, [e.message for e in r.errors])
