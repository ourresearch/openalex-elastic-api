import re

from elasticsearch_dsl import Q

from core import merged_ids
from core.exceptions import APIQueryParamsError
from core.fields import (CollectionField, OpenAlexIDField, OpenAlexURLTermField, TermField, any_of_terms,
                         collection_ids_query)
from core.collection_resolver import (
    MAX_RESOLVED_IDS_PER_REQUEST,
    check_collection_reference_count,
    resolve_collection,
)
from core.country_values import check_country_filter
from core.default_view import HIDDEN_PIECES_KEY, HIDDEN_PULLED_KEY, not_pulled_query, visible_works_query
from core.quoted_values import unquote_filter_value
from core.same_entry import entry_key, same_entry
from core.utils import get_field, is_field_class
from core.validate import xpac_flag_value
from core.work_type_values import SOURCE_TYPES, check_work_type_filter
from settings import MAX_IDS_IN_FILTER


def filter_records(fields_dict, filter_params, s, sample=None):
    if filter_params:
        # one merge-index lookup for every author / source / funder ID in the request (oxjob #1124)
        merged_ids.prefetch([v for f in filter_params for k, v in f.items()
                             if type(fields_dict.get(k)) in (OpenAlexIDField, OpenAlexURLTermField)])
        s, filter_params = _apply_collection_filters(fields_dict, filter_params, s)
        s, filter_params = _apply_cross_type_collection_filters(fields_dict, filter_params, s)
    on_lists = []   # (nested list, entry_key, query) of filters on a nested list's fields (core.same_entry)
    for filter in filter_params:
        for key, value in filter.items():
            if key == HIDDEN_PIECES_KEY:
                # The works default view: pieces of other works are left out (oxjob #2065). Set by
                # the server only (works/views.py); a request can't name it (map_filter_params).
                s = s.filter(visible_works_query())
                continue
            if key == HIDDEN_PULLED_KEY:
                # The works default view: pulled works are left out (oxjob #2264), set by the server only.
                s = s.filter(not_pulled_query())
                continue
            if key == 'include_xpac' or key == 'include-xpac':
                # The corpus choice, not a filter: works/views.py reads it (oxjob #2140).
                xpac_flag_value(value, key)
                continue
            field = get_field(fields_dict, key)
            if field.filter_refusal:  # before any value check, so it says why the filter can't run (oxjob #3042)
                field._refuse_filter()

            if field.nested_path:
                on_lists += [(field.nested_path, entry_key(field), q)
                             for q in _apply_value(field, fields_dict, _Queries(), value, sample)]
            else:
                s = _apply_value(field, fields_dict, s, value, sample)
    for q in same_entry(on_lists):
        s = s.filter(q)
    return s


def list_filters(fields_dict, filter_params, path):
    """(entry_key, query) of each of the request's filters on a field of nested list `path` (core.same_entry): what a
    group on that list counts within (core.group_by.buckets.entry_filter)."""
    found = []
    for f in filter_params or ():
        for key, value in f.items():
            if key in (HIDDEN_PIECES_KEY, HIDDEN_PULLED_KEY, "include_xpac", "include-xpac") \
                    or _value_has_collection_ref(value):
                continue
            field = get_field(fields_dict, key)
            if field.nested_path == path:
                found += [(entry_key(field), q) for q in _apply_value(field, fields_dict, _Queries(), value, None)]
    return found


class _Queries(list):
    """Stands in for the Search while one list filter's queries are built (a list filter never scores)."""

    def filter(self, q):
        self.append(q)
        return self


