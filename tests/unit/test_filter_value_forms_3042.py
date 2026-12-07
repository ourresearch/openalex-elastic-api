"""Filter value forms that answered 0 with no error (oxjob #3042).

1. An ISSN without its hyphen (01406736, what link resolvers and OpenURL send) or with an en dash matched nothing on
   every ISSN filter, and /sources/issn:01406736 answered 404; 0140-6736 finds the Lancet.
2. A space means AND unless quoted (#1032), so display_name:Albert Einstein asked for a record whose one display_name
   is both words: always 0 (31% of display_name filter requests). It now answers a 400 that shows the quoted form.
3. A space beside a value or an OR operand (doi:A| B, doi: A) was an AND with an empty value, which dropped the
   operand from an OR list and zeroed a lone value.
Riders: tests/unit/test_filter_refusals_3042.py, tests/unit/test_zero_when_missing_counts_3042.py.

No ES, no app:
    PYTHONPATH=. venv/bin/python -m pytest tests/unit/test_filter_value_forms_3042.py --noconftest -q
"""
import pytest
from elasticsearch_dsl import Search

from authors.fields import fields_dict as authors_fields
from core.exceptions import APIQueryParamsError
from core.filter import filter_records
from ids.utils import canonical_issn, normalize_issn
from institutions.fields import fields_dict as institutions_fields
from sources.fields import fields_dict as sources_fields
from works.fields import fields_dict as works_fields


def _query(fields, params):
    return filter_records(fields, params, Search()).to_dict()["query"]


def _same(fields, key, a, b):
    assert _query(fields, [{key: a}]) == _query(fields, [{key: b}])


# ---------- 1. ISSN forms ----------

@pytest.mark.parametrize("value, canonical", [
    ("0140-6736", "0140-6736"),
    ("01406736", "0140-6736"),
    (" 01406736 ", "0140-6736"),
    ("0140–6736", "0140-6736"),  # en dash
    ("0140‑6736", "0140-6736"),  # non-breaking hyphen
    ("1474-547x", "1474-547X"),
    ("1474547x", "1474-547X"),
    ("1474547X", "1474-547X"),
])
def test_canonical_issn(value, canonical):
    assert canonical_issn(value) == canonical


@pytest.mark.parametrize("value", ["null", "0140-673", "014067361", "0140-67X6", "abcd-efgh", "", "S49861241"])
def test_not_an_issn_is_left_alone(value):
    assert canonical_issn(value) is None


WORK_ISSN_FILTERS = ["primary_location.source.issn", "locations.source.issn", "best_oa_location.source.issn"]


@pytest.mark.parametrize("key", WORK_ISSN_FILTERS)
@pytest.mark.parametrize("form, canonical", [
    ("01406736", "0140-6736"),
    ("0140–6736", "0140-6736"),
    ("!01406736", "!0140-6736"),
    ("01406736|00238309", "0140-6736|0023-8309"),
    ("!01406736|00238309", "!0140-6736|0023-8309"),
    ("1474547x", "1474-547X"),
])
def test_work_issn_filters_read_every_form(key, form, canonical):
    _same(works_fields, key, form, canonical)


@pytest.mark.parametrize("key", ["issn", "issn_l"])
@pytest.mark.parametrize("form, canonical", [
    ("01406736", "0140-6736"),
    ("1474-547x", "1474-547X"),  # issn_l is a case-sensitive keyword holding the upper-case X
    ("01406736|1474547x", "0140-6736|1474-547X"),
])
def test_source_issn_filters_read_every_form(key, form, canonical):
    _same(sources_fields, key, form, canonical)


def test_issn_null_is_still_null():
    assert _query(works_fields, [{"primary_location.source.issn": "null"}]) == {
        "bool": {"filter": [{"bool": {"must_not": [{"exists": {"field": "primary_location.source.issn.lower"}}]}}]}}


@pytest.mark.parametrize("value, normalized", [
    ("issn:0140-6736", "0140-6736"),
    ("issn:01406736", "0140-6736"),
    ("ISSN:1474547X", "1474-547x"),
    ("issn_l:00995355", "0099-5355"),
    ("issn:0140–6736", "0140-6736"),
])
def test_sources_issn_lookup_reads_every_form(value, normalized):
    assert normalize_issn(value) == normalized


def test_sources_issn_lookup_still_refuses_junk():
    assert normalize_issn("issn:nonsense") is None


# ---------- 2. an unquoted multi-word display_name ----------

