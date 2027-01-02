import operator
from collections import OrderedDict
from functools import reduce

from elasticsearch_dsl import Q, Search

from autocomplete.utils import (
    ALTERNATIVE_MATCH,
    AUTOCOMPLETE_SOURCE,
    KEYWORD_AUTOCOMPLETE_SOURCE,
    NAME_MATCH,
    matching_alternative,
)
from autocomplete.validate import validate_entity_autocomplete_params
from core.author_names import author_name_spellings, ends_with_initials
from core.default_corpus import default_corpus
from core.default_view import default_view_query, hides_pulled, include_parts_param, shows_pieces
from core.filter import filter_records
from core.name_search import (
    alternate_name_fields, case_blind_term, full_name_query, is_name_search_index, name_spellings, other_name_query,
)
from core.validate import XPAC_PARAMS, xpac_flag_value
from core.search import full_search_query
from core.utils import map_filter_params
from core.preference import clean_preference
from ids import utils as id_utils

# Keyword autocomplete (oxjob #1464). Scores add log10(1 + works_count), so a bonus of
# 2 on a name match means an alternative-only match needs 100x the works to outrank it.
KEYWORD_NAME_MATCH_BONUS = 2
# Lifts an exact display_name above an exact alternative; above any works_count gap.
KEYWORD_EXACT_NAME_BONUS = 100
# Same log10 scale (oxjob #3430): on "the lan", a name found only without the typed "the"
# (Langmuir) needs 10x the works of one found as typed (The Lancet).
TYPED_SPELLING_BONUS = 1
# Same scale (oxjob #4083): a whole other name ("IEEE") counts as a name match worth 10x its works. A tier of its
# own, like a whole display_name's, would put tiny records whose acronym is UNI or PHYS above what is being typed.
OTHER_NAME_BONUS = 1


def hides_pieces_in_autocomplete(request, filter_params=None):
    """Autocomplete has no corpus default (expansion works are suggested), so only include_parts=true, an explicit
    corpus=all / corpus=expansion, include_xpac=true, a parent-child filter or an identifier lookup lifts the rule
    (core/default_view.py shows_pieces). Once the default corpus is "all" (oxjob #1437), the corpus no longer lifts it."""
    if shows_pieces(include_parts_param(request.args), filter_params):
        return False
    if default_corpus() == "all":
        return True
    corpus = (request.args.get("corpus") or "core").strip().lower()
    include_xpac = any(xpac_flag_value(request.args.get(name), name) for name in XPAC_PARAMS)
    return corpus == "core" and not include_xpac