def _apply_value(field, fields_dict, s, value, sample):
    """One filter's queries, added to `s` (a Search, or _Queries) and returned."""
    # Quoted non-search values are single exact values (spaces are literal, not AND
    # operators), and an OR list may quote each operand (`"New York"|California`,
    # oxjob #2140). Search values keep their quotes: there they mean a phrase.
    is_quoted = False
    if "search" not in field.param:
        # before the quotes are read, so ` "a b"` and `"a"| "b"` are quoted values (oxjob #3042)
        value = strip_stray_spaces(field, value)
        value, is_quoted = unquote_filter_value(value)
        if not is_quoted and _is_multiword_source_type(field, value):
            is_quoted = True
    if not is_quoted and is_field_class(field, "RangeField"):
        value = join_spaced_range(value)

    # A `type` value that isn't a work type answers a 400, not a silent 0 (oxjob #1836).
    check_work_type_filter(field, value, is_quoted)
    # So does a country filter value that isn't a country code (oxjob #2140).
    check_country_filter(field, value, is_quoted)

    # multiple OR queries have | in the param values.
    # A leading `!` on a SEARCH value also routes here even with no `|`:
    # handle_or_query is where negation lives, and its `value.split("|")` yields a
    # single operand for a pipeless value. Before oxjob #633 a bare `!dog` fell
    # through to the plain branch below and 400'd in SearchField.validate, so
    # search negation was only ever reachable on a value that ALSO had a pipe.
    # Scoped to search params on purpose: non-search fields (RangeField, DateField,
    # TermField, …) already handle a leading `!` inside their own build_query, and
    # routing them here instead would swap that for a generic NOT wrapper.
    if "|" in value or (value.startswith("!") and "search" in field.param):
        s = handle_or_query(field, fields_dict, s, value, sample)

    # multiple AND queries have + in the param values which is converted to a space.
    # Number filters take it too (oxjob #1032, ZD 2601): `publication_year:>2021+!2023`
    # is `publication_year:>2021,publication_year:!2023`, as the docs define `+`; it
    # used to answer "must be a number". A stray leading or trailing space on one
    # number stays the one number.
    elif (
        " " in value
        and not is_quoted
        and "search" not in field.param
        and type(field).__name__ != "BooleanField"
        and (not is_field_class(field, "RangeField") or len(value.split()) > 1)
    ):
        if is_field_class(field, "RangeField"):
            value = " ".join(value.split())
        check_single_valued_and(field, value, fields_dict)
        s = handle_and_query(field, s, value)

    # everything else is a normal and query
    else:
        field.value = value
        q = field.build_query()
        if sample and "search" in field.param:
            s = s.filter(q)
        elif "search" in field.param:
            s = s.query(q)
        else:
            s = s.filter(q)
    return s

# One number range written with spaces around its hyphen: `2015 - 2025`, `2015 -`, `- 2025`,
# `!2015 - 2020`, `1.5 - 2`.
_SPACED_RANGE_RE = re.compile(r"!?\s*(?:\d+(?:\.\d+)?\s*-\s*(?:\d+(?:\.\d+)?)?|-\s*\d+(?:\.\d+)?)")


def join_spaced_range(value):
    """`2015 - 2025` -> `2015-2025`: a number filter's range with spaces around its hyphen is the
    one range. A space is the `+` AND on number filters since 16 Nov 2026 (oxjob #1032), which
    split such a value into `2015`, `-` and `2025` and answered 400 "must be a number" for a
    value that had always run: 236 saved searches carry one (21 with a daily alert, which then
    failed every day; oxjob #1091). Values with a space that aren't one range are unchanged."""
    if " " in value and _SPACED_RANGE_RE.fullmatch(value.strip()):
        return "".join(value.split())
    return value


def strip_stray_spaces(field, value):
    """`doi:A| B` = `doi:A|B`, `doi: A` = `doi:A`: a space beside a non-search value or an OR operand is not part of
    it. It was read as an AND with an empty value, which matched nothing, so that operand silently dropped out of
    an OR list and a lone value answered 0 (oxjob #3042). Spaces inside an operand still mean AND."""
    operands = [operand.strip() for operand in value.split("|")]
    if not any(operands):  # `doi: `, `doi: | `
        raise APIQueryParamsError(
            f"Invalid filter value for '{field.param}': value cannot be empty. "
            f"Use a valid value like filter={field.param}:your_value"
        )
    return "|".join(operands)


