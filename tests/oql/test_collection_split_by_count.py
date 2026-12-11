"""A split by a collection's members shows them biggest first (oxjob #885). The collection hands back its members in
id order, so `by institution in the collection [UC campuses]` listed Riverside, Santa Barbara, Merced, ... under a
"most works" heading. Listed values (`compare X versus Y`) keep the order the query wrote."""
from query_translation import analytics as A
from query_translation.oql_parser import parse_either

COLLECTION = ["https://openalex.org/I103635307", "https://openalex.org/I161318765", "https://openalex.org/I36258959"]


def _level(monkeypatch, oql):
    import core.filter
    from works.fields import fields_dict
    monkeypatch.setattr(core.filter, "resolve_collection_for_field", lambda fld, col: ("institutions", COLLECTION))
    oqo = parse_either(oql)
    return A.build_level(0, oqo.group_by[0], oqo, fields_dict, "works")


def _buckets(lv, counts):
    return {"buckets": {k: {"doc_count": c} for k, c in zip(lv.order_keys, counts)}}


def test_collection_members_come_back_biggest_first_and_empty_ones_drop(monkeypatch):
    lv = _level(monkeypatch, "get the count of works from 2025 in the collection [UC](col_X) "
                             "by institution in the collection [UC](col_X)")
    assert lv.by_count
    rows = A._bucket_rows(lv, _buckets(lv, [4557, 18523, 0]))
    assert [(lv.labels[k][0], b["doc_count"]) for k, b in rows] == [(COLLECTION[1], 18523), (COLLECTION[0], 4557)]


def test_listed_values_keep_the_written_order(monkeypatch):
    lv = _level(monkeypatch, "get works where year is 2025; then, compare institution [Riverside](I103635307) "
                             "versus [UCLA](I161318765) using count")
    assert not lv.by_count
    rows = A._bucket_rows(lv, _buckets(lv, [4557, 18523]))
    assert [b["doc_count"] for _, b in rows] == [4557, 18523]