def single_entity_autocomplete(fields_dict, index_name, request, connection='default'):
    # params
    validate_entity_autocomplete_params(request)
    filter_params = map_filter_params(request.args.get("filter"))
    q = request.args.get("q")
    search = request.args.get("search")

    s = Search(index=index_name, using=connection)
    canonical_id_found = False

    # Exclude deleted author ID for author indexes
    if "author" in index_name:
        s = s.exclude("term", ids__openalex="https://openalex.org/A5317838346")

    if q:
        # canonical id match
        s, canonical_id_found = search_canonical_id_single(index_name, s, q)

    if not canonical_id_found:
        if search and search != '""':
            search_query = full_search_query(index_name, search)
            s = s.query(search_query)

        # filters
        if filter_params:
            s = filter_records(fields_dict, filter_params, s)
        # Works: pieces of other works are left out, as in the default /works view, unless a
        # parent-child filter or the whole corpus is asked for (oxjob #2065). An id typed as `q`
        # (the branch above) still finds any work.
        # And pulled works, unless include_pulled=true or an is_pulled / is_retracted filter (oxjob #2264).
        if index_name.startswith("work"):
            default_view = default_view_query(hides_pieces_in_autocomplete(request, filter_params),
                                              hides_pulled(request.args, filter_params))
            if default_view:
                s = s.filter(default_view)

        # Popularity field used both to rank q-matches and as the sort tiebreaker.
        popularity_field = (
            "cited_by_count" if index_name.startswith("work") else "works_count"
        )

        source_fields = AUTOCOMPLETE_SOURCE
        if q:
            # Build two queries per entity type:
            #   autocomplete_query — the full candidate selector (display_name plus
            #     every alternate field), unchanged from before.
            #   primary_query — the "primary identifier" fields a user recognises the
            #     entity by: its display_name plus identifier-style fields (acronyms,
            #     abbreviated titles). Used to give those matches a higher tier than
            #     name-variant / description matches below.
            # exact_fields — the keyword fields whose case-insensitive exact match
            #     earns the top tier.
            exact_fields = ["display_name.keyword"]
            tier_functions = None  # None: the default primary tier below
            # Institutions, sources, publishers and funders: `The University of Ox` also finds
            # names without the article, and `and` and `&` find each other (oxjob #3430).
            entity_names = is_name_search_index(index_name)
            spellings = name_spellings(q) if entity_names else [q]
            if index_name.startswith("author"):
                # The .folded subfields (lowercase + asciifolding) let a name typed
                # without accents match: "jose garcia" finds José García (oxjob #1882).
                # Author search has used them since 2022; autocomplete never did.
                name, other_initials = author_name_spellings(q)
                names = list(dict.fromkeys([q, name]))  # `Dr. Ingrid V` also as `Ingrid V` (oxjob #4051)
                primary_query = author_prefix_query("display_name", names)
                autocomplete_query = primary_query | author_prefix_query("display_name_alternatives", names)
                if other_initials:
                    # `Mortensen PB` also finds P. B. Mortensen (oxjob #4051). One tier: that a profile's
                    # display_name has its first names as initials doesn't make it the one meant.
                    autocomplete_query = autocomplete_query | author_initials_query(q, other_initials)
                    primary_query = autocomplete_query
            elif index_name.startswith("institution"):
                primary_fields = ["display_name", "display_name_acronyms"]
                primary_query = name_prefix_query(primary_fields, spellings)
                autocomplete_query = primary_query | name_prefix_query(["display_name_alternatives"], spellings)
            elif index_name.startswith("source"):
                # A source's alternate_titles are curated (real journal acronyms
                # like "JACS"), so all of its match fields count as primary.
                primary_fields = ["display_name", "abbreviated_title", "alternate_titles"]
                primary_query = name_prefix_query(primary_fields, spellings)
                autocomplete_query = primary_query
            elif index_name.startswith("topic"):
                primary_query = Q("match_phrase_prefix", display_name__autocomplete=q)
                autocomplete_query = (
                    primary_query
                    | Q("match_phrase_prefix", description__autocomplete=q)
                    | Q("match_phrase_prefix", keywords__display_name__autocomplete=q)
                )
            elif index_name.startswith("keyword"):
                # A keyword's display_name_alternatives are synonyms ("heart attack"
                # for myocardial infarction), so a match on either name or
                # alternative is primary. Within the primary tier a match only
                # through an alternative needs 100x the works of a name match to
                # outrank it (KEYWORD_NAME_MATCH_BONUS): "heart att" still puts
                # myocardial infarction (270K works) above "heart attack prediction"
                # (623), but "social c" keeps social change above social media
                # (alternative "social communication media"). An exact name beats
                # an exact alternative.
                # Measured on 400 real keyword-box queries with a blind Opus judge:
                # top-1 right 23% -> 26%, wanted keyword in top 3 26% -> 30%; ranking
                # name and alternative matches equally gave 23% -> 22%. The query
                # names tell set_matched_alternatives which of the two matched, for
                # the hint (oxjob #1464).
                name_query = Q(
                    "match_phrase_prefix",
                    display_name__autocomplete={"query": q, "_name": NAME_MATCH},
                )
                primary_query = name_query | Q(
                    "match_phrase_prefix",
                    display_name_alternatives__autocomplete={
                        "query": q,
                        "_name": ALTERNATIVE_MATCH,
                    },
                )
                autocomplete_query = primary_query
                exact_fields = [
                    "display_name.keyword",
                    "display_name_alternatives.keyword",
                ]
                tier_functions = [
                    {
                        "filter": exact_match_query(["display_name.keyword"], q),
                        "weight": KEYWORD_EXACT_NAME_BONUS,
                    },
                    {
                        "filter": primary_query,
                        "weight": 1000000 - KEYWORD_NAME_MATCH_BONUS,
                    },
                    {"filter": name_query, "weight": KEYWORD_NAME_MATCH_BONUS},
                ]
                source_fields = KEYWORD_AUTOCOMPLETE_SOURCE
            else:
                primary_fields = ["display_name"]
                primary_query = name_prefix_query(primary_fields, spellings)
                autocomplete_query = primary_query
                if entity_names:
                    # Publishers and funders: `NSF`, `PLOS` (oxjob #4083)
                    autocomplete_query = primary_query | name_prefix_query(["alternate_titles"], spellings)

            if entity_names:
                # The tiers below, as the query's own score: each name lookup runs once (oxjob #4083).
                tiers = [
                    (autocomplete_query, 0),
                    (primary_query, 1000000),
                    (other_name_query(q, alternate_name_fields(index_name)), 1000000 + OTHER_NAME_BONUS),
                ]
                autocomplete_query = Q(
                    "dis_max", queries=[Q("constant_score", filter=names, boost=score) for names, score in tiers]
                )
                tier_functions = []
                if " ".join(q.split()) not in spellings:
                    tier_functions.append(
                        {"filter": name_prefix_query(primary_fields, [q]), "weight": TYPED_SPELLING_BONUS}
                    )

            # Rank the suggestions in three popularity-ordered tiers so the
            # canonical high-works entity floats to the top (e.g. "nature" -> the
            # journal Nature, "florida" -> University of Florida, "mit" -> MIT via
            # its acronym). autocomplete_query only SELECTS candidates;
            # boost_mode="replace" discards its noisy match_phrase_prefix relevance
            # (entity names: constant scores that carry the tier, so "sum"),
            # and we score each doc as tier_weight + log1p(popularity), so the order
            # is:
            #   1. exact display_name match (case-insensitive; for keywords, also an
            #      exact match on one of its display_name_alternatives),
            #   2. match on a primary identifier field (display_name / acronym /
            #      abbreviated title / a keyword's display_name_alternatives), or a whole
            #      other name of an institution, source, publisher or funder,
            #   3. match only on another alternate field (name variants, topic
            #      description/keywords),
            # and WITHIN each tier by popularity (works_count, or cited_by_count for
            # works). The exact filter is case-insensitive because users type
            # lowercase. Keeping identifier matches above name-variant matches stops a
            # high-works entity that merely has an alternate name containing the query
            # (e.g. an author whose alt-name contains "jas") from displacing entities
            # whose visible name actually matches. See oxjob #516.
            ranked_query = Q(
                "function_score",
                query=autocomplete_query,
                functions=[
                    {
                        "filter": full_name_query(q) if entity_names else exact_match_query(exact_fields, q),
                        "weight": 2000000,
                    },
                    *([{"filter": primary_query, "weight": 1000000}] if tier_functions is None else tier_functions),
                    {
                        "field_value_factor": {
                            "field": popularity_field,
                            "modifier": "log1p",
                            "missing": 0,
                        }
                    },
                ],
                score_mode="sum",
                boost_mode="sum" if entity_names else "replace",
            )

            s = s.query(ranked_query)

        s = s.sort("_score", f"-{popularity_field}")

        s = s.source(source_fields)
        preference = clean_preference(q)
        s = s.params(preference=preference)

    # track_total_hits folds the exact count into the one search request;
    # a separate s.count() round-trip roughly doubled cold-query latency (#648).
    s = s.extra(track_total_hits=True)
    response = s.params(timeout='5s').execute()
    if q and not canonical_id_found:
        # A no-op unless hits carry the keyword branch's query names.
        set_matched_alternatives(response, q)

    result = OrderedDict()
    result["meta"] = {
        "count": response.hits.total.value,
        "db_response_time_ms": response.took,
        "page": 1,
        "per_page": 10,
    }
    result["results"] = response
    return result