def and_operands(value):
    """The values of an unquoted AND list: split on spaces, a doubled space being one separator, not an AND with an
    empty value (which matched nothing; oxjob #3042). Only the ASCII space: a no-break space stays inside its value."""
    return [v for v in value.split(" ") if v]


# Filters on a value each record holds once (an entity has one display_name). An AND of two different values can
# match no record, so it answers a 400 that shows the quoted form instead of a silent 0 (oxjob #3042).
_SINGLE_VALUED_PARAMS = frozenset({"display_name"})


def check_single_valued_and(field, value, fields_dict):
    """`display_name:Albert Einstein` is Albert AND Einstein (a space means AND unless quoted, oxjob #1032), which
    no record's one display_name can be: 31% of display_name filter requests sent it and got 0 (oxjob #3042).
    Negated operands can match (`Albert !Einstein`), so only two or more different positive values refuse. An OR
    list never gets here: `|` routes to handle_or_query, where an operand's spaces are literal."""
    if field.param not in _SINGLE_VALUED_PARAMS or type(field) is not TermField:
        return
    operands = and_operands(value)
    if len({v.casefold() for v in operands if not v.startswith("!")}) > 1:
        words = " ".join(operands)
        search = f"{field.param}.search"
        hint = f"; to find names containing these words, use {search}:{words}" if search in fields_dict else ""
        raise APIQueryParamsError(
            f"A space in a filter value means AND, and each record has one {field.param}, so "
            f"{field.param}:{words} matches nothing. To match the whole name, put it in double quotes: "
            f'{field.param}:"{words}"{hint}.'
        )


# Source types whose name has a space (config/source-types.yaml): `ebook platform`, `book series`.
_MULTIWORD_SOURCE_TYPES = frozenset(t for t in SOURCE_TYPES if " " in t)
# The filters whose value is a source type. `type` is one on /sources; on /works its check
# (core/work_type_values.py) then names the right filter instead of complaining about 'ebook'.
_SOURCE_TYPE_PARAMS = frozenset({
    "primary_location.source.type", "locations.source.type", "best_oa_location.source.type", "type",
})


def _is_multiword_source_type(field, value):
    """True when an unquoted, pipeless value is a source type whose name has a space.

    A space in a filter value means AND (`a b` = a AND b), so
    `primary_location.source.type:ebook platform` asked for works whose source type is both
    `ebook` and `platform` and answered 0, while group_by listed 808,814 ebook-platform works for
    2024 and the API's own 400 told users to type exactly that (ZD 5246, oxjob #1035, 15 Nov 2026).
    No source type is one word of another, so such a value is the one type, read as if quoted.
    """
    return is_multiword_source_type_value(field.param, value)


def is_multiword_source_type_value(param, value):
    """`_is_multiword_source_type` by the filter's name, for the URL parser's echo of the same
    reading (query_translation/url_parser.py, oxjob #1032)."""
    if param not in _SOURCE_TYPE_PARAMS or "|" in value:
        return False
    v = value[1:] if value.startswith("!") else value
    v = TermField._strip_openalex_prefix(v.strip(), "source-types/").replace("%20", " ")
    return v.lower() in _MULTIWORD_SOURCE_TYPES


BLOCKED_AUTHOR_IDS = {"A9999999999", "a9999999999"}


# OpenAlexIDField params whose single-value query isn't one term on es_field() (special cases in
# OpenAlexIDField.build_query), so an OR of them can't become one `terms` clause.
_ID_PARAMS_WITHOUT_TERMS_OR = {"repository", "journal", "cited_by", "related_to"}


