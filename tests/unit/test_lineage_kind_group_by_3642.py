"""oxjob #3642: `group_by=...publisher_lineage` (and `...host_institution_lineage`) served
fewer groups than asked, sometimes none.

host_organization_lineage holds publishers (P ids) and the institutions that run repositories
(I ids). The API asked ES for the top per_page keys of both kinds, then dropped the other kind:
9 of 10 groups on the whole corpus, 2 on preprints, 0 on datasets, while meta.groups_count said
10; a cursor walk read the keys in id order, every I id first, so a publisher walk began with 41
empty pages. Now ES ranks the one kind alone (a terms `include`), a publisher walk starts after
the last institution id and an institution walk ends at the first publisher id. ES-free.
"""
import pytest
from elasticsearch_dsl import AttrDict, Search

from core.cursor import get_group_by_after_key
from core.group_by.buckets import buckets_to_keep, create_group_by_buckets
from core.group_by.results import outer_group_drops_buckets
from core.group_by.utils import lineage_kind_include, lineage_kind_prefix
from query_translation.oqo import OQO
from works.fields import fields_dict

P = "https://openalex.org/P4310320990"
I = "https://openalex.org/I1299303238"
PUBLISHERS = "primary_location.source.publisher_lineage"
INSTITUTIONS = "primary_location.source.host_institution_lineage"
CANONICAL = "primary_location.source.host_organization_lineage"


def _params(**kw):
    return {"per_page": 10, "cursor": None, "q": None, "sort": None, "group_by": None, **kw}


def _agg(group_by, include_unknown=False, **params):
    s = create_group_by_buckets(fields_dict, group_by, include_unknown, Search(index="works"),
                                _params(**params))
    (agg,) = s.to_dict()["aggs"].values()
    return agg


@pytest.mark.parametrize("group_by,prefix", [
    (PUBLISHERS, "https://openalex.org/P"),
    ("locations.source.publisher_lineage", "https://openalex.org/P"),
    (INSTITUTIONS, "https://openalex.org/I"),
    ("locations.source.host_institution_lineage", "https://openalex.org/I"),
    (CANONICAL, None),
    ("primary_location.source.id", None),
])
def test_lineage_kind_prefix(group_by, prefix):
    assert lineage_kind_prefix(group_by) == prefix


@pytest.mark.parametrize("group_by,kind", [(PUBLISHERS, "P"), (INSTITUTIONS, "I")])
def test_es_ranks_only_the_groups_kind(group_by, kind):
    terms = _agg(group_by)["terms"]
    assert terms["field"] == CANONICAL
    assert terms["include"] == f"https://openalex\\.org/{kind}.*|unknown"
    assert terms["size"] == 10


def test_the_include_keeps_the_unknown_group():
    terms = _agg(PUBLISHERS, include_unknown=True)["terms"]
    assert terms["missing"] == "unknown" and terms["include"].endswith("|unknown")


def test_a_sorted_group_ranks_only_its_kind_too():
    assert _agg(PUBLISHERS, sort={"count": "asc"})["terms"]["include"] == lineage_kind_include(
        "https://openalex.org/P")


def test_the_canonical_lineage_keeps_both_kinds():
    assert "include" not in _agg(CANONICAL)["terms"]


def test_a_publisher_walk_starts_after_the_institution_ids():
    from flask import Flask
    with Flask(__name__).app_context():   # the walk's exists-filter step logs through the app
        composite = _agg(PUBLISHERS, cursor="*")["composite"]
    assert composite["after"] == {"sub_key": "https://openalex.org/P"}
    assert "missing_order" not in composite["sources"][0]["sub_key"]["terms"]


def test_a_publisher_walks_unknown_group_comes_last():
    terms = _agg(PUBLISHERS, include_unknown=True, cursor="*")["composite"]["sources"][0]["sub_key"]["terms"]
    assert terms["missing_bucket"] is True and terms["missing_order"] == "last"


