"""
OQO → Elasticsearch translator.

Walks an OQO tree and emits a single `elasticsearch_dsl.Q` object that can be
applied to a `Search` via `s.filter(q)`.

The leaf-level translation reuses each entity's existing field registry
(`core/fields.py` `Field` subclasses) by re-encoding the OQO operator + value
into the URL value-string shape that `field.build_query()` already understands.
Boolean joins (AND/OR) and the `is_negated` polarity bit are wrapped at the
translator level via `Q("bool", ...)` / `~Q(...)`.

The job this serves is #306 — accepting OQO directly at `/query` without the
lossy round-trip through the OXURL surface (#303, #305).
"""

from typing import Optional

from elasticsearch_dsl import Q

from core import merged_ids, open_fixes
from core.elided_articles import built_within, row_languages
from core.exceptions import APIError, APIQueryParamsError
from core.fields import CollectionField, OpenAlexIDField, OpenAlexURLTermField
from core.collection_resolver import check_collection_reference_count
from core.filter import MAX_RESOLVED_IDS_PER_REQUEST, collection_members_query, resolve_collection_for_field
from core.same_entry import entry_key, same_entry
from core.utils import get_field
from query_translation.oqo import OQO, LeafFilter, BranchFilter, FilterType, is_collection_id


class OQOTranslationError(APIQueryParamsError):
    """Raised when an OQO can't be translated to an ES query."""

    pass


@built_within(lambda oqo, *_, **__: row_languages(oqo.filter_rows))
def oqo_to_q(oqo: OQO, fields_dict) -> Optional[Q]:
    """Translate the filter portion of an OQO into a single ES `Q` object.

    Returns None if the OQO has no filters (caller should still execute the
    Search without a filter — pagination/sort/group_by still apply).

    Multiple top-level entries in `oqo.filter_rows` are AND-combined, mirroring
    the URL surface where each `filter=` clause is applied via `s.filter(q)`.
    """
    if not oqo.filter_rows:
        return None
    _check_collection_leaves(oqo.filter_rows)
    _prefetch_merged_ids(oqo.filter_rows, fields_dict)

    return _and_query(oqo.filter_rows, fields_dict)


def _and_query(nodes, fields_dict) -> Optional[Q]:
    """The nodes ANDed, as one query (None for none). Nodes on two or more fields of one nested list match within one
    entry (core.same_entry), as a URL's filter= does."""
    pieces = []
    for node in nodes:
        q = _translate(node, fields_dict)
        if q is not None:
            pieces.append((*_on_list(node, fields_dict), q))
    qs = same_entry(pieces)
    if not qs:
        return None
    return qs[0] if len(qs) == 1 else Q("bool", must=qs)


def filters_on_lists(oqo: OQO, fields_dict):
    """(nested list, entry_key, query) of each ANDed filter that reads one nested list: what a group on that list counts
    within, as core.filter.list_filters says for a URL's filter= (core.group_by.buckets.entry_filter)."""
    rows = list(oqo.filter_rows or ())
    while any(_is_plain_and(n) for n in rows):   # "a and b" may arrive as one branch
        rows = [m for n in rows for m in (n.filters if _is_plain_and(n) else [n])]
    found = [(*_on_list(node, fields_dict), node) for node in rows]
    return [(path, key, _translate(node, fields_dict)) for path, key, node in found if path]


def _is_plain_and(node):
    return isinstance(node, BranchFilter) and node.join == "and" and not node.is_negated


def _on_list(node, fields_dict):
    """(nested list, entry_key) of a node every leaf of which reads one nested list (an OQL "I1 or I2" is a branch, as
    a URL's I1|I2 is one filter), else (None, None). "not (a and b)" over two fields describes entries on its own: no
    entry of the record is both. Beside another filter it must stay that, or adding the filter would let in records the
    "not" leaves out."""
    if isinstance(node, LeafFilter):
        try:
            field = get_field(fields_dict, node.column_id)
        except APIQueryParamsError:   # ids.openalex as an id set, on entities without that field: never a list
            return None, None
        return (field.nested_path, entry_key(field)) if field.nested_path else (None, None)
    if isinstance(node, BranchFilter):
        found = {_on_list(child, fields_dict) for child in node.filters}
        paths = {path for path, _ in found}
        if len(paths) == 1 and None not in paths:
            keys = frozenset(key for _, key in found)
            if node.is_negated and (len(keys) > 1 or any(isinstance(k, frozenset) for k in keys)):
                return None, None
            return paths.pop(), next(iter(keys)) if len(keys) == 1 else keys
    return None, None