def _openalex_ids_as_terms(field, values):
    """oxjob #1682: an OR of plain OpenAlex IDs as one `terms` clause instead of a bool.should of
    `term` clauses. Same matches; on real 100-ID lists ES took fell from 41 to 17 ms (Lucene walks the
    sorted list once per segment instead of building 100 scorers). None = use the bool.should path."""
    if type(field) is not OpenAlexIDField or field.param in _ID_PARAMS_WITHOUT_TERMS_OR:
        return None
    if any(v in ("null", "!null") or v.startswith("!") for v in values):
        return None
    for v in values:
        field.value = v
        field.validate(v)  # same errors as the bool.should path (incl. lineage prefix checks)
    return field.build_terms_query(values)


def handle_or_query(field, fields_dict, s, value, sample):
    or_queries = []

    # Silently filter out blocked author IDs (e.g., null author placeholder)
    if field.param in ("authorships.author.id", "author.id"):
        values = value.split("|")
        values = [v for v in values if v.upper().replace("HTTPS://OPENALEX.ORG/", "") not in BLOCKED_AUTHOR_IDS]
        if not values:
            # All values were filtered out, return unchanged search
            return s
        value = "|".join(values)

    if len(value.split("|")) > MAX_IDS_IN_FILTER:
        raise APIQueryParamsError(
            f"Maximum number of values exceeded for {field.param}. Decrease values to {MAX_IDS_IN_FILTER} or "
            f"below, or consider downloading the full dataset at "
            f"https://developers.openalex.org/download/snapshot-format"
        )

    # An EMPTY OR-operand in a SEARCH value would match the whole index: the
    # operand builds SearchOpenAlex(search_terms="") → match_all(), so a stray
    # trailing/leading/doubled `|` silently turned `display_name.search:nature`
    # (222 sources) into all 255K sources (oxjob #633 item 1). Fail loudly
    # instead, mirroring the whole-value empty check in
    # core/utils.py:map_filter_params. Scoped to search params on purpose: on
    # term/range fields an empty operand matches nothing (a harmless no-op since
    # forever), and 400ing it would break silently-working queries for no
    # safety win.
    if "search" in field.param:
        for or_value in value.split("|"):
            if or_value.startswith("!"):
                or_value = or_value[1:]
            if not or_value.strip():
                raise APIQueryParamsError(
                    f"Invalid filter value for '{field.param}': the value contains "
                    f"an empty OR operand ('{value}'). Remove the stray | (or "
                    f"supply a value on each side of it)."
                )

    # raise error if trying to use | between filters like filter=institutions.country_code:fr|host_venue.issn:0957-1558
    fields = fields_dict.keys()
    for filter_field in fields:
        if filter_field in value:
            if filter_field and re.search(rf"{filter_field}:", value):
                raise APIQueryParamsError(
                    f"It looks like you're trying to do an OR query between filters and it's not supported. \n"
                    f"You can do this: institutions.country_code:fr|en, but not this: institutions.country_code:gb|host_venue.issn:0957-1558. \n"
                    f"Problem value: {value}"
                )

    if value.startswith("!"):
        # negate everything in values after !, like: NOT (42 or 43)
        for or_value in value.split("|"):
            # Strip only a LEADING `!` per operand. This used to be `.replace("!", "")`,
            # which also ate mid-value bangs; on a search value those are now literal text
            # (oxjob #633 — `escape_undocumented_lucene`), so `!dog !cat` must negate
            # `dog !cat`, not `dog cat`. Non-search values never contain a mid-value `!`.
            if or_value.startswith("!"):
                or_value = or_value[1:]
            field.value = or_value
            q = field.build_query()
            not_query = ~Q("bool", must=q)
            if sample and "search" in field.param:
                s = s.filter(not_query)
            elif "search" in field.param:
                s = s.query(not_query)
            else:
                s = s.filter(not_query)
    else:
        # standard OR query, like: 42 or 43
        # Check if this is a TermField and use the more efficient terms query
        if isinstance(field, TermField):
            # Use the optimized terms query for TermField
            values = value.split("|")
            for or_value in values:
                if or_value.startswith("!"):
                    raise APIQueryParamsError(
                        f"The ! operator can only be used at the beginning of an OR query, "
                        f"like /works?filter=concepts.id:!C144133560|C15744967, meaning NOT (C144133560 or C15744967). Problem "
                        f"value: {or_value}"
                    )
            # Build a single terms query instead of multiple term queries
            combined_or_query = field.build_terms_query(values)
            if sample and "search" in field.param:
                s = s.filter(combined_or_query)
            elif "search" in field.param:
                s = s.query(combined_or_query)
            else:
                s = s.filter(combined_or_query)
        elif (ids_terms := _openalex_ids_as_terms(field, value.split("|"))) is not None:
            s = s.filter(ids_terms)
        else:
            # Fall back to the original bool/should approach for other field types
            for or_value in value.split("|"):
                if or_value.startswith("!"):
                    raise APIQueryParamsError(
                        f"The ! operator can only be used at the beginning of an OR query, "
                        f"like /works?filter=concepts.id:!C144133560|C15744967, meaning NOT (C144133560 or C15744967). Problem "
                        f"value: {or_value}"
                    )
                field.value = or_value
                q = field.build_query()
                or_queries.append(q)
            combined_or_query = Q("bool", should=or_queries, minimum_should_match=1)
            if sample and "search" in field.param:
                s = s.filter(combined_or_query)
            elif "search" in field.param:
                s = s.query(combined_or_query)
            else:
                s = s.filter(combined_or_query)
    return s