def set_matched_alternatives(hits, q):
    """On each keyword hit that matched q only through one of its
    display_name_alternatives, set `matched_alternative` to that alternative, so
    the hint can show why "myocardial infarction" appeared for "heart att"."""
    for hit in hits:
        matched = set(getattr(hit.meta, "matched_queries", None) or [])
        if ALTERNATIVE_MATCH not in matched or NAME_MATCH in matched:
            continue
        alternative = matching_alternative(
            q, getattr(hit, "display_name_alternatives", None)
        )
        if alternative:
            hit.matched_alternative = alternative


def author_initials_query(q, spellings):
    """Any of a name's spellings in any of the author's names. The surname is the whole word when the
    initials were typed after it: `Greenberg ME` is not M. E. Greenberger."""
    kind = "match_phrase" if ends_with_initials(q) else "match_phrase_prefix"
    return reduce(
        operator.or_,
        (
            Q(kind, **{f"{field}.folded": spelling})
            for field in ("display_name", "display_name_alternatives")
            for spelling in spellings
        ),
    )


def author_prefix_query(field, names):
    """The words of any of the names in order, the last one maybe unfinished, accents or not."""
    return reduce(
        operator.or_,
        (Q("match_phrase_prefix", **{f"{field}.{part}": name}) for name in names for part in ("autocomplete", "folded")),
    )


def name_prefix_query(fields, spellings):
    """The words of any of the spellings in order, the last one maybe unfinished, in any field."""
    return reduce(
        operator.or_,
        (
            Q("match_phrase_prefix", **{f"{field}.autocomplete": spelling})
            for field in fields
            for spelling in spellings
        ),
    )


def exact_match_query(exact_fields, q):
    """Case-insensitive exact match of q on any of exact_fields."""
    return reduce(
        operator.or_,
        (
            case_blind_term(field, q)
            for field in exact_fields
        ),
    )