def _is_scoring_search_leaf(f: FilterType) -> bool:
    """A top-level `.search` leaf that should be applied in *query* (scoring)
    context, mirroring legacy. Negated search leaves and search leaves nested in
    branches are NOT lifted — they stay in filter context (correct recall,
    no scoring contribution), which is rare in the real corpus.
    """
    if isinstance(f, BranchFilter):
        # a group made only of searches (`("a" OR "b") AND c`) scores as a whole; its
        # negated members are must_not either way (oxjob #1555: #1494 found relevance
        # sort refused on phrase searches, and their scores were all tied)
        return not f.is_negated and _all_search_leaves(f)
    return (
        isinstance(f, LeafFilter)
        and not f.is_negated
        and _is_search_column(f.column_id)
    )


def _is_search_column(column_id) -> bool:
    """A free-text search column, stemmed (`.search`) or exact (`.search.exact`)."""
    return isinstance(column_id, str) and column_id.endswith((".search", ".search.exact"))


def _all_search_leaves(node) -> bool:
    if isinstance(node, BranchFilter):
        return bool(node.filters) and all(_all_search_leaves(c) for c in node.filters)
    return isinstance(node, LeafFilter) and _is_search_column(node.column_id)


@built_within(lambda oqo, *_, **__: row_languages(oqo.filter_rows))
def oqo_to_search_and_filter_q(oqo: OQO, fields_dict, scoring: bool = True):
    """Split an OQO into `(search_q, filter_q)` so the executor can apply search
    in *query* (scoring) context and exact filters in *filter* context — exactly
    what legacy `construct_query` does (`s.query(search)` + `s.filter(filters)`).

    Why this exists: applying a `.search` clause via `s.filter()` runs it in
    filter context, where `_score` is uniform — so sorting by `_score`
    (relevance) is a no-op and search results come back in the secondary-sort
    order (e.g. publication_date) instead of by relevance. Legacy avoids this by
    scoring the search query. (#323: caught by prod differential check.)

    Only TOP-LEVEL, non-negated `.search` leaves are lifted to scoring; anything
    else (exact filters, branches, negated/ nested search) goes to `filter_q`.
    When `scoring=False` (sampling — legacy applies search via `s.filter` when a
    `sample` is set), every row goes to `filter_q`, reproducing legacy exactly.
    """
    _check_collection_leaves(oqo.filter_rows)
    _prefetch_merged_ids(oqo.filter_rows, fields_dict)
    if scoring:
        search_rows = [f for f in oqo.filter_rows if _is_scoring_search_leaf(f)]
        filter_rows = [f for f in oqo.filter_rows if not _is_scoring_search_leaf(f)]
    else:
        search_rows, filter_rows = [], list(oqo.filter_rows)

    return _and_query(search_rows, fields_dict), _and_query(filter_rows, fields_dict)


def _prefetch_merged_ids(rows, fields_dict):
    """Look up every ID the leaves name in the merge indexes at once, as core.filter.filter_records does for a URL.
    Each ID is a leaf of its own here, so without this a list of 400 cited works made 400 lookups one after another:
    6 of the 7 to 12 seconds a page took, and the exports of such lists died on the proxy's 12 s limit (oxjob #3966)."""
    values, todo = [], list(rows or ())
    while todo:
        node = todo.pop()
        if isinstance(node, BranchFilter):
            todo.extend(node.filters)
        elif isinstance(node, LeafFilter) and isinstance(node.value, str) \
                and type(fields_dict.get(node.column_id)) in (OpenAlexIDField, OpenAlexURLTermField):
            values.append(node.value)
    merged_ids.prefetch(values, limit=None)


def _count_collection_leaves(nodes) -> int:
    n = 0
    for node in nodes or []:
        if isinstance(node, BranchFilter):
            n += _count_collection_leaves(node.filters)
        elif isinstance(node, LeafFilter) and "col_" in str(node.value):
            n += 1
    return n


def _check_collection_leaves(rows):
    """Cap collection leaves before any is resolved (oxjob #646 security review H1)."""
    try:
        check_collection_reference_count(_count_collection_leaves(rows))
    except APIQueryParamsError as e:
        raise OQOTranslationError(str(e))