def handle_and_query(field, s, value):
    and_queries = []
    and_values = and_operands(value)

    if len(and_values) > MAX_IDS_IN_FILTER:
        raise APIQueryParamsError(
            f"Maximum number of values exceeded for {field.param}. Decrease values to {MAX_IDS_IN_FILTER} or "
            f"below, or consider downloading the full dataset at "
            f"https://developers.openalex.org/download/snapshot-format"
        )

    for and_value in and_values:
        field.value = and_value
        q = field.build_query()
        and_queries.append(q)
    combined_and_query = Q("bool", must=and_queries)
    s = s.filter(combined_and_query)
    return s


# Per-request hard caps for the `collection:` filter. Only one `collection:` filter is
# allowed per request (UI restriction, oxjob #228). Defenses against
# DoS-via-request-amplification: each collection triggers an outbound HTTP resolve to
# users-api, and each resolved ID list becomes `terms` clauses (the live limits and the
# request-wide budget are in core/collection_resolver.py, oxjob #1527).
MAX_COLLECTIONS_PER_REQUEST = 1


def _apply_collection_filters(fields_dict, filter_params, s):
    """Pre-pass: resolve a single positive or negated `collection:` filter into an ES
    `terms` clause on entity id.

    Only one `collection:` filter is allowed per request (oxjob #228, multi-collection
    intersection removed); >1 and `|`-OR within a value both 400 fail-fast.

    Returns (search, remaining filter_params) with the `collection:` entry
    consumed.
    """
    positives = []
    negatives = []
    other = []
    for f in filter_params:
        if "collection" in f and len(f) == 1:
            value = f["collection"] or ""
            # OR within one collection: filter (e.g. `collection:L1|L2`) is rejected —
            # would union the ID lists and could blow past MAX_RESOLVED_IDS.
            if "|" in value:
                raise APIQueryParamsError(
                    "OR (pipe) between collection values is not supported. "
                    "Only one collection: filter is allowed per request."
                )
            if not CollectionField.COLLECTION_ID_RE.match(value):
                raise APIQueryParamsError(
                    f"'{value}' is not a valid collection id (expected 'col_...')."
                )
            if value.startswith("!"):
                negatives.append(value[1:])
            else:
                positives.append(value)
        else:
            other.append(f)

    # Dedupe (preserves first-seen order) so a repeated `collection:L1` is one call,
    # not N. Done before the count cap so the cap reflects distinct collections.
    positives = list(dict.fromkeys(positives))
    negatives = list(dict.fromkeys(negatives))

    if len(positives) + len(negatives) > MAX_COLLECTIONS_PER_REQUEST:
        raise APIQueryParamsError(
            "Only one collection: filter is allowed per request."
        )

    collection_field = fields_dict.get("collection")
    if not isinstance(collection_field, CollectionField) and (positives or negatives):
        # Endpoint doesn't expose the `collection:` filter. Return the original
        # filter_params so the normal loop produces the standard "not a valid
        # field" error for the collection entries.
        return s, filter_params

    endpoint_entity_type = collection_field.entity_type if collection_field else None

    def _check_type(collection_id, collection_entity_type):
        if collection_entity_type and collection_entity_type != endpoint_entity_type:
            raise APIQueryParamsError(
                f"collection {collection_id} is type '{collection_entity_type}', "
                f"not valid for /{endpoint_entity_type}"
            )

    total_ids = 0

    def _budget(count):
        nonlocal total_ids
        total_ids += count
        if total_ids > MAX_RESOLVED_IDS_PER_REQUEST:
            raise APIQueryParamsError(
                f"collection: filter resolved to too many entities "
                f"(max {MAX_RESOLVED_IDS_PER_REQUEST})"
            )

    # Positive collection (at most one — enforced above).
    if positives:
        lid = positives[0]
        # An unreadable collection raises "not found" (oxjob #646).
        etype, ids = resolve_collection(lid)
        _budget(len(ids))
        _check_type(lid, etype)
        s = s.filter(collection_ids_query(ids, endpoint_entity_type))

    # Negated collection (at most one — enforced above, and only when positives is empty).
    if negatives:
        lid = negatives[0]
        etype, ids = resolve_collection(lid)
        _check_type(lid, etype)
        _budget(len(ids))
        if ids:
            s = s.filter(
                ~Q("bool", must=collection_ids_query(ids, endpoint_entity_type))
            )

    return s, other