def test_an_institution_walk_starts_at_the_first_key():
    # every I id sorts before every P id, and the unknown group (asked for) comes first
    composite = _agg(INSTITUTIONS, include_unknown=True, cursor="*")["composite"]
    assert "after" not in composite
    assert "missing_order" not in composite["sources"][0]["sub_key"]["terms"]


def _response(group_by, keys, per_page):
    from core.group_by.utils import get_bucket_keys
    agg = {"buckets": [{"key": {"sub_key": k}, "doc_count": 1} for k in keys],
           "after_key": {"sub_key": keys[-1]}}
    return AttrDict({"aggregations": {get_bucket_keys(group_by)["default"]: agg}, "timed_out": False})


def test_an_institution_walk_ends_at_the_first_publisher_id():
    full_page = [f"https://openalex.org/I{n}" for n in range(9)] + [P]
    assert get_group_by_after_key(INSTITUTIONS, _response(INSTITUTIONS, full_page, 10), 10) is None


def test_an_institution_walk_goes_on_while_its_page_holds_institutions():
    full_page = [f"https://openalex.org/I{n}" for n in range(10)]
    assert get_group_by_after_key(INSTITUTIONS, _response(INSTITUTIONS, full_page, 10), 10) == full_page[-1]


def test_a_publisher_walk_goes_on_to_its_end():
    full_page = [f"https://openalex.org/P{n}" for n in range(10)]
    assert get_group_by_after_key(PUBLISHERS, _response(PUBLISHERS, full_page, 10), 10) == full_page[-1]


def test_buckets_keep_their_kind_and_unknown():
    buckets = [{"key": I}, {"key": P}, {"key": "unknown"}]
    assert [b["key"] for b in buckets_to_keep(buckets, PUBLISHERS)] == [P, "unknown"]
    assert [b["key"] for b in buckets_to_keep(buckets, INSTITUTIONS)] == [I, "unknown"]
    assert buckets_to_keep(buckets, CANONICAL) == buckets


@pytest.mark.parametrize("group_by,drops", [
    (PUBLISHERS, True), (f"{INSTITUTIONS}:include_unknown", True), ("repository", True),
    (CANONICAL, False), (f"publication_year,{PUBLISHERS}", False), (None, False)])
def test_groups_count_counts_the_groups_served(group_by, drops):
    assert outer_group_drops_buckets(group_by) is drops


def _oqo(column_id, **extra):
    return OQO.from_dict({"get_rows": "works", "group_by": [{"column_id": column_id}], **extra})


@pytest.mark.parametrize("column_id", [PUBLISHERS, INSTITUTIONS])
def test_a_lists_group_keeps_its_one_kind_spelling(column_id):
    # folding it into host_organization_lineage listed institutions as publishers: the website's
    # Publisher facet asks this way, and the URL echo reran as the other column
    assert _oqo(column_id).group_by[0].column_id == column_id


def test_a_calculations_split_still_folds_to_the_canonical():
    oqo = _oqo(PUBLISHERS, calculate=[{"measure": "count"}])
    assert oqo.group_by[0].column_id == CANONICAL


def test_a_publisher_cursor_issued_among_institution_ids_jumps_to_the_publishers():
    # a cursor handed out before #3642, part-way through the 41 empty pages
    from core.cursor import encode_cursor
    cursor = encode_cursor("https://openalex.org/I100005738")
    composite = _agg(PUBLISHERS, include_unknown=True, cursor=cursor)["composite"]
    assert composite["after"] == {"sub_key": "https://openalex.org/P"}


def test_a_publisher_cursor_among_publishers_is_kept():
    from core.cursor import encode_cursor
    composite = _agg(PUBLISHERS, include_unknown=True, cursor=encode_cursor(P))["composite"]
    assert composite["after"] == {"sub_key": P}


def test_an_institution_id_does_not_end_a_publisher_walk():
    # only a key AFTER the kind's ids ends a walk; one before them is a stale cursor's page
    page = [f"https://openalex.org/I{n}" for n in range(10)]
    assert get_group_by_after_key(PUBLISHERS, _response(PUBLISHERS, page, 10), 10) == page[-1]