# An author's record by place and year (oxjob #1617): the authors index holds a key
# for each institution-year ("I141945490:2022", every institution in the lineage, so
# sub-units count) and each country-year ("BR:2022"), built in walden's
# notebooks/elastic/sync_authors.py. Years are listed out (never a keyword range:
# "10000", a placeholder year in some records, sorts before "2022").
AFFILIATION_FIRST_YEAR = 1800


def affiliation_query(node) -> dict:
    """`at [UBC](I141945490) since 2022` (or `in [Brazil](BR) ...`, `in 2+ years`) as one
    ES query on the authors index, ignoring the node's polarity."""
    import datetime
    country = node.column_id.endswith("country_code")
    field = "country_years" if country else "institution_years"
    place = str(node.value).rsplit("/", 1)[-1].upper()
    first = node.since if node.since is not None else AFFILIATION_FIRST_YEAR
    last = node.through if node.through is not None else datetime.date.today().year + 1
    keys = [f"{place}:{y}" for y in range(first, last + 1)]
    n = node.min_years or 1
    if n <= 1:
        return {"terms": {field: keys}}
    # distinct years: each key is one year, so n matching keys = n years
    return {"terms_set": {field: {"terms": keys, "minimum_should_match_script": {
        "source": "params.n", "params": {"n": n}}}}}


def _translate(node: FilterType, fields_dict) -> Optional[Q]:
    if isinstance(node, LeafFilter):
        return _translate_leaf(node, fields_dict)
    if isinstance(node, BranchFilter):
        return _translate_branch(node, fields_dict)
    from query_translation.oqo import AffiliationFilter, AuthorshipFilter
    if isinstance(node, AuthorshipFilter):
        # one authorship's conditions (oxjob #2537): a single fact is exact as a flat
        # term (`with an author in the role [Software](software)`); two or more pair
        # facts on one authorship and are resolved to work ids first (walk_exec)
        from query_translation.same_authorship import superset_query
        if node.pairs:
            raise OQOTranslationError(
                "conditions on one author's place on a work must be resolved before they're translated")
        q = Q(superset_query(node))
        return ~q if node.is_negated else q
    if isinstance(node, AffiliationFilter):
        q = Q(affiliation_query(node))
        return ~q if node.is_negated else q
    raise OQOTranslationError(
        f"Unknown filter node type: {type(node).__name__}"
    )


def _translate_branch(branch: BranchFilter, fields_dict) -> Optional[Q]:
    if branch.join not in ("and", "or"):
        raise OQOTranslationError(
            f"Invalid branch join '{branch.join}' — must be 'and' or 'or'."
        )
    if not branch.filters:
        raise OQOTranslationError("Branch filter has no children.")

    if branch.join == "and":
        q = _and_query(branch.filters, fields_dict)
    else:
        child_queries = [q for q in (_translate(f, fields_dict) for f in branch.filters) if q is not None]
        q = Q("bool", should=child_queries, minimum_should_match=1) if child_queries else None
    if q is None:
        return None

    if branch.is_negated:
        q = ~q
    return q


def _cross_type_collection_query(field, collection_id: str) -> Q:
    """Resolve a cross-type `col_…` reference on an entity-id field into a
    positive membership `terms` clause for the OQO execution path (oxjob #363).

    The same-type `collection` column resolves natively via
    `CollectionField.build_query`; a *cross-type* entity field (e.g.
    `authorships.author.id`, `authorships.countries`) would otherwise treat the
    bare `col_…` as a literal OpenAlex ID and match ~zero. This runs the same
    resolver + type check the URL pre-pass uses
    (`core.filter.resolve_collection_for_field`) and builds the clause via the
    field's `build_terms_query` (`core.filter.collection_members_query`) — so OQO-native execution and the rendered-URL
    pre-pass can't diverge.

    An unreadable collection (missing, deleted, private) raises "not found or not
    shared" from the resolver (oxjob #646). An empty one gives a match-zero clause
    (`terms []`); the caller's negation (`~q`) turns that into match-all.
    Negation itself is the caller's concern.
    """
    etype, ids = resolve_collection_for_field(field, collection_id)
    if len(ids) > MAX_RESOLVED_IDS_PER_REQUEST:
        raise OQOTranslationError(
            f"cross-type collection filter resolved to too many entities "
            f"(max {MAX_RESOLVED_IDS_PER_REQUEST})"
        )
    return collection_members_query(field, ids)