def search_canonical_id_single(index_name, s, q):
    canonical_id_found = False
    if (
        (index_name.startswith("author") and id_utils.is_author_openalex_id(q))
        or (index_name.startswith("concept") and id_utils.is_concept_openalex_id(q))
        or (
            index_name.startswith("institution")
            and id_utils.is_institution_openalex_id(q)
        )
        or (index_name.startswith("source") and id_utils.is_source_openalex_id(q))
        or (index_name.startswith("work") and id_utils.is_work_openalex_id(q))
    ):
        s = filter_openalex_id(q, s)
        canonical_id_found = True
    elif index_name.startswith("author") and id_utils.is_orcid(q):
        normalized_id = id_utils.normalize_orcid(q)
        orcid_id = f"https://orcid.org/{normalized_id}"
        s = s.filter(
            Q("term", ids__orcid=orcid_id) | Q("term", ids__observed_orcids=orcid_id)
        )
        canonical_id_found = True
    elif index_name.startswith("concept") and id_utils.is_wikidata(q):
        normalized_id = id_utils.normalize_wikidata(q)
        wikidata_id = f"https://www.wikidata.org/wiki/{normalized_id}"
        s = s.filter("term", ids__wikidata=wikidata_id)
        canonical_id_found = True
    elif index_name.startswith("institution") and id_utils.is_ror(q):
        normalized_id = id_utils.normalize_ror(q)
        ror_id = f"https://ror.org/{normalized_id}"
        s = s.filter("term", ror=ror_id)
        canonical_id_found = True
    elif index_name.startswith("source") and id_utils.is_issn(q):
        normalized_id = id_utils.normalize_issn(q)
        s = s.filter("term", ids__issn__lower=normalized_id)
        canonical_id_found = True
    elif index_name.startswith("work") and id_utils.is_doi(q):
        normalized_id = id_utils.normalize_doi(q)
        doi = f"https://doi.org/{normalized_id}"
        s = s.filter("term", ids__doi=doi)
        canonical_id_found = True
    return s, canonical_id_found


def search_canonical_id_full(s, q):
    canonical_id_found = False
    if id_utils.is_openalex_id(q):
        s = filter_openalex_id(q, s)
        canonical_id_found = True
    elif id_utils.is_orcid(q):
        normalized_id = id_utils.normalize_orcid(q)
        orcid_id = f"https://orcid.org/{normalized_id}"
        s = s.filter(
            Q("term", ids__orcid=orcid_id) | Q("term", ids__observed_orcids=orcid_id)
        )
        canonical_id_found = True
    elif id_utils.is_wikidata(q):
        normalized_id = id_utils.normalize_wikidata(q)
        wikidata_id = f"https://www.wikidata.org/wiki/{normalized_id}"
        s = s.filter("term", ids__wikidata=wikidata_id)
        canonical_id_found = True
    elif id_utils.is_ror(q):
        normalized_id = id_utils.normalize_ror(q)
        ror_id = f"https://ror.org/{normalized_id}"
        s = s.filter("term", ror=ror_id)
        canonical_id_found = True
    elif id_utils.is_issn(q):
        normalized_id = id_utils.normalize_issn(q)
        s = s.filter("term", ids__issn__lower=normalized_id.upper())
        canonical_id_found = True
    elif id_utils.is_doi(q):
        normalized_id = id_utils.normalize_doi(q)
        doi = f"https://doi.org/{normalized_id}"
        s = s.filter("term", ids__doi=doi)
        canonical_id_found = True
    return s, canonical_id_found


def filter_openalex_id(q, s):
    normalized_id = id_utils.normalize_openalex_id(q)
    openalex_id = f"https://openalex.org/{normalized_id}"
    s = s.filter("term", ids__openalex=openalex_id)
    return s


def is_valid_year(year_str):
    if len(year_str) != 4:
        return False
    try:
        int(year_str)
        return True
    except ValueError:
        return False


def is_valid_year_range(year_range_str):
    if len(year_range_str.split("-")) != 2:
        return False
    start_year, end_year = year_range_str.split("-")
    return is_valid_year(start_year) and is_valid_year(end_year)


def is_year_query(query_str):
    """Check if a string matches a year or a range of years."""
    if len(query_str) >= 1 and query_str[0] in ["<", "-", ">"]:
        return is_valid_year(query_str[1:])
    elif len(query_str) >= 1 and query_str[-1] == "-":
        return is_valid_year(query_str[:-1])
    elif "-" in query_str:
        return is_valid_year_range(query_str)
    else:
        return is_valid_year(query_str)