def _value_has_collection_ref(value):
    """True if `value` contains a `col_xxx` segment anywhere."""
    parts = re.split(r"[ |]", value or "")
    return any(CollectionField.COLLECTION_ID_RE.match(p) for p in parts)


def _value_is_pure_collection_ref(value):
    """True iff value is exactly a single `col_xxx` or `!col_xxx`."""
    return bool(CollectionField.COLLECTION_ID_RE.match(value or ""))


def resolve_collection_for_field(field, collection_id):
    """Resolve a cross-type `col_…` reference against an entity-id `field`,
    enforcing that the collection's entity_type matches the field's.

    Shared by the URL pre-pass (`_apply_cross_type_collection_filters`) and the
    OQO execution path (`query_translation/oqo_to_es`) so both run the *same*
    resolver call + type check and can't silently diverge (oxjob #363). Before
    this, the OQO path read a bare `col_…` as a literal OpenAlex ID and matched
    ~zero — see `query_translation/oqo_to_es._cross_type_collection_query`.

    Returns `(entity_type, entity_ids)`. Raises `CollectionNotFoundError`
    (via the resolver) if the caller can't read the collection, and
    `APIQueryParamsError` if its entity_type doesn't match `field.entity_type`.

    `collection_id` must be the bare id (no leading `!`); negation, the match-zero
    empty clause, and the per-request ID budget are the caller's concern.
    """
    etype, ids = resolve_collection(collection_id)
    expected = collection_type_for(field)
    if etype != expected:
        raise APIQueryParamsError(
            f"collection {collection_id} is type '{etype}', not valid for "
            f"the `{field.param}` filter (expects '{expected}')."
        )
    return etype, ids


# Citation filters hold work IDs but carry no entity_type in the public registry, so OQL's
# `citing works in the collection [X]` checked valid and then 400ed (#1589's recheck,
# 2026-10-23). shortcut: named here, not in ENTITY_ID_PARAM_TYPES, because that changes the
# properties contract (snapshot + a human-approved PROPERTIES_VERSION bump); move it there then.
_WORK_ID_PARAMS = {"referenced_works", "cites", "cited_by"}


