"""Filters on two fields of one list entry match only when ONE entry has both (clinical trials SCHEMA § 10, oxjob
#3262): `clinical_trials.id:R1,clinical_trials.reports_results:true` is "the results papers of trial R1", never a work
that cites R1 and reports some other trial's results.

The index maps such a list as nested with include_in_root, so a filter alone reads the root copies, as before. When
the filters ANDed in one request (a URL's filter=, core.filter; an OQL "and", query_translation.oqo_to_es) read two or
more different fields of the same list, they become one nested query on that list. An entry's own sub-lists (an
investigator's institutions) are not nested again, so a pair of their fields matches within one investigator.
Works' authorships are not nested: their "one authorship" OQL is query_translation.same_authorship.
"""
from collections import defaultdict

from elasticsearch_dsl import Q

from core.fields import BooleanField


def mark_nested_lists(fields, lists):
    """Set `nested_path` on each filter that reads a field of one of `lists` (the index's nested lists): not a search
    (it scores) and not a yes/no about the list as a whole (has_clinical_trials); an entry's own yes/no
    (sponsors.is_lead) is one of its fields."""
    for f in fields:
        if "search" in f.param or (isinstance(f, BooleanField) and (f.exists or f.true_when_in)):
            continue
        top = entry_key(f).split(".")[0]
        if top in lists:
            f.nested_path = top


def entry_key(field):
    """The index field a filter reads, whatever its name: author.id and investigators.author.id are one field."""
    return field.es_field().replace("__", ".")


def same_entry(pieces):
    """[(nested list or None, entry_key, query)], ANDed, -> the queries to AND: a list whose pieces read two or more
    different fields gives one nested query; a list one field reads keeps its queries on the root copies."""
    out, lists = [], defaultdict(list)
    for path, key, q in pieces:
        if path:
            lists[path].append((key, q))
        else:
            out.append(q)
    for path, on_list in lists.items():
        qs = [q for _, q in on_list]
        if len({key for key, _ in on_list}) > 1:
            out.append(Q("nested", path=path, query=within_entry(path, qs)))
        else:
            out.extend(qs)
    return out


def within_entry(path, queries):
    """The queries ANDed, to run on one entry of the list. A piece may hold a nested query on the list itself ("(a and
    b) or (c and d)"); inside an entry its conditions are already on that entry, so it drops the wrapper: Elasticsearch
    doesn't match a nested query inside one on the same path."""
    return Q("bool", filter=[_unwrapped(q, path) for q in queries])


def _unwrapped(q, path):
    before = q.to_dict()
    after = _drop_nested(before, path)
    return q if after == before else Q(after)


def _drop_nested(node, path):
    if isinstance(node, list):
        return [_drop_nested(v, path) for v in node]
    if not isinstance(node, dict):
        return node
    if list(node) == ["nested"] and node["nested"]["path"] == path:
        return _drop_nested(node["nested"]["query"], path)
    return {k: _drop_nested(v, path) for k, v in node.items()}