@pytest.mark.parametrize("fields", [authors_fields, institutions_fields, works_fields, sources_fields])
@pytest.mark.parametrize("value", ["Albert Einstein", "Harvard  University", "Albert Einstein !Curie"])
def test_unquoted_multiword_display_name_answers_400_with_the_quoted_form(fields, value):
    with pytest.raises(APIQueryParamsError) as e:
        _query(fields, [{"display_name": value}])
    words = " ".join(value.split())  # the message joins the values with one space
    assert f'display_name:"{words}"' in str(e.value.message if hasattr(e.value, "message") else e.value)


@pytest.mark.parametrize("value", [
    '"Albert Einstein"',             # quoted: one value
    '!"Albert Einstein"',
    "Einstein",
    "Albert !Einstein",              # can match: named Albert, not Einstein
    "!Albert Einstein",
    "einstein Einstein",             # the same word twice (works' display_name.lower matches both)
    '"Albert Einstein"|"Marie Curie"',
    "Albert Einstein|Marie Curie",   # OR operands keep their spaces
])
def test_forms_that_can_match_still_run(value):
    _query(authors_fields, [{"display_name": value}])


def test_the_400_offers_the_search_filter_where_there_is_one():
    with pytest.raises(APIQueryParamsError) as e:
        _query(authors_fields, [{"display_name": "Albert  Einstein"}])
    msg = str(e.value.message if hasattr(e.value, "message") else e.value)
    assert 'display_name:"Albert Einstein"' in msg and "display_name.search:Albert Einstein" in msg


def test_a_space_before_the_quotes_keeps_the_quoted_value():
    _same(authors_fields, "display_name", ' "Albert Einstein"', '"Albert Einstein"')
    _same(works_fields, "doi", f'"{A}"| "{B}"', f"{A}|{B}")


def test_a_no_break_space_stays_inside_its_value():
    """Only the ASCII space separates AND values: `Alpha<NBSP>Beta !Gamma` is two values, not three."""
    q = _query(works_fields, [{"raw_affiliation_strings": "Alpha Beta !Gamma"}])
    assert len(q["bool"]["filter"][0]["bool"]["must"]) == 2
    _query(authors_fields, [{"display_name": "Alpha Beta !Gamma"}])  # one positive value: runs


@pytest.mark.parametrize("value", ["Nature|Albert Einstein", "!Albert Einstein|Nature"])
def test_an_or_list_with_a_spaced_operand_runs(value):
    _query(sources_fields, [{"display_name": value}])


def test_other_and_lists_unchanged():
    """Only display_name is single-valued for sure; an AND list elsewhere is still the AND (#1032)."""
    q = _query(works_fields, [{"raw_affiliation_strings": "Harvard University"}])
    assert len(q["bool"]["filter"][0]["bool"]["must"]) == 2


# ---------- 3. a stray space beside a value or an OR operand ----------

A, B = "10.1371/journal.pone.0266781", "10.1371/journal.pone.0267149"


@pytest.mark.parametrize("key, spaced, clean", [
    ("doi", f"{A}| {B}", f"{A}|{B}"),
    ("doi", f"{A} |{B}", f"{A}|{B}"),
    ("doi", f" {A}", A),
    ("doi", f"{A} ", A),
    ("doi", f"!{A}| {B}", f"!{A}|{B}"),
    ("authorships.institutions.country_code", "US| GB", "US|GB"),
    ("authorships.institutions.ror", "03vek6s52| 042nb2s44", "03vek6s52|042nb2s44"),
    ("type", "article| book", "article|book"),
    ("publication_year", " 2020", "2020"),
    ("is_oa", " true", "true"),
])
def test_a_stray_space_is_not_part_of_the_value(key, spaced, clean):
    _same(works_fields, key, spaced, clean)


def test_a_doubled_space_is_one_and_separator():
    _same(works_fields, "authorships.institutions.country_code", "US  GB", "US GB")


def test_institutions_country_code_or_with_a_space():
    _same(institutions_fields, "country_code", "US| GB", "US|GB")


def test_a_quoted_value_keeps_its_spaces():
    q = _query(works_fields, [{"raw_affiliation_strings": '" Harvard University"'}])
    assert " Harvard University" in str(q)


@pytest.mark.parametrize("value", ["   ", " | ", "|"])
def test_a_blank_value_is_a_400(value):
    with pytest.raises(APIQueryParamsError):
        _query(works_fields, [{"doi": value}])