def collection_type_for(field):
    """The entity type a `col_...` on this filter must hold, or None when it takes none."""
    return field.entity_type or ("works" if field.param in _WORK_ID_PARAMS else None)


def _apply_cross_type_collection_filters(fields_dict, filter_params, s):
    """Pre-pass: resolve `<entity-id-field>:col_xxx` filters into terms clauses on
    the target field. Runs after `_apply_collection_filters`.

    Detection: any filter clause whose value is exactly `col_xxx` or `!col_xxx`,
    against a Field instance with a non-None `entity_type`.

    Rejects (Phase 0 decisions, oxjob #266):
    - `col_xxx` mixed with literal IDs or other refs via `|` / ` ` in one value
    - Multiple `col_xxx` entries on the same field across filter clauses (v1)
    - `col_xxx` on a field with no `entity_type` (defense)
    - `col_xxx` whose resolved entity_type doesn't match the field's

    Behavior:
    - Unreadable collection (missing, deleted, private) → 404 "not found or not
      shared", positive or negated (oxjob #646; it used to match zero silently)
    - Empty collection → positive: match zero; negation: no-op
    - Negation `!col_xxx` → wrap the resolved terms clause in `bool.must_not`
    - Type check happens before the budget consumes IDs

    Returns (search, remaining filter_params).
    """
    cross = []         # (field, raw_value)
    remaining = []

    for f in filter_params:
        if len(f) != 1:
            remaining.append(f)
            continue
        key, value = next(iter(f.items()))
        if key in ("include_xpac", "include-xpac", HIDDEN_PIECES_KEY, HIDDEN_PULLED_KEY):
            remaining.append(f)
            continue
        if not _value_has_collection_ref(value):
            remaining.append(f)
            continue
        if not _value_is_pure_collection_ref(value):
            raise APIQueryParamsError(
                f"'{value}' mixes a collection reference (col_...) with literal "
                f"values or another reference. v1 supports only a single "
                f"col_... per filter clause (no `|` / space mixing)."
            )
        field = fields_dict.get(key) or fields_dict.get(key.replace("-", "_"))
        if field is None:
            # Unknown field — let the main loop produce the standard
            # "not a valid filter field" error.
            remaining.append(f)
            continue
        if collection_type_for(field) is None:
            raise APIQueryParamsError(
                f"The `{key}` filter does not support cross-type collection "
                f"references (col_...). Use a same-type `collection:` filter "
                f"or a literal value list."
            )
        cross.append((field, value))

    if not cross:
        return s, remaining

    # Request-wide cap on collection references, before any is resolved (#646 H1).
    check_collection_reference_count(len(cross))

    # Phase 0 decision: one col_... per (field, request) in v1.
    seen = {}
    for field, value in cross:
        if field.param in seen:
            raise APIQueryParamsError(
                f"Multiple collection references for the `{field.param}` filter "
                f"are not supported in v1."
            )
        seen[field.param] = value

    total_ids = 0

    def _budget(count):
        nonlocal total_ids
        total_ids += count
        if total_ids > MAX_RESOLVED_IDS_PER_REQUEST:
            raise APIQueryParamsError(
                f"cross-type collection filters resolved to too many entities "
                f"(max {MAX_RESOLVED_IDS_PER_REQUEST})"
            )

    for field, value in cross:
        negate = value.startswith("!")
        collection_id = value[1:] if negate else value

        etype, ids = resolve_collection_for_field(field, collection_id)

        _budget(len(ids))

        if not ids:
            if negate:
                continue
            s = s.filter(Q("terms", **{field.es_field(): []}))
            continue

        clause = any_of_terms(field.build_terms_query, ids)
        if negate:
            s = s.filter(~Q("bool", must=clause))
        else:
            s = s.filter(clause)

    return s, remaining