def _translate_leaf(leaf: LeafFilter, fields_dict) -> Q:
    value_type = type(leaf.value).__name__
    if value_type == "IdSet":
        # a set resolved to its ids (walk_exec, oxjob #1535): exact-match terms on
        # the column's raw field, chunked under the per-clause cap
        from core.join_resolver import terms_query
        if leaf.column_id == "ids.openalex":
            es_field = "id"
        else:
            fld = get_field(fields_dict, leaf.column_id)
            es_field = fld.alias if getattr(fld, "alias", None) else fld.es_sort_field()
        q = open_fixes.corrected(terms_query(es_field, leaf.value.ids), es_field, leaf.value.ids)
        return ~q if leaf.is_negated else q
    if value_type == "OQO":
        raise OQOTranslationError(
            "a query in parentheses must be resolved before it's translated")
    try:
        field = get_field(fields_dict, leaf.column_id)
    except APIQueryParamsError as e:
        # Re-raise with the same shape so the route returns 400, not 500.
        raise OQOTranslationError(str(e))

    # Cross-type collection membership (`<entity-field> is in collection col_…`):
    # the bare col_ must be resolved to its member IDs, exactly as the URL
    # pre-pass does — the entity field's own build_query would read it as a
    # literal ID and match ~zero. The same-type `collection` column is a
    # CollectionField whose build_query resolves natively, so it stays on the
    # default path below. (oxjob #363)
    # `is (col_x)` is membership too (the canonicalizer folds it; an uncanonical OQO
    # still runs right, never a silent zero, oxjob #1555)
    if (leaf.operator == "in collection" or (leaf.operator in (None, "is")
                                             and is_collection_id(leaf.value))) \
            and not isinstance(field, CollectionField):
        q = _cross_type_collection_query(field, str(leaf.value))
        if leaf.is_negated:
            q = ~q
        return q

    url_value = _encode_leaf_value(leaf)
    # Field instances are stateful; build_query() reads self.value. This matches
    # the existing core/filter.py:filter_records pattern.
    field.value = url_value
    try:
        q = field.build_query()
    except APIError:
        # Our own errors keep their status: 400 bad params, 404 collection not
        # found or not shared (#646), 503 resolver unavailable.
        raise
    except Exception as e:
        # Unexpected build_query failure — surface as 400, not 500.
        raise OQOTranslationError(
            f"Could not build query for column_id '{leaf.column_id}' "
            f"with value {leaf.value!r}: {e}"
        )

    if leaf.is_negated:
        q = ~q
    return q


def _encode_leaf_value(leaf: LeafFilter) -> str:
    """Re-encode an OQO leaf into the URL value-string shape `build_query()` consumes.

    OQO carries the operator on the leaf; the URL surface carries it inline in
    the value string (e.g. `">2020"`, `"2020-"`, `"-2024"`, `"null"`). We translate
    the operator + bare value into the URL form so the field's `build_query()`
    can dispatch as it already does on the URL path.

    Special-case `None` (`null`) and booleans (`true`/`false`) since the URL
    value strings carry those as literal text.
    """
    op = leaf.operator
    v = leaf.value

    # None / null → URL form is the literal "null".
    if v is None:
        if op != "is":
            raise OQOTranslationError(
                f"Operator '{op}' is not valid with a null value "
                f"on column_id '{leaf.column_id}'."
            )
        return "null"

    # Booleans → literal "true"/"false". OQO emits these as native bools; URL
    # surface uses lowercase strings.
    if isinstance(v, bool):
        if op != "is":
            raise OQOTranslationError(
                f"Operator '{op}' is not valid with a boolean value "
                f"on column_id '{leaf.column_id}'."
            )
        return "true" if v else "false"

    # Everything else: stringify the bare value, then add the operator prefix.
    s = str(v)

    if op == "is" or op == "has":
        return s
    # Collection membership: the URL surface carries the bare col_… value (the
    # field's build_query handles resolution — same-type via CollectionField, which
    # resolves through core/collection_resolver). (oxjob #363)
    if op == "in collection":
        return s
    if op == ">":
        return f">{s}"
    if op == "<":
        return f"<{s}"
    if op == ">=":
        # RangeField gte form is "N-"  (trailing dash). Note `>=N` is the canonical
        # OQO operator but the URL surface uses the range form.
        return f"{s}-"
    if op == "<=":
        # RangeField lte form is "-N" (leading dash).
        return f"-{s}"

    raise OQOTranslationError(
        f"Unknown operator '{op}' on column_id '{leaf.column_id}'. "
        f"Valid operators: is, >, >=, <, <=, has, in collection."
    )
