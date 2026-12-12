import re

from elasticsearch_dsl import Q

from core import merged_ids
from core.exceptions import APIQueryParamsError, CollectionTooBigToFilterError
from core.fields import (CollectionField, OpenAlexIDField, OpenAlexURLTermField, TermField, any_of_terms,
                         collection_ids_query)
from core.collection_resolver import (
    MAX_RESOLVED_IDS_PER_REQUEST,
    check_collection_reference_count,
    look_up_together,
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
    on_lists = []   # (nested list, entry_key, query) of filters on a nested list's fields (core.same_entry)
    if filter_params:
        # one merge-index lookup for every author / source / funder ID in the request (oxjob #1124)
        merged_ids.prefetch([v for f in filter_params for k, v in f.items()
                             if type(fields_dict.get(k)) in (OpenAlexIDField, OpenAlexURLTermField)])
        used = {"references": 0, "members": 0}   # what `collection:` took of the request's limits
        s, filter_params = _apply_collection_filters(fields_dict, filter_params, s, used)
        s, filter_params = _apply_cross_type_collection_filters(fields_dict, filter_params, s, on_lists, used)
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
            if key in (HIDDEN_PIECES_KEY, HIDDEN_PULLED_KEY, "include_xpac", "include-xpac"):
                continue
            if _value_has_collection_ref(value):
                field = fields_dict.get(key) or fields_dict.get(key.replace("-", "_"))
                if field is not None and field.nested_path == path:
                    # filter_records has checked the clause and resolved its collections (kept for the request)
                    q, _ = _collection_clause(field, fields_dict, *_read_collection_list(key, value))
                    found += [(entry_key(field), q)] if q is not None else []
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


def _apply_collection_filters(fields_dict, filter_params, s, used=None):
    """Pre-pass: resolve a single positive or negated `collection:` filter into an ES
    `terms` clause on entity id.

    Only one `collection:` filter is allowed per request (oxjob #228, multi-collection
    intersection removed); >1 and `|`-OR within a value both 400 fail-fast.

    Returns (search, remaining filter_params) with the `collection:` entry
    consumed, and adds the collections and members it took to `used`.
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
        if used is not None:
            used["references"] += 1
            used["members"] += count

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
    return any(CollectionField.COLLECTION_ID_RE.match(p.lstrip("!")) for p in parts)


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
    if not hasattr(field, "build_terms_query"):  # /keywords `id`: it answered a 500 (oxjob #3331)
        return None
    return field.entity_type or ("works" if field.param in _WORK_ID_PARAMS else None)


# A filter that ORs a collection with anything else (`authorships.countries:col_x|US`, oxjob #3331) takes
# collections of up to this many members in all. Elasticsearch's time grows with the members, and this is how many
# answer in under 2 s at the 95th percentile (measured 12 Dec 2026: 20,000 in 5 collections, results list and
# group_by). Raising it later breaks nobody; lowering it would. One collection alone keeps its own live limit.
OR_LIST_MEMBER_LIMIT = 20_000

OQL_HELP = "https://help.openalex.org/api/oql/"


def _check_takes_a_list(field, fields_dict):
    """Refuse a list with a collection on an alias OQL runs as a different filter, so no list works in URLs alone:
    `journal` (OQL's source is any source, not only journals), and an alias whose OQL name takes another type of
    collection, or none (`...host_institution_lineage`, authors' `concepts.id`)."""
    oql_name = field.alternate_of or field.param
    same_type = collection_type_for(fields_dict.get(oql_name, field)) == collection_type_for(field)
    if field.param == "journal" or not same_type:
        raise APIQueryParamsError(
            f"The `{field.param}` filter takes one collection (col_...) on its own, not in a list."
            + (f" For a list, use `{oql_name}`." if same_type else "")
        )


def _read_collection_list(param, value):
    """`col_a|col_b|US` -> (negated, ["col_a", "col_b"], ["US"]). A leading `!` negates the whole list, as it does
    for plain values.

    Takes only what OQL runs and its echo reads back: no space beside a value (a space means AND), no empty value,
    no `null`, no quoted collection, and no `!` unless the list starts with one (`!col_a|!US` reads as `!col_a|US`,
    as in a plain list). Each plain value is read without its own quotes first, so they can't hide one of these."""
    negated = value.startswith("!")
    operands = value.split("|")
    if len(operands) > MAX_IDS_IN_FILTER:
        raise APIQueryParamsError(
            f"Maximum number of values exceeded for {param}. Decrease values to {MAX_IDS_IN_FILTER} or below."
        )
    collections, plain = [], []
    for operand in operands:
        operand = operand.removeprefix("!") if negated else operand
        if _is_collection_id(operand):
            collections.append(operand)
            continue
        read = operand[1:-1] if len(operand) > 1 and operand[0] == operand[-1] == '"' else operand
        if read.startswith("!"):
            raise APIQueryParamsError(
                f"The ! operator can only be used once, at the beginning of a list, like {param}:!col_abc123|col_def456, "
                f"meaning in none of them. Problem value: {operand}"
            )
        if read != operand and _is_collection_id(read):  # quoted, it would be a plain value that matches nothing
            raise APIQueryParamsError(f"Write a collection without quotes in the `{param}` filter: {operand}")
        if not read or read != read.strip() or read == "null" or '"' in read or _value_has_collection_ref(read):
            raise APIQueryParamsError(
                f"'{value}' can't be read. A filter value can join collections and plain values with | (OR), with no "
                f"spaces around them and no empty or null value, like {param}:col_abc123|col_def456. For anything else "
                f"use OQL: {OQL_HELP}"
            )
        plain.append(read)
    return negated, collections, plain


def _is_collection_id(value):
    """True iff value is exactly one `col_xxx`, with no `!`."""
    return not value.startswith("!") and bool(CollectionField.COLLECTION_ID_RE.fullmatch(value))


def _names_quoted_collection(value):
    """True iff a list quotes a collection (`"col_a"|US`)."""
    return "|" in value and any(_is_collection_id(o.strip('!"')) for o in value.split("|"))


def _plain_values_queries(field, fields_dict, plain):
    """The plain values ORed beside a collection, with the checks and the clause of a list without one
    (no query at all when every value is the null-author placeholder handle_or_query leaves out)."""
    if not plain:
        return []
    value = "|".join(plain)
    # is_quoted: a space inside one value of an OR list is part of the value
    check_work_type_filter(field, value, is_quoted=True)
    check_country_filter(field, value, is_quoted=True)
    return handle_or_query(field, fields_dict, _Queries(), value, None)


def _collection_clause(field, fields_dict, negated, collections, plain, count_members=None):
    """(the clause of one filter that names collections, how many members they hold). The clause is None when it
    leaves nothing out: `!` before collections that are all empty. `count_members(n)` is told of each collection."""
    queries, members = _plain_values_queries(field, fields_dict, plain), 0
    for collection_id in dict.fromkeys(collections):
        _etype, ids = resolve_collection_for_field(field, collection_id)
        members += len(ids)
        if count_members:
            count_members(len(ids))
        queries.append(collection_members_query(field, ids))
    if negated and not members and not plain:
        return None, members
    q = _any_of(queries)
    return (~Q("bool", must=q) if negated else q), members


def _apply_cross_type_collection_filters(fields_dict, filter_params, s, on_lists=None, used=None):
    """Pre-pass: resolve `<entity-id-field>:col_xxx` filters into terms clauses on
    the target field. Runs after `_apply_collection_filters`.

    Detection: any filter clause whose value names a collection, against a Field instance with a non-None
    `entity_type`. One value may OR collections and plain values (`col_a|col_b|US`, oxjob #3331): filter URLs take
    a part of what OQL runs, never more, and answer the same count (query_translation/oqo_to_es resolves each
    collection with the same `resolve_collection_for_field`).

    Rejects:
    - Two clauses with a collection on the same field (an AND, which OQL runs; oxjob #266)
    - `col_xxx` on a field with no `entity_type` (defense)
    - `col_xxx` whose resolved entity_type doesn't match the field's
    - more collections or members than a request takes

    Behavior:
    - Unreadable collection (missing, deleted, private) → 404 "not found or not
      shared", positive or negated (oxjob #646; it used to match zero silently)
    - Empty collection → adds nothing to its list; alone, it matches zero, and negated alone it's a no-op
    - Negation `!col_xxx` → wrap the resolved terms clause in `bool.must_not`
    - A clause on a nested list's field goes to `on_lists`, so it and the request's other filters on that list
      match within one entry (core.same_entry), as in OQL
    - Type check happens before the budget consumes IDs

    `used`: how many references and members the request's `collection:` filter took, which count too.
    Returns (search, remaining filter_params).
    """
    cross = []         # (field, negated, collection ids, plain values)
    remaining = []

    for f in filter_params:
        if len(f) != 1:
            remaining.append(f)
            continue
        key, value = next(iter(f.items()))
        if key in ("include_xpac", "include-xpac", HIDDEN_PIECES_KEY, HIDDEN_PULLED_KEY):
            remaining.append(f)
            continue
        field = fields_dict.get(key) or fields_dict.get(key.replace("-", "_"))
        quoted = field is not None and _names_quoted_collection(value) and collection_type_for(field) is not None
        if not _value_has_collection_ref(value) and not quoted:
            remaining.append(f)
            continue
        if field is None or field.filter_refusal:
            # Unknown or refused field — let the main loop produce the standard error.
            remaining.append(f)
            continue
        if collection_type_for(field) is None:
            raise APIQueryParamsError(
                f"The `{key}` filter does not support cross-type collection "
                f"references (col_...). Use a same-type `collection:` filter "
                f"or a literal value list."
            )
        if "|" in value:
            _check_takes_a_list(field, fields_dict)
        cross.append((field, *_read_collection_list(key, value)))

    if not cross:
        return s, remaining

    # Request-wide cap on collection references, before any of these is resolved (#646 H1).
    used = used or {"references": 0, "members": 0}
    check_collection_reference_count(used["references"] + sum(len(collections) for _, _, collections, _ in cross))

    # One clause with a collection per (field, request): the URL form of an AND is OQL's alone. OQL reads two names
    # of one filter as that filter, so a list can't stand beside a collection under the other name either.
    ors = any(len(collections) + len(plain) > 1 for _, _, collections, plain in cross)
    seen = set()
    for field, _, _, _ in cross:
        name = (field.alternate_of or field.param) if ors else field.param
        if name in seen:
            raise APIQueryParamsError(
                f"Only one `{name}` filter per request can name collections. To match any of them, join them "
                f"with |, like {name}:col_abc123|col_def456. To match all of them, use OQL: {OQL_HELP}"
            )
        seen.add(name)

    total_ids = used["members"]

    def count_members(n):
        nonlocal total_ids
        total_ids += n
        if ors and total_ids > OR_LIST_MEMBER_LIMIT:
            raise CollectionTooBigToFilterError(
                f"Too big to filter live: a request that joins a collection to other values with | takes collections "
                f"of up to {OR_LIST_MEMBER_LIMIT:,} members in all. Filter by one collection that holds them all, or "
                f"use OQL, which is slow for big ones: {OQL_HELP}"
            )
        if total_ids > MAX_RESOLVED_IDS_PER_REQUEST:
            raise APIQueryParamsError(
                f"cross-type collection filters resolved to too many entities "
                f"(max {MAX_RESOLVED_IDS_PER_REQUEST})"
            )

    # before any collection is resolved, so a bad plain value costs no call
    for field, _, _, plain in cross:
        _plain_values_queries(field, fields_dict, plain)
    look_up_together(c for _, _, collections, _ in cross for c in collections)

    for field, negated, collections, plain in cross:
        q, _ = _collection_clause(field, fields_dict, negated, collections, plain, count_members)
        if q is None:
            continue
        if on_lists is not None and field.nested_path:
            on_lists.append((field.nested_path, entry_key(field), q))
        else:
            s = s.filter(q)

    return s, remaining


def collection_members_query(field, ids):
    """Records whose `field` holds one of a collection's member IDs; an empty collection matches none. Shared with
    OQL (query_translation/oqo_to_es), so both build the same clause."""
    if not ids:
        return Q("terms", **{field.es_field(): []})
    return any_of_terms(field.build_terms_query, ids)


def _any_of(queries):
    """The queries ORed. `terms` clauses on one index field become one sorted clause: the same matches, and about 25%
    less Elasticsearch time than five (oxjob #3331: 20,000 IDs, 683 ms instead of 937)."""
    if len(queries) == 1:
        return queries[0]
    values, others = {}, []
    for q in queries:
        body = q.to_dict()
        if list(body) == ["terms"] and len(body["terms"]) == 1:
            (es_field, ids), = body["terms"].items()
            values.setdefault(es_field, set()).update(ids)
        else:
            others.append(q)
    ored = others + [any_of_terms(lambda chunk, f=f: Q("terms", **{f: chunk}), sorted(ids)) for f, ids in values.items()]
    return ored[0] if len(ored) == 1 else Q("bool", should=ored, minimum_should_match=1)
