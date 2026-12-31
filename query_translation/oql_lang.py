"""
OQL language engine (lexer + parser + field registry + canonical renderer).

This is the ONE production OQL engine. It was promoted verbatim from the v2
conformance oracle (`tests/oql/oql_v2.py`, oxjob #330); that file now re-exports
from here, so the "executable spec" and the shipping library are the same code
(oxjob #376, reconciling prod onto the oracle — formerly roadmap step 3 / #363).

Design anchors (see docs/oql-spec.md for prose, oxjob #330 EXPLORE.md for the why):
- Governing law: outside quotes = structure; inside quotes = literal text.
- Mixed AND/OR at one grouping level is a loud error (parens required).
- No implicit adjacency: two operands with no connective is an error.
- `[...]` is an ignored annotation; the ID is authoritative.
- `(...)` does double duty: boolean grouping of clauses AND a boolean group of
  search terms / values (`title has (a or b)`, `country is (us or uk)`). A
  list of 2+ bare terms/values must be parenthesized; a single one may be bare.
- Only `"` delimits strings; there are no escape sequences.
- Quotes = phrase with stemming ON; `exactly` = non-stemmed; `within N words` =
  whole-phrase proximity; `is similar to` = semantic. Wildcards `* ?` fire only
  bare; in quotes / leading / sub-3-char-prefix / in-proximity are errors.
"""
from __future__ import annotations

import contextvars
import datetime
import functools
import re
from dataclasses import dataclass, replace
from typing import Dict, List, Optional, Tuple

import settings
# Load the OQO data model without triggering the Flask-heavy package __init__.
from query_translation.oqo import (  # noqa: E402
    OQO, LeafFilter, BranchFilter, FilterType, GroupBy, CURLY_DQUOTE_MAP,
    canonicalize_oqo_column_ids, normalize_corpus, CORPUS_CANONICAL_PHRASE,
    VALID_ENTITY_TYPES, Measure, MeasureFilter, NUMERIC_MEASURES, Walk, AffiliationFilter,
    AuthorshipFilter)


# ---------------------------------------------------------------------------
# Diagnostics — a named code + human message + fix-it for every error/hint.
# Codes are the language-agnostic contract (charter decision 5); prose localizes.
# The vocabulary (every code + its severity / summary / default fix-it) and the
# carriers (OQLError, OQLHint) live in the shared `diagnostics` registry so the
# parser, the OQO validator, and the editor can't drift (oxjob #363). Re-exported
# here for backwards compatibility (`from ...oql_lang import OQLError` still works).
# Raises go through `oql_error(...)`, which validates the code against the registry
# and fills in the canonical fix-it when a site doesn't supply one.
# ---------------------------------------------------------------------------
from query_translation.diagnostics import OQLError, OQLHint, oql_error  # noqa: E402
from core.search_punctuation import wildcard_chars_as_punctuation  # noqa: E402  (pure; #1327)


# ---------------------------------------------------------------------------
# Field / column registry (a focused stand-in for the #294/#331 properties
# registry). Maps human + technical OQL field names to OQO column ids + a kind.
# ---------------------------------------------------------------------------
# kind: 'search' (column = base; real id = base + .search[.exact|.semantic])
#       'bool'   (value is true/false; optional human "it's ..." phrasing)
#       'num'    (int comparison + equality)
#       'id'     (entity id equality / set)
#       'enum'   (slug equality / set)
#       'string' (literal-string equality, e.g. doi/orcid)
# The engine is fully case-insensitive on values (verified live 2026-06-02:
# US==us, Article==article, I136…==i136…), so value case is purely cosmetic.
# We canonicalize for readability, NOT correctness:
#   casing 'lower'  -> enum slugs (article, gold, en)
#   casing 'upper'  -> ISO country codes (US, GB) — convention, what people read
#   casing ''       -> IDs / strings / search text: preserved verbatim (an
#                      OpenAlex ID's uppercase prefix is its conventional form;
#                      search text is the user's literal text). col_… refs are
#                      ALWAYS preserved regardless of casing (they self-identify).
# Whether the renderer synthesizes a `[display name]` for a column's values
# (opaque IDs + country codes — human-readable slugs like article/gold don't;
# `article [article]` is noise) is NOT stored here: it derives from the
# registry's `entity_type` via `namespace_for_column` (oxjob #565).
@dataclass
class Field:
    column: str          # base column (search) or full column_id (non-search)
    kind: str
    oql: str             # canonical OQL spelling for rendering
    casing: str = ""     # '' | 'lower' | 'upper'
    is_float: bool = False  # num kind: True = decimals allowed (fwci); False = integer
                            # (year, count). Integer fields collapse a strict bound
                            # PAIR to an inclusive range via ±1 (`>42 and <100` -> 43-99).
    # date kind (oxjob #407). A date AXIS field (publication_date / created_date /
    # updated_date) routes its OPERATOR to one of three real ES `DateField` params:
    #   `is YYYY-MM-DD` -> the base column   (exact day; ES term)
    #   `>= d`          -> date_from_col      (inclusive lower; ES gte)
    #   `<= d`          -> date_to_col        (inclusive upper; ES lte)
    #   strict `>`/`<`  -> the base column   (ES gt/lt)
    # The inclusive bounds MUST go to from_*/to_* — the base param has no gte/lte
    # form at ES (see EXPLORE.md). A date BOUND column (from_*/to_*) carries
    # date_axis (the axis render word, e.g. "date") + date_bound (">="/"<="); it has
    # no standalone render word and renders as `<date_axis> >=|<= <value>`.
    date_from_col: str = ""  # axis field: column for the inclusive lower bound (>=)
    date_to_col: str = ""    # axis field: column for the inclusive upper bound (<=)
    date_axis: str = ""      # bound column: axis word to render with
    date_bound: str = ""     # bound column: ">=" or "<="


_FIELDS: List[Tuple[List[str], Field]] = []  # (alias-spellings, Field)


def _f(oql, column, kind, aliases=(),
       casing=None, is_float=False,
       date_from_col="", date_to_col="", date_axis="", date_bound=""):
    if casing is None:
        casing = "lower" if kind == "enum" else ""
    fld = Field(column=column, kind=kind, oql=oql, casing=casing,
                is_float=is_float, date_from_col=date_from_col, date_to_col=date_to_col,
                date_axis=date_axis, date_bound=date_bound)
    spellings = [oql] + list(aliases)
    _FIELDS.append(([s.lower() for s in spellings], fld))
    return fld


def _canon_value_case(value, fld: "Field"):
    """Apply the column's cosmetic value casing (never touches col_… refs)."""
    if not isinstance(value, str) or value.startswith("col_") or not fld.casing:
        return value
    return value.lower() if fld.casing == "lower" else value.upper()


# ===========================================================================
# ⚠️  GUARDRAIL (oxjob #406) — `_FIELDS` is NOT the place for names or aliases.
#
# The properties registry (`core/properties.py` ENTITY_PROPERTIES, with labels +
# input spellings curated in `core/display_names.py`) is the SOURCE OF TRUTH for
# what a field is *called* (its `display_name`) and what alternate spellings parse
# into it (its `aliases`). That registry is consumed OUTSIDE OQL (the GUI, the
# `/properties` catalog, docs), which is exactly why it's the right place to fix.
#
# `_FIELDS` exists ONLY for OQL's parse/render *mechanics* that the engine registry
# doesn't model: the `kind` (search/id/enum/num/string/bool), value `casing`,
# and the `.search` mode encoding. (Booleans render as a plain
# `<name> is true|false` clause — no sentence templates.) The *column a word resolves
# to per entity* is derived
# from the registry at parse time (`_entity_resolve_field`) and render time
# (`_augment_by_column_for_homonyms`) — NOT hand-mapped here.
#
# So before adding a `_f(...)`: if you're reaching for it to give a field a nicer
# NAME, or to add an input ALIAS, or to surface a field on a NON-works entity —
# STOP. That's a `core/display_names.py` change (it improves the shared registry
# for everyone, not just OQL). Adding it here instead silently forks the source of
# truth and re-introduces the entity-blindness #406 removed. `_FIELDS` is a
# tempting low-effort shortcut; resist it.
# ===========================================================================

# --- search fields (column is the *base*; .search suffix added per mode) ---
# `title.search` is a GUI/docs alias for display_name.search (facetConfigs.js: "Alias for
# display_name.search to support URLs like /works?filter=title.search:ai"); the elastic-api
# honors it as a filter, so OQL must resolve it too or a shared "Title"-scope URL errors in
# the editor with `unknown field "title.search"` (oxjob #397).
_f("title", "display_name", "search", aliases=["display_name.search", "display_name", "title.search"])
# Render word "title-abstract" is the registry's canonical display_name (#381 Phase 5).
# Hyphens since 2026-10-03 (#1512/#1521): slashes separate namespaces and ids in OpenAlex
# ids (fields/27, doi:10.1038/...). "title/abstract" and every older spelling stay parse
# aliases forever.
_f("title-abstract", "title_and_abstract", "search",
   aliases=["title/abstract", "title/abs", "title & abstract", "title and abstract", "title_and_abstract.search", "title_and_abstract", "title&abstract"])
# oxjob #1521: title and abstract text OR the keywords a phrase in the query names.
_f("title-abstract-keywords", "title_abstract_keywords", "search",
   aliases=["title/abstract/keywords", "title abstract keywords", "title_abstract_keywords.search", "title_abstract_keywords", "title/abs/keywords"])
_f("abstract", "abstract", "search", aliases=["abstract.search"])
# "full text" is the canonical broad full-text scope: title + abstract + full text
# (oxjob #374; render word = the registry display_name, #381 Phase 5). All broad-search
# spellings — including the one-word "fulltext", the old "anywhere" word, and the
# deprecated "default.search" param name — fold in here and emit fulltext.search, so OQL
# never produces the deprecated default.search key. (Stray default.search columns from
# external URL→OQO still render to "full text" via the _BY_COLUMN alias below.)
_f("full text", "fulltext", "search",
   aliases=["fulltext.search", "fulltext", "anywhere", "any field", "default", "default.search"])
# oxjob #430: "text" is the non-works broad-search canonical (column `text.search` —
# name + alternate names + description/keywords per entity). Mechanics only here
# (the #406 guardrail); human input aliases ("anywhere"/"any field"/"default") live
# on the registry side in core/display_names.py. `text.search` exists only on
# non-works entities, so the entity-aware resolver maps "text" to it there; "full
# text" stays the works broad word (fulltext.search). Both render their own word —
# no homonym collision, since they are distinct columns.
_f("text", "text", "search", aliases=["text.search"])
_f("raw affiliation", "raw_affiliation_strings", "search",
   aliases=["raw_affiliation_strings.search", "affiliation", "raw affiliation string"])
_f("byline", "raw_author_name", "search",
   aliases=["raw_author_name.search", "raw author name"])
_f("institution name", "institutions.display_name", "search",
   aliases=["institutions.display_name.search"])
# NOTE: OQL deliberately does NOT support keyword free-text search (`keyword.search`).
# The GUI has no keyword text-search facet — its "keyword" is purely the `keywords.id`
# ENTITY picker — so for GUI parity the word "keyword" is the entity filter (registered in
# the ids section below), not a search. (Jason 2026-06-09, #402.) The `keyword.search`
# engine param still exists for raw URLs; OQL just doesn't surface it.

# --- numeric ---
_f("year", "publication_year", "num")
# Render word "citation count" = the registry display_name (#381 v1.5.0): the COUNT,
# kept distinct from the cited_by/cites relationship filters. Old "citations" → alias.
# Friendly input aliases ("citations", "cited by count") live in the properties
# registry (core/display_names.py), not here — the registry-alias fallback parses
# them; _FIELDS keeps only the canonical word + the raw column-id alias. (#406 1c)
_f("citation count", "cited_by_count", "num")
_f("FWCI", "fwci", "num", aliases=["fwci"], is_float=True)
# The work's citation count normalized by subfield + year, as a percentile (0-100).
# Render word = registry display_name "citation percentile by subfield" (#363 case 4).
_f("citation percentile by subfield", "citation_normalized_percentile.value", "num",
   is_float=True)

# --- dates (oxjob #407) ---
# ONE friendly axis field per date; the OPERATOR routes to one of three real ES
# `DateField` params. Render words are the registry display_names ("date" /
# "created date" / "updated date") so the consistency gate stays green with no
# /properties change. Literals are full ISO `YYYY-MM-DD` only (Jason 2026-06-09;
# bare years live at `year is 2020`). Inclusive bounds (`>=`/`<=`) route to the
# from_*/to_* params (the base column has only exact-day + strict >/< at ES — see
# EXPLORE.md). The bound columns are registered too (drops them off the #363 raw
# fallback) and render via the axis word: `date >= 2020-01-01`.
#
# Plan-gating: the created/updated axes are daily sync (Member+ and Partner, plus older
# Premium/Institutional plans). The API proxy enforces it, not the engine: it reads the
# engine's meta.x_query and answers HTTP 403 {"error":"Plan upgrade required"}
# (oxjobs #1689, #1850). OQL just surfaces the fields. Never put a free-tier
# created/updated example in user-facing links; `date` (publication) is free.
_f("date", "publication_date", "date",
   date_from_col="from_publication_date", date_to_col="to_publication_date")
_f("created date", "created_date", "date",
   date_from_col="from_created_date", date_to_col="to_created_date")
_f("updated date", "updated_date", "date",
   date_from_col="from_updated_date", date_to_col="to_updated_date")
# oxjob #1709 (ruling D19): how much of `date` the record states, a closed vocabulary (day, month, year); null = we
# can't tell. Not a date axis: an enum like `indexed in`.
_f("publication date precision", "publication_date_precision", "enum")
# Bound columns: parse the raw from_*/to_* key (so it leaves the #363 fallback and
# a GUI-shared `from_created_date=…` URL round-trips), RENDER via the axis word.
_f("from_publication_date", "from_publication_date", "date", date_axis="date", date_bound=">=")
_f("to_publication_date", "to_publication_date", "date", date_axis="date", date_bound="<=")
_f("from_created_date", "from_created_date", "date", date_axis="created date", date_bound=">=")
_f("to_created_date", "to_created_date", "date", date_axis="created date", date_bound="<=")
_f("from_updated_date", "from_updated_date", "date", date_axis="updated date", date_bound=">=")
_f("to_updated_date", "to_updated_date", "date", date_axis="updated date", date_bound="<=")

# --- booleans (oxjob #363) ---
# Booleans are ordinary subject-predicate-value clauses: `<name> is true|false`
# (the old "it's …"/"it has …" special case was removed). The render word is the
# Field.oql below AND the registry display_name (core/display_names.py) — kept in
# lockstep so OQL, /properties, and the GUI builder all show the same noun.
_f("open access", "open_access.is_oa", "bool")
_f("global south", "authorships.institutions.is_global_south", "bool")
_f("retracted", "is_retracted", "bool")
_f("pulled", "is_pulled", "bool")  # oxjob #2264: retracted, withdrawn or removed
_f("has DOI", "has_doi", "bool")
_f("has ORCID", "has_orcid", "bool")
# Full text available in some open repository (engine open_access.any_repository_has_fulltext).
_f("has repository fulltext", "open_access.any_repository_has_fulltext", "bool")
# Citation-percentile band flags (subfield+year normalized). (#363 case 4 siblings)
_f("top 1% cited", "citation_normalized_percentile.is_in_top_1_percent", "bool")
_f("top 10% cited", "citation_normalized_percentile.is_in_top_10_percent", "bool")

# --- ids (entity references) ---
_f("institution", "authorships.institutions.lineage", "id")
_f("author", "authorships.author.id", "id")
_f("source", "primary_location.source.id", "id")
_f("topic", "primary_topic.id", "id")
_f("topics", "topics.id", "id")
_f("funder", "funders.id", "id")
# Publisher of the work's primary source (canonical column host_organization_lineage;
# `publisher_lineage` stays an input alias — a P-id; lineage so a parent publisher matches
# its imprints). Mirrors `funder`: an entity-id reference, name-resolved via the publishers
# namespace. (oxjob #363 discovery loop run #1; identity re-key oxjob #455 Phase B)
_f("publisher", "primary_location.source.host_organization_lineage", "id")
# Render word "SDG" = the registry display_name (#381 Phase 5: acronym made canonical
# everywhere). Long forms stay parse aliases.
# "sustainable development goal(s)" input aliases live in the registry (#406 1c).
_f("SDG", "sustainable_development_goals.id", "id",
   aliases=["sdg"])
# oxjob #1312: closed study-designs vocabulary (bare slugs, like "listed in"); input
# aliases ("study designs", "study_designs") live in the registry (core/display_names.py).
_f("study design", "study_designs.id", "enum")
# An author's last known institution, with its child organizations (a university's labs and
# institutes), as `institution` on works and `at` on authors: one meaning for "institution"
# everywhere (oxjob #594, ticket 22523). The id alone is `exact last known institution`, as works
# say `exact institution`; old `last_known_institutions.id:` URLs keep their exact meaning.
_f("last known institution", "last_known_institutions.lineage", "id")
_f("exact last known institution", "last_known_institutions.id", "id")
# Where the author works now, set by them or a curator (oxjob #4071); the same two words' shape.
_f("current institution", "current_institutions.lineage", "id")
_f("exact current institution", "current_institutions.id", "id")
# `primary_topic.domain.id` is the canonical works column the GUI facets as "domain"
# (entityToSelect domains); `domain.id` is the OQL-only shorthand. Fold the GUI param in
# as an alias so it parses to / renders "domain" and drops off the #363 fallback. (#402)
_f("domain", "domain.id", "id")
_f("field", "primary_topic.field.id", "id")
# subfield of the work's primary topic (topic hierarchy: domain > field > subfield > topic).
# Was missing while its siblings field/domain/topic were registered (oxjob #363 discovery run #2);
# render word = registry display_name "subfield"; name-resolved via the native subfields namespace.
_f("subfield", "primary_topic.subfield.id", "id")
_f("openalex id", "ids.openalex", "id", aliases=["id"])   # `ID is (W1 or W2)` (#1555)
# Citation relationships to a specific work (W-id; resolves the work's title).
# cited_by:W = works in W's reference list; referenced_works:W (input alias
# cites:W) = works citing W. Since #557 the FILTER leaves render as row-subject
# verb phrases (`it cites (…)` / `it's cited by (…)` — see _ROW_SUBJECT_RENDER);
# these words surface only on column/sort. The outgoing edge's word is "cites"
# everywhere (word unification, #557) — its row is registered with the other
# work-relationship ids below; the old alias `_f("cites","cites")` row is gone
# (the input word "cites" is now the canonical word itself).
_f("cited by", "cited_by", "id")

# --- collection (same-type membership) ---
# The same-type `collection:` filter: "this row's entity is a member of Collection
# col_…". Surfaced as `<subject> is in collection col_…` where the subject is the
# queried entity (works-centric registry → "work"). Cross-type membership reuses the
# referenced entity's own column (e.g. `country`/`institution`/`author`) — no separate
# field. kind "collection" parses a bare col_… scalar (no name resolution). (oxjob #363)
_f("work", "collection", "collection", aliases=["works"])

# --- enums (slug values) ---
_f("type", "type", "enum")
# Render word "open access status" = the registry display_name (#381 Phase 5); the
# greedy field matcher prefers it over the 2-word "open access" bool when "status"
# follows. Old "OA status" → parse alias.
# "OA status" input alias lives in the registry (#406 1c).
_f("open access status", "open_access.oa_status", "enum", aliases=["oa_status"])
# Country codes: ISO uppercase canonical + resolve a [display name] (Germany, not de).
_f("country", "authorships.countries", "enum", casing="upper")
_f("country code", "country_code", "enum", casing="upper")
_f("author country", "last_known_institutions.country_code", "enum", casing="upper")
# Languages resolve a [display name] (English, not en) from config/languages.yaml,
# like countries — a closed code vocabulary, not a "super obvious" enum. (oxjob #363 case 5)
_f("language", "language", "enum")
# The source's type (journal / conference / repository / ebook platform / book series /
# metadata / other). Render word = the engine registry display_name `source type`
# (`core/display_names.py`). Slug enum; multi-word values like "ebook platform" are
# valid atoms. Distinct from `type` (the WORK's type, column `type`). (oxjob #363)
_f("source type", "primary_location.source.type", "enum")

# --- literal strings ---
_f("DOI", "doi", "string", aliases=["doi"])
# "author orcid" input alias lives in the registry (#406 1c).
_f("ORCID", "authorships.author.orcid", "string")
# The work's journal, by ISSN (engine param primary_location.source.issn; accepts ISSN-L or
# any of a source's ISSNs). Literal string like DOI/ORCID — no name resolution. WoS `IS=`,
# Scopus `ISSN()`. (oxjob #363 discovery loop run #1)
_f("ISSN", "primary_location.source.issn", "string",
   aliases=["issn"])

# --- oxjob #402 friendly-name audit (long-tail GUI/docs columns) ---
# Front-B-only batch: every render word below already equals the column's registry
# `display_name` (no core/display_names.py change, no PROPERTIES_VERSION bump). The
# raw column_id stays a structural alias so the #363 input-alias fallback drops it.

# distinct-count metrics (kind num; registry display_names already clean).
_f("reference count", "referenced_works_count", "num")
_f("institutions count", "institutions_distinct_count", "num")
_f("countries count", "countries_distinct_count", "num")

# DOI prefix match (engine param doi_starts_with; literal string, no resolution).
_f("DOI prefix", "doi_starts_with", "string")

# Corresponding-author / -institution entity-id filters (name-resolved via the
# authors / institutions namespaces, like `author` / `institution`).
_f("corresponding author", "corresponding_author_ids", "id")
_f("corresponding institution", "corresponding_institution_ids", "id")

# Bibliographic coordinates (kind string — issues/pages are free-text labels, e.g. "S1",
# "iv"). PROPERTIES_VERSION 1.9.0 curated the registry display_names from the raw
# "biblio issue"/… humanized ids. The citation's volume NUMBER (biblio.volume) has no OQL
# word at all, not even its raw id (it is unlisted, see works/fields.py). oxjob #2065
# (Jason, 13 Nov 2026): the word "volume" (volume.id, a chapter's book, oxjob #1554) is
# retired too: a work's book is its "parent work"; the parser says so (_RETIRED_FIELD_WORDS).
_f("issue", "biblio.issue", "string")
_f("first page", "biblio.first_page", "string")
_f("last page", "biblio.last_page", "string")

# Legacy / external work ids (kind string — literal, no name resolution).
# Registry display_names curated in 1.9.0 from raw "ids mag"/"ids pmid"/"ids pmcid".
_f("MAG ID", "ids.mag", "string")
_f("PMID", "ids.pmid", "string")
_f("PMCID", "ids.pmcid", "string")
_f("arXiv ID", "ids.arxiv", "string")  # oxjob #2177
_f("ISBN", "ids.isbn", "string")  # oxjob #3090: a book's ISBN-13s; any ISBN form is read as those

# APC (article processing charge). Only the USD estimated-paid column is curated —
# its registry display_name is already clean ("estimated APC paid", and it's the one
# faceted in the GUI), so this is Front-B only (no display_name change, no version
# bump). It's a currency amount (USD, may be fractional) → num/is_float. The other 7
# apc columns (apc_list.{value,value_usd,currency,provenance}, apc_paid.{value,
# currency,provenance}) are deliberately LEFT OUT OF SCOPE per Jason (2026-06-08):
# native-currency duplicates + provenance/currency metadata aren't worth an OQL
# surface; they stay on the #363 raw-key input-alias fallback as documented residue.
_f("estimated APC paid", "apc_paid.value_usd", "num", is_float=True)

# More Front-B-only columns (registry display_names already clean — no
# core/display_names.py change, no PROPERTIES_VERSION bump).
# ROR id of an affiliated institution (literal string, no name resolution — the
# ROR *is* the identifier the user types). Engine param authorships.institutions.ror.
_f("ROR ID", "authorships.institutions.ror", "string")
# Work-relationship id filters, mirroring cited_by: each references a WORK, so
# they name-resolve via the `works` namespace (edge overrides in namespace_for_column).
# referenced_works = this work's reference list; related_to = OpenAlex "related works".
# #557 word unification: referenced_works's word is "cites" everywhere (filter
# verb, column header, sort) — matching the prod GUI chips and the oxurl input
# alias `cites:`. "references" survives as an accepted input alias (registry
# aliases in core/display_names.py); `reference count` (referenced_works_count)
# keeps its own word. (Declaration order is NOT load-bearing: since #567 the
# reverse-map build asserts loudly if two rows ever claim one column.)
_f("cites", "referenced_works", "id")
_f("related to", "related_to", "id")
# "raw-but-good" distinct-count metrics (kind num, integer counts; display_names
# are auto-humanized but already read cleanly, so Front-B with the existing word).
_f("authors count", "authors_count", "num")
_f("locations count", "locations_count", "num")
# --- oxjob #572 cross-entity impact metrics (strict GUI==OQL parity) ---
# First-class curated fields like `citation count` (footing decided by Jason
# 2026-07-06): the summary_stats family exists on authors/sources/institutions/
# funders/publishers/concepts (never works — like `author country`, the column
# registers non-works and entity-resolves everywhere it exists). Render words ==
# registry display_names. Curation also frees them from the entity-fallback
# `_faceted_everywhere` render gate.
_f("h-index", "summary_stats.h_index", "num")
_f("i10-index", "summary_stats.i10_index", "num")
_f("2-year mean citedness", "summary_stats.2yr_mean_citedness", "num", is_float=True)

# --- oxjob #402 booleans (content / identifier / index flags) ---
# Plain subject-predicate-value bools: `<name> is true|false` (oxjob #363). The
# render word (Field.oql) matches the registry display_name (core/display_names.py);
# input aliases live there too, per the _FIELDS guardrail above.
_f("has abstract", "has_abstract", "bool")
_f("has references", "has_references", "bool")
_f("PubMed", "has_pmid", "bool")
_f("has PMCID", "has_pmcid", "bool")
_f("has arXiv ID", "has_arxiv", "bool")  # oxjob #2177
_f("MAG-only", "mag_only", "bool")
_f("extended index", "is_xpac", "bool")
_f("paratext", "is_paratext", "bool")
# oxjob #2064: the work's type is traditional (core/work_type_classes.py)
_f("traditional scholarly work", "is_traditional", "bool")
# oxjob #2065: parent and child works. "parent work" is a work id (lists a book's chapters);
# the link type is a closed vocabulary of bare keys (subwork, component, data-series; oxjob #2724),
# like "study design". Input aliases live in the registry (core/display_names.py).
_f("parent work", "parent_works.id", "id")
_f("relationship to parent work", "parent_works.relationship", "enum")
# oxjob #2481: the new name of the relationship (the link-types vocabulary); the old word reads the same
# until 1 March 2027
_f("link type to parent work", "parent_works.link_type", "enum")
_f("has parent work", "has_parent_work", "bool")
# No curated row for works `lineage` ("work lineage" in the registry): a curated row names its
# column on EVERY entity at render, and institutions and publishers have their own `lineage`.
# The registry word and the raw id both parse on works; it renders as `lineage`.
_f("child works count", "child_works_count", "num")
# oxjob #2481: the works that review this one (peer, preprint and book reviews); no stored value counts as 0
_f("reviewed by count", "reviewed_by_count", "num")
# oxjob #2264: the notices that retracted, withdrew or removed a work. "pull notice" is a work id (lists the works one
# notice pulled); its link type is a closed vocabulary of bare keys (retraction, withdrawal, removal). Either brings
# pulled works back (core.default_view.PULLED_FIELD_KEYS).
_f("pull notice", "pull_notice_works.id", "id")
_f("pull notice link type", "pull_notice_works.link_type", "enum")
# oxjob #3262 (Launch B): the clinical trials a work cites. Before it the words answer as any unknown field, for
# everyone. "clinical trial is R1 and reports a trial's results is true" matches within one trial (core.same_entry).
if settings.CLINICAL_TRIALS_WORKS_PUBLIC:
    _f("clinical trial", "clinical_trials.id", "id")
    _f("reports a trial's results", "clinical_trials.reports_results", "bool")
    _f("clinical trial registration number", "clinical_trials.registration_numbers", "string")
    _f("cited by clinical trials count", "cited_by_clinical_trial_count", "num")

# --- oxjob #402 Tier-1 open-access first-class columns ---
_f("best open version", "best_open_version", "string")
_f("indexed in", "indexed_in", "enum")
_f("PDF-linked", "has_content.pdf", "bool")
_f("OA accepted", "best_oa_location.is_accepted", "bool")
_f("OA published", "best_oa_location.is_published", "bool")
# "full text" alone is the broad full-text SEARCH field; the availability flag keeps
# the "has …" qualifier to avoid the _ALIAS collision (oxjob #363, Jason's call).
_f("has full text", "has_fulltext", "bool")
_f("has AI disclosure", "has_ai_disclosure", "bool")  # oxjob #2788

# --- oxjob #402 Tier-2 location/source mirror BOOLEANS ---
# Scope words: primary_location unmarked ("primary …"), best_oa_location "best OA …",
# locations "any location …". Names match the registry display_name.
_f("primary OA", "primary_location.is_oa", "bool")
_f("primary published", "primary_location.is_published", "bool")
_f("primary accepted", "primary_location.is_accepted", "bool")
_f("has ISSN", "primary_location.source.has_issn", "bool")
_f("CWTS core", "primary_location.source.is_core", "bool")
_f("suspected hijacked", "primary_location.source.is_suspected_hijacked", "bool")  # oxjob #2600; sources: homonym, bare is_suspected_hijacked
_f("source listed in", "primary_location.source.listed_in", "enum")
_f("DOAJ", "primary_location.source.is_in_doaj", "bool")
_f("OA source", "primary_location.source.is_oa", "bool")
_f("best OA source DOAJ", "best_oa_location.source.is_in_doaj", "bool")
_f("best OA source listed in", "best_oa_location.source.listed_in", "enum")
# --- non-works entity booleans (oxjob #406 1c) ---
# `is_oa`/`is_in_doaj` are sources columns. "fully OA" (`is_oa`) also filters
# works.is_oa. The "DOAJ" word is shared with works' primary_location.source.is_in_doaj
# but on a DIFFERENT column — the entity resolver re-points it per entity (the
# `_ALIAS["doaj"]` key is order-dependent but every query is entity-scoped). `is_core`
# ("CWTS core") is a HOMONYM of works' primary_location.source.is_core — no entry
# needed; the resolver maps the word to bare is_core on sources.
_f("fully OA", "is_oa", "bool")
_f("DOAJ", "is_in_doaj", "bool")
# `listed_in` (sources) is a HOMONYM of works' primary_location.source.listed_in via
# "source listed in"; the bare word is registered for the sources entity (oxjob #1205).
_f("listed in", "listed_in", "enum")
_f("any location OA", "locations.is_oa", "bool")
_f("any location published", "locations.is_published", "bool")
_f("any location accepted", "locations.is_accepted", "bool")
_f("any location CWTS core", "locations.source.is_core", "bool")
_f("any location suspected hijacked", "locations.source.is_suspected_hijacked", "bool")  # oxjob #2600
_f("any location source listed in", "locations.source.listed_in", "enum")
_f("any location DOAJ", "locations.source.is_in_doaj", "bool")
_f("submitted version OA", "has_oa_submitted_version", "bool")
# oxjob #1526: query-time join booleans on the work's primary source (looked up in the sources
# index; filter only). Words == registry display_names.
_f("source global south", "primary_location.source.is_global_south", "bool")
_f("source OJS", "primary_location.source.is_ojs", "bool")
_f("source high OA rate", "primary_location.source.is_high_oa_rate", "bool")
_f("source preprint repository", "primary_location.source.is_preprint_repository", "bool")

# --- oxjob #402 Tier-2 location/source mirror STRING / ENUM / ID cols ---
# The mirror set's non-boolean half. These had raw auto-humanized display_names, so this is a
# Front-A batch: core/display_names.py curated to the matrix scope words + PROPERTIES_VERSION
# 1.9.0 -> 1.10.0 (MINOR, blanket-approved), THEN registered here (render word == new
# display_name, enforced by the registry-consistency gate). Scope words mirror the bool block:
# primary unmarked / "best OA …" / "any location …". `primary_location.license` now owns bare
# "license" (resolving the live best_oa/locations duplicate). The host_organization /
# publisher_lineage / host_institution_lineage family is deliberately deferred — its
# publisher-vs-institution-vs-ambiguous-host-org disambiguation is a judgment call grouped
# with batch 7. id cols name-resolve via the `sources` namespace (oql_renderer).
# ISSN / version / license: literal strings (no name resolution), like primary's ISSN.
_f("best OA license", "best_oa_location.license", "string")
_f("any location license", "locations.license", "string")
_f("license", "primary_location.license", "string")
_f("best OA source ISSN", "best_oa_location.source.issn", "string")
_f("any location source ISSN", "locations.source.issn", "string")
_f("primary version", "primary_location.version", "string")
_f("any location version", "locations.version", "string")
# source type: slug enum (mirrors primary's "source type").
_f("best OA source type", "best_oa_location.source.type", "enum")
_f("any location source type", "locations.source.type", "enum")
# source id: entity-id reference, name-resolved via the sources namespace (mirrors primary's
# "source"). Name resolution derives from registry entity_type (#565).
_f("best OA source", "best_oa_location.source.id", "id")
_f("any location source", "locations.source.id", "id")

# --- oxjob #402 batch 7 (GUI-faceted long-tail; scoped to what the current GUI supports
# per Jason 2026-06-09 — anything not GUI-faceted or with ambiguous naming is left out of OQL
# and stays on the #363 raw fallback). All Front-B (registry display_names already clean).
# institution type: the affiliated institution's type (education / healthcare / company / …);
# slug enum, mirrors source type. GUI displayName "institution type".
_f("institution type", "authorships.institutions.type", "enum")
# oxjob #2437: what kind of agent each author is (human / organization / software-agent); slug
# enum like institution type. GUI displayName "author type". `author type is not software-agent`
# keeps the works with no software-agent author (a must_not on the authorships array).
_f("author type", "authorships.author.type", "enum")
# awards: grant/award entity-id, name-resolved via the awards namespace. GUI displayName
# "awards" (entityToSelect awards). Name resolution derives from entity_type (#565).
_f("awards", "awards.id", "id")
# continent of an affiliated institution. GUI facet "Continent" (entityToSelect continents);
# values are `continents/Q15`-style ids that resolve to a name (Africa, Europe, …) via the
# continents namespace — id kind, like `domain`. (#402 batch 7, Jason-approved 2026-06-09)
_f("continent", "authorships.institutions.continent", "id",
   aliases=["institution continent"])   # Haiku's cow path (#1555), as `institution country`
# keyword: the curated-keyword ENTITY filter (GUI facet "keyword", entityToSelect keywords),
# name-resolved via the keywords namespace — like topic/domain. This claims the word "keyword"
# (OQL no longer registers keyword.search; see the search section). Registry display_name for
# keywords.id is already "keyword" → Front-B. (Jason 2026-06-09, #402)
_f("keyword", "keywords.id", "id")

# Reverse map: column_id (final, incl. search suffix stripped to base) -> Field.
# Populated by `_build_by_column()` — the SINGLE build site, defined below once
# its helpers (`_entity_resolve_field`, `_entity_fallback`) exist (oxjob #567).
# Nothing reads this map at import time before that build runs.
_BY_COLUMN: Dict[str, "Field"] = {}


def canon_value_for_column(value, column_id):
    """Apply a column's canonical value-casing by `column_id` (e.g. country codes
    -> upper, enum slugs -> lower). Public bridge so the OQO canonicalizer matches
    the parser's casing on the OQO-JSON submit path (oxjob: oqo-canonicalizer-enum-
    casing); the parser already routes every parsed value through `_canon_value_case`.
    Unknown columns and `col_…` set refs pass through untouched."""
    fld = _BY_COLUMN.get(column_id)
    return _canon_value_case(value, fld) if fld else value


def is_integer_column(column_id) -> bool:
    """True for a numeric column whose values are whole numbers (year,
    cited_by_count) — distinct from a float num column (fwci). Used by the OQO
    canonicalizer to collapse a strict integer bound PAIR to an inclusive range
    (`>42 and <100` -> `>=43 and <=99` -> 43-99). (oxjob #363)"""
    fld = _BY_COLUMN.get(column_id)
    return bool(fld and fld.kind == "num" and not fld.is_float)


def is_numeric_column(column_id) -> bool:
    """True for any num-kind column (integer or float). The type authority for
    the OQO canonicalizer's string→number value coercion."""
    fld = _BY_COLUMN.get(column_id)
    return bool(fld and fld.kind == "num")


# alias-string -> Field, and the max alias word-length for greedy matching
_ALIAS = {}
for _spellings, _fld in _FIELDS:
    for s in _spellings:
        _ALIAS[s] = _fld
# Longest alias, in words: the greedy matchers' lookahead. Was a literal 4 until the
# 5-word "any location source listed in" silently failed to parse (oxjob #1205).
_MAX_ALIAS_WORDS = max(len(_s.split()) for _s in _ALIAS)

# Works field words that no longer exist, with what replaced them: (why, fix-it). The parser
# answers them with the unknown-field diagnostic plus these words (oxjob #2065).
_RETIRED_FIELD_WORDS = {
    "volume": ("a work's book is now one of its parent works.",
               "Use parent work, e.g. works where parent work is W123"),
    "volume.id": ("a work's book is now one of its parent works.",
                  "Use parent work, e.g. works where parent work is W123"),
}

# Parser entity vocabulary. Single source of truth is the OQO validator's
# `oqo.VALID_ENTITY_TYPES` (hyphenated canonical forms, e.g. `source-types`,
# `institution-types`, `oa-statuses`) so the two can't drift again (oxjob #621:
# the parser list used to be narrower + spelled multi-word entities with a space,
# so the GUI's hyphenated `source-types` token failed to parse). We ALSO accept
# the space spelling of each multi-word entity as an input synonym; the greedy
# two-word match in `_parse_entity` canonicalizes it back to the hyphenated form.
ENTITY_TYPES = set(VALID_ENTITY_TYPES) | {
    e.replace("-", " ") for e in VALID_ENTITY_TYPES if "-" in e
}

# `&` is an accepted INPUT synonym for `and` (oxjob #363). It lexes as its own
# WORD token when surrounded by spaces (`&` is not a _WORD_BREAK char, so a spaced
# `&` runs to the next break = a lone "&"); recognizing it here makes every
# connective check (`.val.lower() in _CONNECTIVES`) treat it as `and`. The captured
# token never reaches render — `_precedence_tree` folds any non-`or` connective into
# a `BranchFilter(join="and")`, so canonical output is always the spelled-out `and`.
_CONNECTIVES = {"and", "or", "&"}

# Words that TERMINATE a multi-word search run (#1, oxjob #363) — a connective,
# `not`, or a search/directive keyword the grammar reads after the run. When one
# of these appears as a LITERAL word inside a stemmed search value it must be
# quoted on render (`… "and" …`) so it folds back as an escaped literal rather
# than re-parsing as structure. `_Parser._is_run_break_word` reads this set.
_SEARCH_RUN_RESERVED = _CONNECTIVES | {"not", "stemmed", "within", "group",
                                       "sample"}

# Words that open a pipeline step after a `;`, besides `then` (oxjob #1555).
_STEP_OPENERS = {"first", "next", "finally", "lastly"}

# Step verbs that need no opener after a `;` (oxjob #1555, Jason 2026-10-08: no
# `then` or `finally` between a comparison and its summary).
_BARE_STEP_VERBS = {"summarize", "compare"}

# Inside a `compare` step (oxjob #1555): `versus` separates the things compared,
# `by` opens a breakdown, `on` the measures. They end an item's conditions.
_VERSUS = {"versus", "vs", "vs."}
# Fewest things a comparison lists. One thing against the whole set (the summary row)
# is the open question (2026-10-08); the write test reads it both ways.
MIN_COMPARE_ITEMS = 2
_COMPARE_STOPS = _VERSUS | {"by", "on", "using"}

# The shape of an ID of each entity type (oxjob #1555): what `[ID]` and the permissive
# URL forms must reduce to. An unknown type takes a letter-and-digits or all-digits ID.
_ID_SHAPES = {
    "authors": r"[Aa]\d+", "institutions": r"[Ii]\d+", "sources": r"[Ss]\d+",
    "publishers": r"[Pp]\d+", "funders": r"[Ff]\d+", "topics": r"[Tt]\d+",
    "concepts": r"[Cc]\d+", "works": r"[Ww]\d+", "awards": r"[Gg]\d+",
    "keywords": r"[a-z0-9]+(?:-[a-z0-9]+)*", "subfields": r"\d+", "fields": r"\d+",
    "domains": r"\d+", "sdgs": r"\d+", "continents": r"[Qq]\d+",
    "countries": r"[A-Za-z]{2}", "languages": r"[A-Za-z]{2,3}",
    "work-types": r"[a-z][a-z-]*", "oa-statuses": r"[a-z]+", "licenses": r"[a-z0-9][a-z0-9-]*",
    "source-types": r"[a-z][a-z -]*", "institution-types": r"[a-z][a-z-]*",
    "indexes": r"[a-z]+", "study-designs": r"[a-z0-9][a-z0-9-]*",
    "contributor-roles": r"[a-z][a-z-]*",
    "author-types": r"[a-z][a-z-]*",
    "relationships": r"[a-z][a-z-]*",
    "link-types": r"[a-z][a-z-]*",
    "source-lists": r"[a-z0-9][a-z0-9-]*",
    "clinical-trials": r"[Rr]\d+", "trial-statuses": r"[a-z][a-z-]*", "intervention-types": r"[a-z][a-z-]*",
}
_UPPER_ID_TYPES = {"authors", "institutions", "sources", "publishers", "funders", "topics",
                   "concepts", "works", "awards", "continents", "countries", "clinical-trials"}
_HOST_RE = re.compile(r"^(?:https?://)?(?:www\.|api\.)?openalex\.org/", re.I)
_SDG_HOST_RE = re.compile(r"^(?:https?://)?metadata\.un\.org/sdg/", re.I)
# An entity's path (`institutions/`, works' `types/`), never the first half of a name ("Biological/Vaccine", oxjob #3262)
_PATH_RE = re.compile(rf"^(?:{'|'.join(sorted({*_ID_SHAPES, 'types', 'locations'}))})/", re.I)


def _short_id(namespace: str, text: str) -> str:
    """An entity ID in its short canonical form (oxjob #1555, Jason 2026-10-08: be
    permissive): `https://openalex.org/I63966007`, `openalex.org/institutions/i63966007`,
    `http://api.openalex.org/institutions/I63966007` and `institutions/I63966007` all
    read `I63966007`; `https://metadata.un.org/sdg/13` reads `13`. Anything that isn't
    an ID of the namespace's shape after that comes back unchanged (the validator
    names what's wrong)."""
    s = _SDG_HOST_RE.sub("", _HOST_RE.sub("", text.strip(), count=1), count=1)
    if "/" in s:
        s = _PATH_RE.sub("", s, count=1)
    shape = _ID_SHAPES.get(namespace)
    if shape is None or re.fullmatch(shape, s, re.I) is None:
        return text
    return s.upper() if namespace in _UPPER_ID_TYPES else (
        s if re.fullmatch(r"\d+", s) else s.lower())
_ID_PREFIX_RE = re.compile(r"^(?:https?://openalex\.org/)?(?:[a-z-]+/)?", re.I)

# One real ID per namespace, for the "needs its ID" fix.
_ID_EXAMPLE = {
    "authors": "[Stephen Hawking](A5066175077)",
    "institutions": "[Harvard University](I136199984)",
    "sources": "[Nature](S137773608)", "publishers": "[Elsevier BV](P4310320990)",
    "funders": "[National Institutes of Health](F4320332161)",
    "topics": "[Marine and coastal ecosystems](T10032)", "countries": "[Kenya](KE)",
}


def _phrase_noun(word: str) -> Optional[str]:
    """`works` -> works; a walk noun in the plural -> its entity; else None."""
    from query_translation.walks import noun_entity
    w = word.lower()
    if w in ("works", "work"):
        return "works"
    hit = noun_entity(w)
    return hit[0] if hit is not None and hit[1] else None


def _starts_set_phrase(toks, i: int) -> bool:
    """`(works where ...`, `(the authors of works ...`: a set phrase (oxjob #1555)."""
    t = toks[i] if i < len(toks) else None
    if t is not None and t.kind == "WORD" and t.val.lower() == "the":
        i += 1
        t = toks[i] if i < len(toks) else None
    if t is None or t.kind != "WORD":
        return False
    nxt = toks[i + 1] if i + 1 < len(toks) else None
    # a known noun, or any word followed by `of` / `where` (a misnamed set gets
    # the set phrase's own error, not a list's)
    return _phrase_noun(t.val) is not None or (
        nxt is not None and nxt.kind == "WORD" and nxt.val.lower() in ("of", "where"))


def _set_phrase_query(toks: List[Tok], pos: int) -> List[Tok]:
    """A set phrase as the tokens of the query it names (oxjob #1555, Jason
    2026-10-08: no `get`, no article): `authors of works where X` is `get works where
    X; then get authors of those works`; `works of authors where X` is `get authors
    where X; then get all those authors' works`. A leading `the` is accepted."""
    from query_translation.walks import plural, possessive
    chain, i = [], 0
    while True:
        if i < len(toks) and toks[i].kind == "WORD" and toks[i].val.lower() == "the":
            i += 1
        t = toks[i] if i < len(toks) else None
        ent = _phrase_noun(t.val) if t is not None and t.kind == "WORD" else None
        if ent is None:
            raise oql_error("OQL_BAD_SET_PHRASE",
                            "a set names its things: works, or authors (institutions, "
                            "sources ...) of works",
                            "e.g. in the set (works where year >= 2020), or in the set "
                            "(authors of works where title has (kelp))",
                            t.pos if t is not None else pos)
        chain.append(ent)
        i += 1
        if i < len(toks) and toks[i].kind == "WORD" and toks[i].val.lower() == "of":
            i += 1
            continue
        break
    rest = toks[i:]
    # `where ...`, or `in the collection [name](col_x)` as after `get works` (the
    # echo writes a collection's works that way, oxjob #1555)
    if rest and not (rest[0].kind == "WORD" and rest[0].val.lower() in (
            ("where", "in", "at", "ever", "now", "currently") if chain == ["authors"]
            else ("where", "in"))):
        raise oql_error("OQL_BAD_SET_PHRASE", f'unexpected "{rest[0].val}" in the set',
                        "e.g. in the set (works where year >= 2020)", rest[0].pos)

    def words(text):
        return [Tok("WORD", w, pos) for w in text.split()]
    out = words(f"get {plural(chain[-1]) if chain[-1] != 'works' else 'works'}") + list(rest)
    for k in range(len(chain) - 2, -1, -1):
        ent, prev = chain[k], chain[k + 1]
        out += [Tok("SEMI", ";", pos)] + words("then")
        if prev == "works" and ent != "works":
            out += words(f"get {plural(ent)} of those works")
        elif ent == "works" and prev != "works":
            out += words(f"get all {possessive(prev, False)} works")
        else:
            raise oql_error("OQL_BAD_SET_PHRASE",
                            f"a set walks between works and other things, not "
                            f"{plural(prev)} to {plural(ent)}",
                            "e.g. in the set (authors of works where ...)", pos)
    return out


def _search_base(tree) -> Optional[str]:
    """The search field every leaf of a search tree runs on (`title_and_abstract`),
    or None when the tree isn't one search (oxjob #1555)."""
    if isinstance(tree, LeafFilter):
        col = tree.column_id or ""
        for suf in (".search.exact", ".search"):
            if col.endswith(suf):
                return col[: -len(suf)]
        return None
    if isinstance(tree, BranchFilter):
        bases = {_search_base(f) for f in tree.filters}
        return bases.pop() if len(bases) == 1 and None not in bases else None
    return None


def _compare_split(items: List) -> GroupBy:
    """The things a `compare` step lists -> one split (oxjob #1555): the values of
    one field when every item is `<field> is <one value>` on that field; the
    searches of one search field when every item searches it; else one condition
    per item (what `group those works into (...)` made)."""
    items = [LeafFilter(i.column_id, not i.value, "is")
             if isinstance(i, LeafFilter) and isinstance(i.value, bool) and i.is_negated
             else i for i in items]
    uniq = []
    for i in items:   # `A versus A`: one row, as a listed split keeps one
        if i not in uniq:
            uniq.append(i)
    items = uniq
    if all(isinstance(i, LeafFilter) and i.operator == "is" and not i.is_negated
           and not isinstance(i.value, (list, bool)) for i in items):
        cols = {i.column_id for i in items}
        if len(cols) == 1 and _search_base(items[0]) is None:
            col = cols.pop()
            fld = _BY_COLUMN.get(col)
            if fld is not None and fld.kind not in ("search", "collection", "bool"):
                return GroupBy(column_id=col, values=[i.value for i in items])
    bases = {_search_base(i) for i in items}
    if len(bases) == 1 and None not in bases:
        return GroupBy(column_id=bases.pop() + ".search", values=list(items))
    return GroupBy(conditions=list(items))


def _is_link_text(toks, i: int) -> bool:
    """`toks[i]` is a `[name]` with a `(` right after it, no space: a Markdown link's
    text (oxjob #1555), not a trivia `[name]` annotation."""
    t = toks[i]
    nxt = toks[i + 1] if i + 1 < len(toks) else None
    return (t.kind == "ANNOT" and nxt is not None and nxt.kind == "LP"
            and nxt.pos == t.pos + len(t.val) + 2)


def _is_entity_id(namespace: str, text: str) -> bool:
    """`text` (a bracket's content or a bare word) is an ID in `namespace`."""
    shape = _ID_SHAPES.get(namespace, r"[A-Za-z]?\d+")
    return re.fullmatch(shape, _ID_PREFIX_RE.sub("", text.strip(), count=1)) is not None

# Characters dropped from a STEMMED search value on render (#3, oxjob #363): the
# ES stemmed-search analyzer strips this punctuation anyway (so dropping it is
# result-preserving), and left in place it would break a re-parse — `?`/`*` read
# as bare wildcards (OQL_WILDCARD_NEEDS_EXACT), `|`/`()[]` etc. as structure.
# Genuine wildcards live on the `.search.exact` column and are NOT routed here.
_STRUCTURE_CHARS = r'|()\[\],;"'
_STEMMED_DROP_CHARS_RE = re.compile(f"[?*{_STRUCTURE_CHARS}]")
# ...but a wildcard that ran on unstemmed text stays (oxjob #2606, see _render_term)
_UNSTEMMED_DROP_CHARS_RE = re.compile(f"[{_STRUCTURE_CHARS}]")


def _render_stemmed_search_value(value: str, keep_wildcards: bool = False) -> str:
    """Render the inner form of a stemmed `.search` value for OQL (#1 single
    node): drop characters that wouldn't survive a stemmed re-parse (#3) and
    quote any embedded reserved word so it reads as a literal, not a connective
    (#2). Returns the space-joined token form WITHOUT the outer parentheses.
    `keep_wildcards`: the text isn't stemmed, so `*` and `?` are wildcards (#2606)."""
    drop = _UNSTEMMED_DROP_CHARS_RE if keep_wildcards else _STEMMED_DROP_CHARS_RE
    cleaned = drop.sub(" ", value or "")
    toks = cleaned.split()
    return " ".join(f'"{t}"' if t.lower() in _SEARCH_RUN_RESERVED else t
                    for t in toks)


# ---------------------------------------------------------------------------
# Lexer
# ---------------------------------------------------------------------------
@dataclass
class Tok:
    kind: str   # WORD | STRING | ANNOT | LP | RP | COMMA | OP | SEMI
    val: str
    pos: int


_WORD_BREAK = set(' \t\n"[](),;!')
_DOI_START = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/)?10\.\d{4,9}/\S")


def lex(s: str) -> List[Tok]:
    # Coerce curly/smart double-quotes to ASCII (1:1, length-preserving so token
    # positions stay exact). Multi-quote runs (`"""x"""`) are collapsed
    # position-preservingly in the STRING branch below. (oxjob #363)
    s = s.translate(CURLY_DQUOTE_MAP)
    toks: List[Tok] = []
    i, n = 0, len(s)
    while i < n:
        c = s[i]
        if c in ' \t\n':
            i += 1
            continue
        if c == '"':
            # Collapse a run of 2+ opening/closing quotes to a single delimiter,
            # so `"""universiteit maastricht"""` lexes as ONE string (the literal
            # the user meant) rather than three. Positions reference the ORIGINAL
            # offsets (no rewrite), so diagnostics stay accurate. (oxjob #363)
            start = i
            while i + 1 < n and s[i + 1] == '"':
                i += 1                       # skip extra opening quotes
            j = s.find('"', i + 1)
            if j == -1:
                raise oql_error("OQL_UNTERMINATED_STRING",
                               f'unterminated string starting at position {start}',
                               'add a closing double-quote (")', start)
            content = s[i + 1:j]
            i = j
            while i + 1 < n and s[i + 1] == '"':
                i += 1                       # skip extra closing quotes
            toks.append(Tok("STRING", content, start))
            i += 1
            continue
        if c == '[':
            j = s.find(']', i + 1)
            if j == -1:
                raise oql_error("OQL_UNTERMINATED_ANNOTATION",
                               f'unterminated annotation [ starting at position {i}',
                               'add a closing bracket (])', i)
            toks.append(Tok("ANNOT", s[i + 1:j], i))
            i = j + 1
            continue
        if c == ']':
            # a `]` with no `[` before it (e.g. an unfilled `[[placeholder]]`): every
            # other character either starts a token or a WORD, and a bare `]` would
            # otherwise make an empty WORD forever (oxjob #1555 found the hang)
            raise oql_error("OQL_UNMATCHED_BRACKET",
                           f'a "]" at position {i} has no "[" before it',
                           'remove it, or put text with brackets inside double quotes', i)
        if c == '(':
            toks.append(Tok("LP", c, i)); i += 1; continue
        if c == ')':
            toks.append(Tok("RP", c, i)); i += 1; continue
        if c == ',':
            toks.append(Tok("COMMA", c, i)); i += 1; continue
        if c == ';':
            toks.append(Tok("SEMI", c, i)); i += 1; continue
        if c in '><':
            op = c
            if i + 1 < n and s[i + 1] == '=':
                op += '='
            toks.append(Tok("OP", op, i)); i += len(op); continue
        if c == '!':
            # within-`.search`-value WoS NOT operator: `A!B` = A AND NOT B (#432).
            # Only meaningful infix inside a `has` value group; the parser
            # (_parse_search_operand) consumes it. A literal `!` must be quoted.
            toks.append(Tok("BANG", c, i)); i += 1; continue
        # WORD: run until a break char
        j = i
        while j < n and s[j] not in _WORD_BREAK:
            j += 1
        # a DOI keeps its parentheses (`10.1016/S0140-6736(20)30183-5`, the Lancet's
        # shape): a `(` right after a DOI's characters opens part of the DOI when its
        # `)` comes before any space (#1555, Haiku's cow path)
        while (j < n and s[j] == "(" and _DOI_START.match(s[i:j])
               and ")" in s[j:] and " " not in s[j:s.index(")", j)]):
            j = s.index(")", j) + 1
            while j < n and s[j] not in _WORD_BREAK:
                j += 1
        if j == i:   # never loop on a character no branch above takes
            raise oql_error("OQL_UNEXPECTED_CHARACTER",
                           f'unexpected "{c}" at position {i}', None, i)
        toks.append(Tok("WORD", s[i:j], i))
        i = j
    return toks


# ---------------------------------------------------------------------------
# Numeric values (oxjob #363). A num field's value is a single number. The dash
# range literal (`year is 2019-2023`, open-ended `2019-` / `-2023`) was REMOVED as
# OQL surface syntax — charter decision 24: write explicit endpoint clauses
# `year >= 2019 and year <= 2023`. `_RANGE_RE` is kept only to RECOGNIZE a typed
# dash so we can reject it with a targeted fix-it (not a generic "not a number").
# The OpenAlex URL range form `publication_year:2019-2023` and OQO bound leaves are
# unaffected — only the OQL literal goes away; a URL range still renders endpoints.
_RANGE_RE = re.compile(r"^(?P<lo>\d+(?:\.\d+)?)?-(?P<hi>\d+(?:\.\d+)?)?$")


# Full ISO date literal `YYYY-MM-DD` (oxjob #407). Tokenizes as a single WORD ('-'
# and digits are not word-break chars), exactly like the num value `2019-2023`.
# A full ISO timestamp (`2026-12-10T23:51:43.060Z`) reads too: a URL filter on a date-time
# field (updated_date) takes one and the query echo prints it back (oxjob #3262).
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?(?:Z|[+-]\d{2}:?\d{2})?)?$")


def _is_timestamp(val: str) -> bool:
    """A real moment, as the URL's DateTimeField reads one (core/fields.py), so `2026-13-45T99:99` is refused."""
    moment = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], val.replace("Z", "+00:00"))
    moment = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", moment)    # Python 3.9's fromisoformat: 6 digits, HH:MM
    try:
        datetime.datetime.fromisoformat(moment)
    except ValueError:
        return False
    return True


def _coerce_date(val: str, fld: "Field", pos):
    """Validate a full-ISO date literal for a date field; returns the string
    verbatim (dates aren't entities or numbers). Bare `2020` / `2020-03` are
    rejected (Jason 2026-06-09 — full ISO only; bare years live at `year`)."""
    if not _DATE_RE.match(val) or "T" in val and not _is_timestamp(val):
        raise oql_error("OQL_BAD_DATE",
                       f'"{val}" is not a date (YYYY-MM-DD) for "{fld.oql}"',
                       "e.g. date is (2020-05-17)", pos)
    return val


def _coerce_number(val: str, fld: "Field", pos):
    """Parse a single numeric atom to int (or float for is_float fields)."""
    try:
        return int(val)
    except ValueError:
        if fld.is_float:
            try:
                return float(val)
            except ValueError:
                pass
    # `citation count is above abc`: the comparison word met no number (#1589's list)
    message = (f'"{fld.oql}" needs a number after its comparison word'
               if val.lower() in _NUMBER_WORD_LEADS else f'"{val}" is not a number for "{fld.oql}"')
    example = f"{fld.oql} is 2020" if fld.oql == "year" else f"{fld.oql} is above 100"
    raise oql_error("OQL_BAD_NUMBER", message, f"e.g. {example}", pos)


def _range_endpoints(val: str):
    """If `val` is a removed dash range literal (`2019-2023`, open-ended `2019-` /
    `-2023`), return its `(lo, hi)` numeric sides (either may be None) — charter
    decision 24. Else None. A bare `-`, or a dash term with a non-numeric side
    (`2019-abc`), is NOT a range literal: those fall through to the scalar path and
    surface as OQL_BAD_NUMBER ("not a number"), the accurate diagnosis. Used only to
    raise OQL_RANGE_LITERAL_REMOVED on a typed dash with an endpoint-form fix-it."""
    m = _RANGE_RE.match(val)
    if not m or (m.group("lo") is None and m.group("hi") is None):
        return None
    if m.group("lo") is None:
        return None     # `-2023` is a negative number (oxjob #1555), not `<= 2023`
    return m.group("lo"), m.group("hi")


def _range_endpoint_fixit(field: str, lo, hi) -> str:
    """The endpoint-clause rewrite suggested for a rejected dash range literal:
    `field >= lo and field <= hi`, or the single inequality for an open-ended form."""
    parts = []
    if lo is not None:
        parts.append(f"{field} >= {lo}")
    if hi is not None:
        parts.append(f"{field} <= {hi}")
    return " and ".join(parts)


# ---------------------------------------------------------------------------
# Shared greedy matchers — the SINGLE source of truth for how the grammar
# recognizes a field and an operator. Pure, index-based, non-raising: they take a
# token list + a start index and return (match, …) or None without mutating state.
#
# Both the fail-fast parser (`_Parser`, below) and the non-raising editor-context
# walker (`oql_context.py`, oxjob #357) call these, so the editor can never offer or
# accept a field/operator the parser would reject — previously `oql_context` kept a
# *parallel* reimplementation that had already drifted (it didn't recognize the
# `is in collection` operator). oxjob #363, charter decision 13 ("the real lever is the
# framework-independent semantic layer"). `test_parse_context.py` asserts the two call
# sites agree.
# ---------------------------------------------------------------------------
def match_field(toks: List[Tok], i: int) -> Optional[Tuple[str, "Field", int]]:
    """Greedy longest field-alias match (up to `_MAX_ALIAS_WORDS`) at ``toks[i]``.
    Returns ``(spelling, Field, n_tokens)`` or ``None``."""
    best: Optional[Field] = None
    best_len = 0
    parts: List[str] = []
    for k in range(0, _MAX_ALIAS_WORDS):
        t = toks[i + k] if i + k < len(toks) else None
        if not t or t.kind != "WORD":
            break
        parts.append(t.val.replace("’", "'"))   # "a trial’s results", as a phone types it
        key = " ".join(parts).lower()
        if key in _ALIAS:
            best = _ALIAS[key]
            best_len = k + 1
    if best is None:
        return None
    spelling = " ".join(toks[i + k].val for k in range(best_len))
    return spelling, best, best_len


# --- Raw registry column_id fallback (oxjob #363) -------------------------
# OQL's curated `_FIELDS` give every common filter a friendly name; the raw
# oxurl column_id of a *curated* field already parses (it's listed as an alias).
# The gap was the long tail of columns with NO curated surface (e.g.
# `apc_paid.value_usd`, `ids.pmid`): submitting their raw key —
# which an oxurl-fluent user, or a round-tripped render of an unsurfaced column,
# naturally does — 400'd "unknown field". So accept those raw column_ids as input
# aliases, synthesizing a Field from the registry's operator metadata. The render
# stays canonical (an uncurated column renders its raw id, which round-trips
# through this same fallback).
#
# Scope = GUI/docs parity, NOT the full registry (Jason, 2026-06-08): only columns
# with a non-empty `Property.supported_by` (GUI-faceted or documented — #420, the
# registry-native successor of the retired INPUT_ALIAS_COLUMNS snapshot) —
# accepting the whole 207-column registry would surface internal / half-baked /
# redundant fields that only confuse people. Built lazily + defensively so
# `oql_lang` stays importable in lightweight contexts without the engine
# properties registry.
_REGISTRY_FALLBACK_CACHE: Optional[Dict[str, "Field"]] = None


def _registry_kind(prop, *, surface_rich_kinds: bool) -> str:
    """THE kind-derivation rule for registry-synthesized Fields (oxjob #567) —
    the single function both fallback doors call. (Curated `_f(...)` rows carry
    an explicit hand-picked kind and never come through here.)

    surface_rich_kinds=False is the works raw-column_id door's deliberately
    conservative policy, frozen as-is: a raw column_id renders raw and never
    name-resolves, so it only distinguishes comparable numbers ('range' in
    operators) from verbatim strings — never id/enum/bool.

    surface_rich_kinds=True is the entity-fallback door: `id` for entity
    references (carries `entity_type`), `bool` for booleans (an ordinary
    `<name> is true|false` clause since #363, the form the renderer prints; oxjob
    #3262), `date` for dates and moments, `num` for numbers/ranges, else verbatim
    `string`.
    """
    ops = set(getattr(prop, "operators", []) or [])
    if not surface_rich_kinds:
        return "num" if "range" in ops else "string"
    ptype = getattr(prop, "type", None)
    if ptype == "boolean":
        return "bool"
    if ptype in ("date", "datetime"):
        return "date"     # `latest start date first`, `start date > 2020-01-01` (oxjob #3262)
    if getattr(prop, "entity_type", None):
        return "id"
    if ptype == "number" or "range" in ops:
        return "num"
    return "string"


def _build_registry_fallback() -> Dict[str, "Field"]:
    try:
        from core.properties import get_entity_properties
        cols = get_entity_properties("works")
    except Exception:
        return {}
    out: Dict[str, Field] = {}
    for cid, prop in cols.items():
        key = cid.lower()
        if key in _ALIAS:
            continue                     # already curated (or its raw id is an alias)
        # An alias spelling (registry `alternate_of`, #446) is the same IDENTITY as
        # its canonical: gate + type it off the canonical, and parse it straight to
        # the canonical's Field — the curated one when it exists, so `journal is S…`
        # behaves exactly like `source is S…` (#455 Phase C).
        canon = getattr(prop, "alternate_of", None)
        target = (cols.get(canon) or prop) if canon else prop
        if not getattr(target, "supported_by", None):
            continue                     # identity not GUI-faceted / documented -> don't surface it (#420)
        ops = tuple(getattr(target, "operators", []) or [])
        if "search" in ops or "collection" in ops:
            # search columns are mode-encoded (.search/.search.exact) — expressed
            # via the curated friendly fields + quoting, not a raw-id leaf; the
            # `collection` column is curated. Skip both.
            continue
        curated = _BY_COLUMN.get(canon) if canon else None
        if curated is not None and curated.kind not in ("search", "collection"):
            # A one-kind lineage spelling (`publisher_lineage`) groups other ids than its canonical
            # (#3642), so it parses to itself: the URL echo's `group by ...publisher_lineage`
            # reruns as asked. A filter on it still folds (oqo.canonicalize_oqo_column_ids).
            out[key] = replace(curated, column=cid, oql=cid) if _lineage_kind(cid) else curated
            continue
        kind = _registry_kind(target, surface_rich_kinds=False)
        col = canon or cid
        out[key] = Field(column=col, kind=kind, oql=col, casing="",
                         is_float=(kind == "num"))
    return out


def _lineage_kind(column_id: str) -> bool:
    try:
        from core.group_by.utils import lineage_kind_prefix
    except Exception:
        return False
    return lineage_kind_prefix(column_id) is not None


def _registry_fallback_field(word: str) -> Optional["Field"]:
    """The synthetic Field for a raw registry column_id (case-insensitive), or
    None if `word` isn't a known works column (or the registry is unavailable)."""
    global _REGISTRY_FALLBACK_CACHE
    if _REGISTRY_FALLBACK_CACHE is None:
        _REGISTRY_FALLBACK_CACHE = _build_registry_fallback()
    return _REGISTRY_FALLBACK_CACHE.get(word.lower())


# --- entity-aware word -> column resolution (oxjob #406) -------------------
# OQL's `_FIELDS` registry maps a friendly word to ONE, works-default column, but
# the same word names a DIFFERENT column on a different entity: `domain` is
# `primary_topic.domain.id` on works but bare `domain.id` on topics; `ORCID` is
# `authorships.author.orcid` on works but `orcid` on authors; etc. The parser
# already knows the queried entity (`self._entity`), and the properties registry
# (`core/properties.py ENTITY_PROPERTIES`) is the entity-scoped source of truth
# for which column a name resolves to ON THAT ENTITY — keyed by each property's
# `display_name`/`aliases` (the gate `test_oql_render_word_equals_registry_
# display_name` keeps the OQL word == the works display_name, so the same friendly
# word indexes the entity-correct column on every entity). So: after the curated
# `match_field` gives us a Field's OQL render/parse *mechanics* (kind, casing),
# we re-point its *column* at the entity-correct one. Drift-proof:
# no hand-kept per-field override table — the registry's own display_names drive it.
_ENTITY_WORD_INDEX_CACHE: Dict[str, Dict[str, str]] = {}


def entity_named(word: str) -> bool:
    """`word` (`clinical trials` or `clinical-trials`) names an entity this caller may query: a public one, or one
    hidden until its launch (core.properties.HIDDEN_ENTITY_FIELDS_MODULES) for a caller who may see it; everyone else
    gets the unknown-entity answer they got before it existed. The gate is asked only for a hidden name (oxjob #3262)."""
    if word in ENTITY_TYPES:
        return True
    try:
        from core.properties import ENTITY_FIELDS_MODULES, HIDDEN_ENTITY_FIELDS_MODULES
    except ModuleNotFoundError as e:
        if e.name != "core":
            raise
        return False
    slug = word.replace(" ", "-")
    return slug in HIDDEN_ENTITY_FIELDS_MODULES and slug in ENTITY_FIELDS_MODULES


def _hidden(entity: Optional[str]) -> bool:
    """An entity hidden from this caller: the per-entity caches below answer it as unknown, whoever filled them."""
    try:
        from core import properties
    except ModuleNotFoundError as e:
        if e.name != "core":
            raise         # a broken install, not a lightweight context
        return False      # lightweight contexts: without the registry nothing fills these caches
    return bool(entity) and properties._hidden_from_caller(entity)


def _entity_word_index(entity: str) -> Dict[str, str]:
    """{display_name/alias (lower) -> column_id} for one entity, from the registry.
    Empty dict if the entity/registry is unavailable (keeps oql_lang importable in
    lightweight contexts without the engine properties registry)."""
    if _hidden(entity):
        return {}
    if entity in _ENTITY_WORD_INDEX_CACHE:
        return _ENTITY_WORD_INDEX_CACHE[entity]
    try:
        from core.properties import get_entity_properties
        props = get_entity_properties(entity) or {}
    except Exception:
        props = {}
    idx: Dict[str, str] = {}
    for cid, prop in props.items():
        names = [getattr(prop, "display_name", "")] + list(getattr(prop, "aliases", []) or [])
        for name in names:
            if name:
                idx.setdefault(name.lower(), cid)
    # a flag's name made from its column id (`is global south` on institutions, where funders
    # say `global south`) also answers to its word without `is`; a real name wins (oxjob #1555)
    for cid, prop in props.items():
        name = (getattr(prop, "display_name", "") or "").lower()
        if name.startswith("is "):
            idx.setdefault(name[3:], cid)
    _ENTITY_WORD_INDEX_CACHE[entity] = idx
    return idx


def _entity_resolve_field(fld: "Field", entity: Optional[str],
                          word: Optional[str] = None) -> "Field":
    """Re-point a curated Field's column at the column that actually exists on
    `entity` for the same friendly word, leaving every other (render/parse)
    attribute untouched. `word` (optional) is the spelling the user actually
    typed, when it differs from the Field's canonical `oql` word — the raw
    registry-column_id door matches e.g. `version` but hands back the curated
    Field whose word is "any location version", so resolving by `fld.oql` alone
    finds nothing on the queried entity (oxjob #850). A no-op when the curated column already exists on the
    entity (the works common case → byte-identical strict behavior), or when there
    is no entity, no registry, or no entity-correct column (→ the curated column
    flows through and the validator gates it as `invalid_column`). Booleans ARE
    resolved here too (a bool homonym like `CWTS core source` → works
    `primary_location.source.is_core` vs sources bare `is_core`); the bool clause
    parser calls this after matching the phrasing (oxjob #406 1c)."""
    if not entity or fld.kind == "collection":
        return fld
    try:
        from core.properties import get_entity_properties
        props = get_entity_properties(entity) or {}
    except Exception:
        return fld
    if fld.kind == "search":
        # Search bases are works-centric (`title` → display_name). When the queried
        # entity lacks `<base>.search` but carries `<word>.search` under the friendly
        # word itself (locations: `title.search`), re-point the base so the emitted
        # column exists on the entity (oxjob #748). Entities with the curated base
        # (works, authors, sources…) keep frozen behavior.
        if not props or (fld.column + ".search") in props:
            return fld
        base = fld.oql.lower()
        if base != fld.column and (base + ".search") in props:
            return replace(fld, column=base)
        return fld
    if not props or fld.column in props:
        return fld
    col = _entity_word_index(entity).get((word or fld.oql).lower())
    if col and col != fld.column:
        return replace(fld, column=col)
    return fld


# (The entity-homonym (#406) and alias-canonical (#455) render-side mappings
#  are tiers 1 and 2 of `_build_by_column()`, the single `_BY_COLUMN` build
#  site below.)


# Boolean sentence phrasings (oxjob #428) were removed in #363: booleans are now
# ordinary `<name> is true|false` clauses, so there are no curated bool_true/
# bool_false sentences and nothing for the /properties catalog to copy.


# --- entity-aware GUI-faceted registry fallback (oxjob #406, increment 1b) ---
# Part B coverage: a NON-works column with no curated `_FIELDS` surface and no
# homonym (e.g. `issn_l`/"ISSN-L" on sources, `works_count`/"works count" on
# authors, `summary_stats.h_index`/"h-index") gains an OQL surface here. Scope =
# the GUI-faceted subset per entity (`'gui' in Property.supported_by` — #420,
# Jason's GUI-parity lens), synthesized from the registry's own metadata
# so the friendly word == the engine `display_name`. Parsed by display_name, alias,
# OR raw column_id (oxurl-fluent users), greedily (multi-word labels like "works
# count"). An uncurated boolean reads as `<name> is true|false` on every entity but
# works, which keeps rendering its raw column id.
_ENTITY_FALLBACK_CACHE: Dict[str, Dict[str, "Field"]] = {}


def _build_entity_fallback(entity: str) -> Dict[str, "Field"]:
    try:
        from core.properties import get_entity_properties
        props = get_entity_properties(entity) or {}
    except Exception:
        return {}
    # works allows its GUI/docs union (`supported_by` non-empty); the non-works
    # entities allow the GUI-faceted columns only (`'gui' in supported_by` —
    # #572 strict GUI==OQL parity). Both read the per-property `supported_by`
    # annotation (#420), the registry-native successor of the retired
    # input_alias_columns snapshot. Works surfaces its uncurated supported columns
    # by display_name too (#455 Phase C, Jason 2026-07-23 — the display_names are
    # the human-reviewed #446 thread-B labels, so the old "don't surface uncurated
    # works columns" guard no longer buys quality; collision words still render raw
    # via the tier-3 works round-trip guard in `_build_by_column`).
    is_works = entity == "works"
    out: Dict[str, Field] = {}
    for cid in sorted(props):
        prop = props[cid]
        surfaces = getattr(prop, "supported_by", None) or frozenset()
        # clinical trials: every filter the schema contract documents (SCHEMA § 10), before and after launch; the
        # GUI's trial facets come from the same contract (oxjob #3262)
        allowed = bool(surfaces) if is_works else ("gui" in surfaces or entity == "clinical-trials")
        if not allowed:
            continue
        ops = set(getattr(prop, "operators", []) or [])
        if "search" in ops or "collection" in ops:
            continue
        # Reuse the curated Field when one exists — full fidelity (kind, casing,
        # and for booleans the sentence phrasing), so a removed alias
        # re-resolves to EXACTLY the curated behavior.
        curated = _BY_COLUMN.get(cid)
        if curated is not None and curated.kind not in ("search", "collection"):
            # a works word on this entity's own column (`institutions.type` on clinical trials): keep the word, point it here
            fld = curated if curated.column in props else replace(curated, column=cid)
        else:
            kind = _registry_kind(prop, surface_rich_kinds=True)
            if kind == "bool" and is_works:
                continue              # works keeps its raw-id render for an uncurated bool
            dn0 = getattr(prop, "display_name", None)
            if not dn0:
                continue
            fld = Field(column=cid, kind=kind, oql=dn0, casing="",
                        is_float=(kind == "num" and "mean_citedness" in cid))
        # parse by display_name, registry aliases, and the raw column_id
        for key in [getattr(prop, "display_name", "")] + list(getattr(prop, "aliases", []) or []) + [cid]:
            if key:
                out.setdefault(key.lower(), fld)
    # --- non-works SEARCH columns (#611 follow-up: `name` on authors et al.) ---
    # A search column's registry display_name/aliases become parse keys, exactly
    # like the non-search columns above — this is what lets `authors where name
    # has (einstein)` resolve (registry alias `name` on display_name.search).
    # Works is excluded: its search surface is fully curated in `_FIELDS`
    # ("title", "abstract", "full text", …) and Jason wants `name` works-free
    # (2026-07-17). Scope = the entity's WHOLE registry, not the GUI-faceted
    # allowlist: every non-works search column is a plain documented API filter
    # (default/display_name/text/description/keywords), there is no half-baked
    # tail to hide. A second, DETERMINISTICALLY-ORDERED pass with setdefault, so
    # search words can never displace a non-search claim, and a column that IS
    # its own canonical claims a contested word before an alias-column that the
    # canonicalizer would rewrite (`name` must land on display_name.search, not
    # on default.search → text.search). Only plain `.search` columns — the Field
    # carries the BASE column (curated-search convention: the value's quoting
    # picks .search / .search.exact at parse).
    if not is_works:
        try:
            from core.properties import canonicalize_column_id
        except Exception:
            return out
        search_cids = [
            cid for cid, prop in props.items()
            if cid.endswith(".search") and not cid.endswith(".search.exact")
            and "search" in set(getattr(prop, "operators", []) or [])
            and getattr(prop, "display_name", None)
        ]
        search_cids.sort(key=lambda c: (canonicalize_column_id(c, entity) != c, c))
        for cid in search_cids:
            prop = props[cid]
            dn0 = prop.display_name
            fld = Field(column=cid[: -len(".search")], kind="search", oql=dn0, casing="")
            for key in [dn0] + list(getattr(prop, "aliases", []) or []) + [cid]:
                if key:
                    out.setdefault(key.lower(), fld)
    return out


def _searched_too(entity: Optional[str], column: str) -> bool:
    """Whether a non-works entity also searches this exactly-filtered column (`<column>.search`)."""
    if not entity or entity == "works":
        return False
    fld = _entity_fallback(entity).get(column + ".search")
    return fld is not None and fld.kind == "search"


def _entity_fallback(entity: str) -> Dict[str, "Field"]:
    if _hidden(entity):
        return {}
    if entity not in _ENTITY_FALLBACK_CACHE:
        _ENTITY_FALLBACK_CACHE[entity] = _build_entity_fallback(entity)
    return _ENTITY_FALLBACK_CACHE[entity]


def match_entity_fallback(toks: List[Tok], i: int, entity: Optional[str]
                          ) -> Optional[Tuple[str, "Field", int]]:
    """Greedy longest GUI-faceted-registry match (up to `_MAX_ALIAS_WORDS`) at ``toks[i]`` for
    `entity`. Returns ``(spelling, Field, n_tokens)`` or ``None``. On works the index
    holds ONLY curated columns' registry aliases (so a dropped `_FIELDS` alias still
    parses); uncurated works columns stay on the `_registry_fallback_field` path."""
    if not entity:
        return None
    index = _entity_fallback(entity)
    if not index:
        return None
    best: Optional[Field] = None
    best_len = 0
    parts: List[str] = []
    for k in range(0, _MAX_ALIAS_WORDS):
        t = toks[i + k] if i + k < len(toks) else None
        if not t or t.kind != "WORD":
            break
        parts.append(t.val.replace("’", "'"))   # "a trial’s results", as a phone types it
        key = " ".join(parts).lower()
        if key in index:
            best = index[key]
            best_len = k + 1
    if best is None:
        return None
    spelling = " ".join(toks[i + k].val for k in range(best_len))
    return spelling, best, best_len


def _distinct_nonsearch_columns() -> set:
    """Engine column_ids that are real NON-search columns in some entity registry
    yet coincide with a curated search Field's base id (#799). Empty without the
    registry (lightweight contexts keep the base-claim status quo)."""
    try:
        from core.properties import ENTITY_PROPERTIES
    except Exception:
        return set()
    bases = {fld.column for _s, fld in _FIELDS if fld.kind == "search"}
    out = set()
    for props in ENTITY_PROPERTIES.values():
        for cid, prop in (props or {}).items():
            if cid in bases and "search" not in set(getattr(prop, "operators", []) or []):
                out.add(cid)
    return out


# --- the ONE `_BY_COLUMN` build (oxjob #567) --------------------------------
# Every render-side column->Field mapping is claimed HERE, in one pass with an
# EXPLICIT precedence ladder — nothing else writes `_BY_COLUMN`. Before #567
# this was a base pass plus three sequential `setdefault` augment passes whose
# net result silently depended on execution order and on `_FIELDS` declaration
# order. Now each mapping is a *claim* at a named precedence tier: a stronger
# (lower) tier always wins, and two DIFFERENT claims at a column's winning
# tier raise at import instead of resolving by iteration order.
#
# The tiers (strongest first):
#   0 curated         — a `_f(...)` row's own column, plus the deprecated
#                       `default` -> fulltext alias (#374).
#   1 homonym         — the entity-correct column a curated word resolves to
#                       on some entity (#406). `_BY_COLUMN` is a GLOBAL map
#                       keyed on each curated Field's works-default column, so
#                       e.g. authors' `orcid` / sources' `issn` would render
#                       RAW without these claims. Mapping back to the SAME
#                       curated Field guarantees the render word re-parses to
#                       this exact column — the round-trip holds by
#                       construction; columns with no parseable word render
#                       raw.
#   2 alias-canonical — the CANONICAL column_id of a curated Field whose
#                       column spelling is a filter alias (#455): parse-time
#                       canonicalization means OQOs carry the canonical id,
#                       which must render the curated word, not raw. Render-
#                       only — no registry display_name / PROPERTIES_VERSION
#                       impact.
#   3 entity-fallback — GUI-faceted non-works columns synthesized from the
#                       registry (#406 1b), so e.g. sources' `issn_l` renders
#                       "ISSN-L". SAFETY GATE: parsing a fallback word is
#                       entity-SCOPED but this map is GLOBAL, so a column only
#                       renders its friendly word when that word parses back
#                       on EVERY in-scope entity that has the column
#                       (`_faceted_everywhere`) — e.g. `works_count` is
#                       GUI-faceted only on funders, so it renders RAW (the
#                       column_id, which always round-trips).
def _build_by_column() -> None:
    tier_of: Dict[str, int] = {}

    def claim(tier: int, column: str, fld: "Field", source: str) -> None:
        cur = _BY_COLUMN.get(column)
        if cur is None:
            _BY_COLUMN[column] = fld
            tier_of[column] = tier
        elif tier_of[column] == tier and cur != fld:
            raise AssertionError(
                f"_BY_COLUMN conflict: column {column!r} claimed at tier {tier}"
                f" by both {cur.oql!r} and {fld.oql!r} ({source}). Resolve it"
                " explicitly (curate one row / split the tier) — never by"
                " declaration or iteration order.")
        # else: a stronger (lower) tier already owns the column.

    # Tier 0 — curated rows.
    # A SEARCH Field's `column` is its mode-less BASE id (`raw_affiliation_strings`
    # for `raw_affiliation_strings.search[.exact]`). Claim the full mode-encoded ids
    # for it too, so the search render (`_oql_field`) resolves by the leaf's real
    # column. And when the bare base id is ALSO a distinct, non-search engine
    # column (works `raw_affiliation_strings` = whole-string keyword equality, GUI
    # label "exact raw affiliation"), leave the base UNCLAIMED here so tier 3 can
    # give that column its own registry word — otherwise an equality leaf on it
    # rendered as the search word (`raw affiliation is (X)`), which does not
    # re-parse (oxjob #799, CNRS Q4b).
    distinct = _distinct_nonsearch_columns()
    for _spellings, fld in _FIELDS:
        if fld.kind == "search":
            for suf in (".search", ".search.exact", ".search.semantic"):
                claim(0, fld.column + suf, fld, "curated _FIELDS search row")
            if fld.column in distinct:
                continue
        claim(0, fld.column, fld, "curated _FIELDS row")
    # default.search is the deprecated alias of fulltext.search (oxjob #374):
    # render any stray `default` column (e.g. from an external URL->OQO) to
    # the canonical "fulltext" word so it round-trips into fulltext.search.
    claim(0, "default", _BY_COLUMN["fulltext"], "deprecated default alias")

    # Tiers 1-3 need the engine registry; without it (lightweight contexts)
    # the curated map alone stands.
    try:
        from core.properties import ENTITY_PROPERTIES, canonicalize_column_id
        entities = list(ENTITY_PROPERTIES.keys())
    except Exception:
        return
    # works first, so when several entities make the same-tier claim on one
    # column, works' claim is the one recorded (they must agree anyway —
    # `claim` raises on a genuine same-tier disagreement).
    order = ["works"] + [e for e in entities if e != "works"]

    for ent in order:                       # Tier 1 — homonyms (#406)
        for _spellings, fld in _FIELDS:
            if fld.kind in ("search", "collection"):
                continue
            resolved = _entity_resolve_field(fld, ent)
            if resolved.column != fld.column:
                # oxjob #878: a tier-1 claim makes `resolved.column` RENDER as
                # fld's friendly word globally. If any OTHER entity carries the
                # same column id but the word resolves elsewhere there (works:
                # "domain" -> primary_topic.domain.id while topics.domain.id
                # also exists) -- or doesn't resolve at all (awards) -- the
                # friendly render wouldn't round-trip on that entity. Keep the
                # raw-id render instead (same principle as the tier-3 works
                # round-trip guard below).
                if any(
                    resolved.column in (ENTITY_PROPERTIES.get(e) or {})
                    and (w := _entity_word_index(e).get(fld.oql.lower()))
                    is not None
                    and canonicalize_column_id(w, e)
                    != canonicalize_column_id(resolved.column, e)
                    for e in entities
                    if e != ent
                ):
                    continue
                claim(1, resolved.column, fld,
                      f"homonym of {fld.oql!r} on {ent}")

    for ent in order:                       # Tier 2 — alias canonicals (#455)
        for _spellings, fld in _FIELDS:
            if fld.kind in ("search", "collection"):
                continue
            canon = canonicalize_column_id(fld.column, ent)
            if canon != fld.column:
                claim(2, canon, fld,
                      f"alias-canonical of {fld.oql!r} on {ent}")

    # Per-entity GUI-faceted sets, projected from the registry's `supported_by`
    # annotation (#420 — the registry-native successor of the retired
    # GUI_FACETED_COLUMNS_BY_ENTITY snapshot). Works is excluded: it was never
    # in the per-entity snapshot (its fallback scope is the GUI∪docs union).
    gui_faceted_by_entity = {
        e: {c for c, p in (ENTITY_PROPERTIES.get(e) or {}).items()
            if "gui" in (getattr(p, "supported_by", None) or ())}
        for e in entities if e != "works"
    }

    def _faceted_everywhere(cid: str) -> bool:
        # Only entities in fallback SCOPE (those with at least one GUI-faceted
        # column) can parse a fallback word, so only they constrain whether a
        # friendly render round-trips. An in-scope entity that HAS the column
        # but doesn't facet it (e.g. authors has `works_count` but doesn't
        # surface it) forces raw render.
        for e, gui_cols in gui_faceted_by_entity.items():
            if not gui_cols:
                continue
            props = ENTITY_PROPERTIES.get(e) or {}
            if cid in props and cid not in gui_cols:
                return False
        return True

    for ent in entities:                    # Tier 3 — entity fallback (#406 1b)
        # `_entity_fallback()` builds (and caches) each entity's index against
        # `_BY_COLUMN` *as of this claim* — curated Fields (including tier-1/2
        # keys) are reused for full fidelity, so the interleaving of index
        # builds with claims is deliberate, frozen behavior.
        idx = _entity_fallback(ent)
        for cid, fld in idx.items():
            # only the canonical column_id key (fld.column) seeds the reverse
            # map, and only when the friendly word renders safely everywhere.
            if cid != fld.column or not _faceted_everywhere(cid):
                continue
            if ent == "works":
                # #455 Phase C: works joined tier 3 (supported/documented columns
                # render their registry display_name). Extra round-trip guard: the
                # word must resolve back to THIS field on works — a collision word
                # (e.g. "domain", owned by `primary_topic.domain.id`) or one past
                # the 4-token matcher cap keeps the raw-id render, which always
                # round-trips via the raw-column_id door.
                w = (fld.oql or "").lower()
                if len(w.split()) > 4 or idx.get(w) is not fld:
                    continue
            claim(3, cid, fld, f"entity fallback on {ent}")


_build_by_column()


def _search_word_of(base: str) -> str:
    """The canonical OQL word for a search column's BASE id, for error messages
    (#800: wildcard rejections must name the column, not the entity). Falls back
    to the raw base id if no Field claims it (can't happen for parsed input —
    the parser only reaches search paths through a registered word)."""
    fld = _BY_COLUMN.get(base + ".search") or _BY_COLUMN.get(base)
    return fld.oql if fld is not None else base


# --- registry-derived namespace resolution (oxjob #565) ----------------------
# "Which entity namespace does this column's value belong to" used to live in
# THREE hand-maintained maps (renderer `_RESOLVE_NAMESPACE`, editor
# `_COLUMN_AUTOCOMPLETE_ENTITY`, enum `_ENUM_COLUMN_NAMESPACE`) plus a fourth
# boolean copy (`Field.resolves_name`) — the #418/#455 silent-drift class
# (every new id column rendered bare / got no autocomplete until someone
# updated all four). The registry already knows the answer:
# `Property.entity_type` — exactly how the validator resolves namespaces.
# Derivation, strongest first:
#   1. override — the relation-edge oddballs the registry can't carry (below)
#   2. direct   — `ENTITY_PROPERTIES[entity][column_id].entity_type`,
#                 checking the preferred `entity` first, then works, then
#                 every entity (spellings are disjoint across entities in
#                 practice — the #406 exceptions are all overridden/excluded)
# (A third tier — resolving a homonym column's curated WORD to a typed sibling
#  column — was needed at #565 ship time and retired same-day: the registry
#  now carries entity_type on every homonym column (PROPERTIES_VERSION 7.0.0,
#  Jason-approved). If a future column derives None here, the fix is teaching
#  the registry its entity_type, not re-adding a fallback.)

_ENTITY_TYPE_OVERRIDES: Dict[str, Optional[str]] = {
    # Citation/relation edges reference a WORK. The registry deliberately
    # carries no entity_type on them — entity_type also grants collection
    # resolution (#394), a semantic decision not (yet) taken for edges.
    "cited_by": "works",
    "cites": "works",
    "referenced_works": "works",
    "related_to": "works",
    # co-occurrence relations (oxjob #1535) name authors and institutions: their
    # values are links with names (oxjob #1555) and autocomplete as those entities
    "co_author": "authors",
    "collaborator": "institutions",
    # oxjob #2065: a work's parent works and lineage are work ids, typed like the edges.
    "parent_works.id": "works",
    "pull_notice_works.id": "works",  # oxjob #2264: the notice is a work
    # one authorship's role (oxjob #2537): no works filter of its own, only inside a
    # same_authorship condition, where its values are links with names
    "authorships.contributor_roles.id": "contributor-roles",
}

# A row's OWN id never name-annotates: a resolver miss there means "no name
# for this kind of column", not "entity not found" (#418) — and bare `id`
# means a different entity on every entity page, so a global answer would lie.
_SELF_ID_COLUMNS = {"ids.openalex", "id", "openalex", "openalex_id"}

# entity_types whose values are self-describing slugs (`article`, `gold`,
# `cc-by`): annotating them (`article [article]`) is noise, so they carry NO
# annotation namespace. They still validate and autocomplete through their
# closed vocab (validator.CLOSED_VOCAB_NAMESPACE ∘ entity_type_for_column).
_READABLE_SLUG_TYPES = {"work-types", "oa-statuses", "source-types",
                        "institution-types", "licenses", "indexes"}

_ENTITY_TYPE_CACHE: Dict[Tuple[str, Optional[str]], Optional[str]] = {}


def entity_type_for_column(column_id: str, entity: Optional[str] = None
                           ) -> Optional[str]:
    """The registry `entity_type` of `column_id`'s values (raw: `work-types`,
    `countries`, `authors`, …), or None. The single derived source behind every
    column→namespace consumer (renderer annotation, editor autocomplete, enum
    suggestions). `entity` is a preference, not a scope — a column the given
    entity doesn't type still resolves via works / the other entities, matching
    the entity-blind behavior of the hand maps this replaces."""
    key = (column_id, entity)
    if key in _ENTITY_TYPE_CACHE:
        return _ENTITY_TYPE_CACHE[key]
    _ENTITY_TYPE_CACHE[key] = et = _derive_entity_type(column_id, entity)
    return et


def _derive_entity_type(column_id: str, entity: Optional[str]) -> Optional[str]:
    if column_id in _ENTITY_TYPE_OVERRIDES:
        return _ENTITY_TYPE_OVERRIDES[column_id]
    try:
        from core.properties import ENTITY_PROPERTIES
    except Exception:
        return None
    order = []
    for e in ([entity] if entity else []) + ["works"] + list(ENTITY_PROPERTIES):
        if e in ENTITY_PROPERTIES and e not in order:
            order.append(e)
    for e in order:
        prop = ENTITY_PROPERTIES[e].get(column_id)
        et = getattr(prop, "entity_type", None) if prop is not None else None
        if et:
            return et
    return None


def namespace_for_column(column_id: str, entity: Optional[str] = None
                         ) -> Optional[str]:
    """The name-ANNOTATION namespace for `column_id`, or None when its values
    never annotate (self-ids, readable slugs, un-namespaced columns). Non-None
    means: the renderer looks values up as `<namespace>/<short_id>` (native ES
    entities + the config/*.yaml closed vocabs), annotates hits `[Name]`, and
    marks misses `[no entity found]` (#418)."""
    if column_id in _SELF_ID_COLUMNS:
        return None
    fld = _BY_COLUMN.get(column_id)
    if fld is not None and fld.kind in ("search", "collection"):
        # search terms aren't entity values; a collection column's values are
        # opaque col_… refs (its entity_type exists for collection RESOLUTION,
        # not display names).
        return None
    et = entity_type_for_column(column_id, entity)
    if et is None or et in _READABLE_SLUG_TYPES:
        return None
    # the one entity_type whose config namespace differs is work-types->types,
    # and it's slug-excluded above — so namespace == entity_type here.
    return et


# Words for comparisons (oxjob #1555, Jason 2026-10-09: `published since 2020`): input
# for any year or date field (`year since 2020`), and the `published ...` phrases.
_WORD_OPS = {"since": ">=", "after": ">", "before": "<", "through": "<=", "until": "<=",
             "till": "<="}
_YEAR_RE = re.compile(r"^\d{4}$")   # a full date is `_DATE_RE` (above)


def _word_at(toks: List[Tok], j: int) -> Optional[str]:
    """The lowercased WORD at token j, else None."""
    t = toks[j] if j < len(toks) else None
    return t.val.lower() if t is not None and t.kind == "WORD" else None


def _value_tok_at(toks: List[Tok], i: int) -> Optional[Tok]:
    """The value token at i, looking inside a one-value `(...)`."""
    t = toks[i] if i < len(toks) else None
    if t is not None and t.kind == "LP":
        t = toks[i + 1] if i + 1 < len(toks) else None
    return t


def value_kind(text: str) -> Optional[str]:
    """`2020` -> "year", `2021-06-01` -> "date", else None."""
    if _YEAR_RE.match(text):
        return "year"
    if _DATE_RE.match(text):
        return "date"
    return None


def _year_or_date_at(toks: List[Tok], i: int) -> Optional[str]:
    """`2020` -> "year", `2021-06-01` -> "date" at token i (or inside a one-value `(...)`)."""
    t = _value_tok_at(toks, i)
    return value_kind(t.val) if t is not None and t.kind == "WORD" else None


# Words for a number's comparisons (Jason 2026-10-09: "numbers should read in words too,
# and be consistent ... always emit words"): the echo writes `is above`, `is at least`,
# `is below`, `is at most`; input also takes `over`, `under`, `more than`, `greater
# than`, `less than`, `fewer than`, with or without `is`. Only before a number, year or
# date, so a search word is never read as one.
NUMBER_WORDS = {">": "above", ">=": "at least", "<": "below", "<=": "at most"}   # the echo's
_NUMBER_WORD_OPS = {**{tuple(w.split()): op for op, w in NUMBER_WORDS.items()},
                    ("over",): ">", ("more", "than"): ">", ("greater", "than"): ">",
                    ("under",): "<", ("less", "than"): "<", ("fewer", "than"): "<"}
_NUMBER_WORD_LEADS = {words[0] for words in _NUMBER_WORD_OPS}   # `above`, `at`, `more`, ...
_NUMBER_RE = re.compile(r"^-?\d+(\.\d+)?$")   # a year too


def _number_word_op(toks: List[Tok], i: int):
    """`is above 30`, `at least 5`, `is at most 10` at token i -> (op, words), else None.
    (No key is a prefix of another, so a two-word then a one-word lookup decides.)"""
    j = i + (1 if _word_at(toks, i) == "is" else 0)
    w0 = _word_at(toks, j)
    for words in ((w0, _word_at(toks, j + 1)), (w0,)):
        op = _NUMBER_WORD_OPS.get(words)
        if op is not None:
            t = _value_tok_at(toks, j + len(words))
            if t is not None and t.kind == "WORD" and (_NUMBER_RE.match(t.val) or _DATE_RE.match(t.val)):
                return op, j - i + len(words)
            return None
    return None


def _match_word_op(toks: List[Tok], i: int):
    """`since`, `after`, `before`, `through`, `until`, `up to` before a year or date ->
    (op, words, "year"|"date"), else None (so a search word is never read as one)."""
    w0 = _word_at(toks, i)
    if w0 == "up" and _word_at(toks, i + 1) == "to":
        op, n = "<=", 2
    else:
        op, n = _WORD_OPS.get(w0), 1
    kind = op and _year_or_date_at(toks, i + n)
    return (op, n, kind) if kind else None


# The verbs that say a date or year field in words (oxjob #1555, Jason 2026-10-09):
# verb -> {kind of value -> the field word it reads}
PHRASE_VERBS = {"published": {"year": "year", "date": "date"},
                "added": {"date": "created date"},
                "updated": {"date": "updated date"}}
# field word -> (verb, kind): "year" -> ("published", "year"), "created date" -> ("added", "date")
PHRASE_OF_WORD = {w: (verb, kind) for verb, kinds in PHRASE_VERBS.items() for kind, w in kinds.items()}


def next_day(date: str) -> Optional[str]:
    """`2021-06-01` -> `2021-06-02` (`2021-12-31` -> `2022-01-01`); None if not a date."""
    try:
        return (datetime.date.fromisoformat(date) + datetime.timedelta(days=1)).isoformat()
    except ValueError:
        return None


def _after_a_date_error(lead: str, toks: List[Tok], i: int, pos):
    """`after 2021-06-01` (the date at token i) is ambiguous for a date (Jason 2026-10-09:
    does it start at midnight June 1 or June 2?): a loud error naming both readings."""
    date = _value_tok_at(toks, i).val
    nxt = next_day(date) or "the next day"
    return oql_error("OQL_AMBIGUOUS_DATE",
                     f'"after {date}" is ambiguous for a date: it may or may not include {date}',
                     f'write "{lead} since {nxt}" to start the next day, or "{lead} since {date}" '
                     f'to include it', pos)


def match_published(toks: List[Tok], i: int):
    """`published since 2020`, `added since 2025-01-01` and their family at token i ->
    (op, words before the value, the field word) or None. op: a comparison, "is"
    (`published in 2023`), "range" (`published from 2015 through 2024`, `published
    between 2015 and 2024`)."""
    verb = _word_at(toks, i)
    if verb not in PHRASE_VERBS:
        return None
    wo = _match_word_op(toks, i + 1)
    if wo is not None:
        word = PHRASE_VERBS[verb].get(wo[2])
        return (wo[0], wo[1] + 1, word) if word else None
    w1 = _word_at(toks, i + 1)
    if w1 == "on" and _word_at(toks, i + 2) == "or" and _word_at(toks, i + 3) in ("after", "before"):
        op, n = (">=" if _word_at(toks, i + 3) == "after" else "<="), 4
    elif w1 == "on":
        op, n = "is", 2                   # `published on 2021-06-01`
    elif w1 == "in":
        op, n = "is", 2
    elif w1 in ("from", "between"):
        op, n = "range", 2
    else:
        return None
    kind = _year_or_date_at(toks, i + n)
    if kind is None and op == "is" and i + n < len(toks) and toks[i + n].kind == "LP":
        kind = "year"                     # `published in (not 2020)`
    word = PHRASE_VERBS[verb].get(kind) if kind else None
    return (op, n, word) if word else None


def match_operator(toks: List[Tok], i: int) -> Optional[Tuple[str, int, bool]]:
    """Greedy operator match at ``toks[i]``.

    Returns ``(op, n_tokens, complete)`` or ``None`` if the token can't begin an
    operator. For every ``complete=True`` result, ``n_tokens``/``op`` are exactly what
    the fail-fast parser consumes/returns. ``complete=False`` means a multi-word
    operator is still being typed (e.g. ``is similar`` without ``to``) — the editor
    treats that as "keep typing"; the parser falls back to the shorter complete
    operator (``is``) or raises.

    NOTE: the old value-list openers ``is any of`` / ``is in`` / their negations are
    GONE — value lists use the parenthesized ``is (a or b)`` / ``is (a and b)`` form,
    parsed inside the value/search body, not via a special operator. ``is [not] in
    collection`` (the live Collections operator) is unrelated and preserved below.
    """
    if i >= len(toks):
        return None
    t = toks[i]
    if t.kind == "OP":  # > >= < <=
        return t.val, 1, True
    if t.kind != "WORD":
        return None

    def w(k: int) -> Optional[str]:
        tk = toks[i + k] if i + k < len(toks) else None
        return tk.val.lower() if tk and tk.kind == "WORD" else None

    w0 = w(0)
    wo = _match_word_op(toks, i)          # `year since 2020` (oxjob #1555)
    if wo is not None:
        return wo[0], wo[1], True
    nw = _number_word_op(toks, i)         # `h-index is above 30` (oxjob #1555)
    if nw is not None:
        return nw[0], nw[1], True
    if w0 == "has":
        return "has", 1, True
    if w0 in ("=", "=="):
        return "is", 1, True                           # input synonym (oxjob #1530)
    if w0 == "is":
        if w(1) == "similar":
            if w(2) == "to":
                return "similar", 3, True
            return "similar", 2, False                # `is similar` — still typing
        if w(1) == "not":
            # `is not in collection` (the live Collections operator) — the bare
            # `is not in` list form was removed; `in` then falls through as a value.
            if w(2) == "in" and w(3) == "collection":
                return "nincoll", 4, True
            return "isnot", 2, True                    # `is not` (scalar)
        if w(1) == "in" and w(2) == "collection":
            return "incoll", 3, True                   # `is in collection`
        return "is", 1, True
    if w0 in ("does", "doesn't", "doesnt"):
        j = 1 if w(1) == "not" else 0
        if w(1 + j) == "have":
            return "nhas", 2 + j, True
        return "nhas", 1 + j, False                    # `does not` — typing
    return None


# ---------------------------------------------------------------------------
# Row-subject verb-phrase leaves (oxjob #557).
# A grammar CATEGORY, not a one-off: the subject is the queried row itself —
# the pronoun `it` — and a verb phrase names a relation column; the value is
# the usual parenthesized group. Canonical renders (contraction included):
#     it cites (W…)          -> referenced_works   (this work cites W)
#     it's cited by (W…)     -> cited_by           (this work is cited by W)
#     it's related to (W…)   -> related_to
# Negation is VALUE-LEVEL ONLY (charter decision 23): `it cites (not W…)` —
# there is no `doesn't cite`/`isn't cited by` verb form; leaves stay
# affirmative. Input is forgiving: `it is cited by`, `its cited by` (dropped
# apostrophe), and the legacy field-word forms (`cites is`, `references is`,
# `cited by is`, `related to is`) all still parse; everything converges on the
# canonical renders above. Existing cousin: `work is in collection (col_…)` —
# a noun-subject predicate; migrating it to `it's in collection (…)` is a
# separate decision (EXPLORE.md decision 2), deliberately not bundled here.
# ---------------------------------------------------------------------------
_ROW_SUBJECT_PRONOUNS = ("it", "it's", "its")

# (verb-phrase words, column, needs_copula): after bare `it` the copula is a
# separate token (`it is cited by`); `it's`/`its` embed it. `cites` never
# takes one (`it's cites` is rejected).
_ROW_SUBJECT_VERBS = (
    (("cites",), "referenced_works", False),
    (("cited", "by"), "cited_by", True),
    (("related", "to"), "related_to", True),
)

# column -> (subject seg, verb/operator seg, bare chip word). The first two
# concatenate (+ the parenthesized value group) to the canonical clause text;
# the bare word is the GUI-chip label carried in ClauseMeta.column_display_name.
_ROW_SUBJECT_RENDER = {
    "referenced_works": ("it", " cites ", "cites"),
    "cited_by": ("it's", " cited by ", "cited by"),
    "related_to": ("it's", " related to ", "related to"),
}
# the same verbs negated (subject, verb), read back by `match_negated_relation`
_ROW_SUBJECT_NEGATED = {
    "referenced_works": ("it", " doesn't cite "),
    "cited_by": ("it", " isn't cited by "),
    "related_to": ("it", " isn't related to "),
}


def match_negated_relation(toks: List[Tok], i: int) -> Optional[Tuple[str, int]]:
    """`it doesn't cite`, `it does not cite`, `it isn't cited by`, `it's not cited
    by`, `it is not cited by` (and `related to`): (column, n_tokens), or None
    (oxjob #1535: negation goes on the verb)."""
    def w(k: int) -> Optional[str]:
        tk = toks[i + k] if i + k < len(toks) else None
        return (tk.val.lower().replace("’", "'")
                if tk is not None and tk.kind == "WORD" else None)
    contracted = w(0) == "it's" or w(0) == "its"
    if w(0) != "it" and not contracted:
        return None
    if w(0) == "it" and (w(1) == "doesn't" or w(1) == "doesnt") and w(2) == "cite":
        return "referenced_works", 3
    if w(0) == "it" and w(1) == "does" and w(2) == "not" and w(3) == "cite":
        return "referenced_works", 4
    j = None
    if w(0) == "it" and (w(1) == "isn't" or w(1) == "isnt"):
        j = 2
    elif contracted and w(1) == "not":
        j = 2
    elif w(0) == "it" and w(1) == "is" and w(2) == "not":
        j = 3
    if j is None:
        return None
    if w(j) == "cited" and w(j + 1) == "by":
        return "cited_by", j + 2
    if w(j) == "related" and w(j + 1) == "to":
        return "related_to", j + 2
    return None


def match_row_subject(toks: List[Tok], i: int
                      ) -> Optional[Tuple[Optional[str], int, bool]]:
    """Greedy row-subject verb-phrase match at ``toks[i]`` (oxjob #557).

    Returns ``(column, n_tokens, complete)``, or ``None`` when ``toks[i]`` is
    not a row-subject pronoun at all. ``complete=False`` means the pronoun is
    there but the verb phrase is absent or partial (still being typed): the
    editor offers verb-phrase completions (CTX_VERB); the strict parser raises
    OQL_BAD_VERB_PHRASE. Mirrors ``match_operator``'s contract so the parser,
    the clause-boundary heuristics, and the editor share ONE matcher.
    """
    t = toks[i] if i < len(toks) else None
    if t is None or t.kind != "WORD":
        return None
    # normalize the curly apostrophe (U+2019) — macOS/iOS smart punctuation
    # auto-curls `it's` on retype, and the canonical render contains one
    subj = t.val.lower().replace("’", "'")
    if subj not in _ROW_SUBJECT_PRONOUNS:
        return None

    def w(k: int) -> Optional[str]:
        tk = toks[i + k] if i + k < len(toks) else None
        return tk.val.lower() if tk is not None and tk.kind == "WORD" else None

    has_copula = subj in ("it's", "its")
    j = 1
    if not has_copula and w(1) == "is":
        j = 2                       # `it is cited by` — copula as its own token
        has_copula = True
    for words, column, needs_copula in _ROW_SUBJECT_VERBS:
        if needs_copula != has_copula:
            continue
        k = 0
        while k < len(words) and w(j + k) == words[k]:
            k += 1
        if k == len(words):
            return column, j + k, True
    return None, j, False           # pronoun seen, verb phrase absent/partial


# ---------------------------------------------------------------------------
# Editor-context grammar-state categories (oxjob #363, charter decision 15).
# These are the canonical strings the dual-mode parser reports at a cursor; the
# editor presentation layer (`oql_context.py`) re-exports them and maps them to
# suggestion lists. Defined HERE so the parser is the single source of grammar truth.
# ---------------------------------------------------------------------------
CTX_ENTITY = "entity"
CTX_FIELD = "field"
CTX_OPERATOR = "operator"
CTX_VERB = "verb-phrase"   # after the row-subject pronoun `it`/`it's` (oxjob #557)
CTX_VALUE = "value"
CTX_CONNECTIVE = "connective"
CTX_DIRECTIVE = "directive-keyword"
CTX_END = "annotation-or-end"
CTX_NONE = "none"


class _CtxFound(Exception):
    """Internal control-flow signal (context mode only): the parser reached the
    cursor (end of the truncated prefix) at an expect-point and recorded what the
    grammar wants there. Never raised in strict mode, never escapes the engine."""


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------
class _Parser:
    def __init__(self, toks: List[Tok]):
        self.toks = _english_proximity(_lucene_slop(toks))
        self.i = 0
        # --- dual-mode (editor-context) state (oxjob #363, decision 15) ---
        # `_ctx_mode` is False for all production parsing, so every `_want(...)`
        # call and every `if self._ctx_mode` branch below is an inert no-op on the
        # strict path — strict behavior is byte-identical (locked by tests/oql).
        self._ctx_mode = False
        self._ctx = None          # (category, payload) recorded at the cursor
        self._entity = None       # resolved get_rows entity (for the context reply)
        self._cur_fld = None      # field of the clause currently being parsed
        self._cur_search_word = None  # the word the user TYPED for the current
                                      # search field (may be an alias of the
                                      # canonical word) — used by #800 wildcard
                                      # errors so they name what the user wrote
        self._in_list = False     # are we inside a parenthesized value list?
        self._directive = None    # "group" when inside a directive
        self._in_condition_list = False   # a comma ends a condition (`into (A, B)`)
        self._compare_mode = False        # inside `compare A versus B` (oxjob #1555)
        self._thing_head = False          # in `get authors where ... who published` (#1555)
        self._summary_scope = None        # `summarize each author` (#1555)
        self._compare_prev = None         # (field, Field, op) a bare value reuses
        self._labels = []         # (column, ID, name as typed) for `Name [ID]` values
                                  # (oxjob #1555): advice only, never meaning
        # --- editor sectioned-menu bookkeeping (oxjob #357, ctx-mode only) ---
        # Spans of the most-recent TOP-LEVEL operand, recorded as token indices so the
        # post-connective FIELD context can describe the "sibling" clause (the one the
        # cursor sits after) for the editor's "add another value" auto-paren rewrite.
        # Pure bookkeeping — assigned on every parse but only READ in context mode.
        self._last_operand_span = None    # (start_tok_i, end_tok_i) of the last operand
        self._last_operand_simple = False  # was it a bare `field op value` clause?
        self._last_value_start_i = None   # token index where that clause's value began
        # --- dual-mode (editor-recover) state (oxjob #363, decision 15) ---
        # `_recover_mode` is the second, INDEPENDENT dual mode (never on at the same
        # time as `_ctx_mode`). False for all production parsing, so the recover
        # branches below are inert no-ops on the strict path — strict behavior is
        # byte-identical (locked by tests/oql). When True (the editor `/validate`
        # path via `parse_collecting`), a clause-level `OQLError` is recorded into
        # `_diagnostics` and the parser SYNCHRONIZES to the next safe boundary and
        # keeps going, so the editor can squiggle the WHOLE doc instead of just the
        # first error.
        self._recover_mode = False
        self._diagnostics: List[OQLError] = []
        # Inside a split's `where` (a group filter, oxjob #1530): the measured
        # entity, the group's entity and the split. None everywhere else.
        self._group_ctx = None

    # -- editor-context hook (no-op in strict mode) --
    def _want(self, category, **payload):
        """Record "the grammar expects <category> here" when the cursor (= end of
        the truncated prefix) sits at this expect-point. No-op unless we're in
        context mode AND out of tokens AND nothing deeper already claimed the spot
        (innermost wins). Raises `_CtxFound` to unwind straight to
        `parse_for_context`. On the strict path this returns immediately."""
        if self._ctx_mode and self._ctx is None and self.peek() is None:
            self._ctx = (category, dict(payload))
            raise _CtxFound()

    # -- token helpers --
    def peek(self, k=0) -> Optional[Tok]:
        j = self.i + k
        return self.toks[j] if j < len(self.toks) else None

    def next(self) -> Tok:
        t = self.toks[self.i]
        self.i += 1
        return t

    def at_end(self) -> bool:
        # ANNOT tokens are inert trivia — skip them when checking for end.
        self._skip_annot()
        return self.i >= len(self.toks)

    def _skip_annot(self):
        while self.i < len(self.toks) and self.toks[self.i].kind == "ANNOT":
            if _is_link_text(self.toks, self.i):
                break           # `[name](ID)`: a value, not a trivia annotation
            self.i += 1

    def word_is(self, *words, k=0) -> bool:
        t = self.peek(k)
        return bool(t and t.kind == "WORD" and t.val.lower() in {w.lower() for w in words})

    def _after_semi(self) -> bool:
        """The last non-annotation token before the cursor is a `;`."""
        j = self.i - 1
        while j >= 0 and self.toks[j].kind == "ANNOT":
            j -= 1
        return j >= 0 and self.toks[j].kind == "SEMI"

    # -- entry --
    def parse(self) -> OQO:
        self._skip_annot()
        # The pipeline language starts with a verb (oxjob #1530): `get works where
        # ...`. The bare-entity start stays accepted forever.
        start_each = False
        if self.word_is("get"):
            self.next()
            self._skip_annot()
            # `get each institution in (...)`: one result per thing (oxjob #1535)
            if self.word_is("each") and not self._ctx_mode:
                self.next()
                start_each = True
        if start_each:
            entity = self._parse_each_start_noun()
        else:
            entity = self._parse_entity()
        self._entity = start_entity = entity
        # Optional corpus selector parenthetical right after the entity (#481),
        # e.g. `works (all corpora) where ...`. Default "core" when absent.
        corpus = self._parse_corpus_opt()
        filters: List[FilterType] = []
        group_by: List[GroupBy] = []
        calculate: List[Measure] = []
        compare_measures = False   # the measures came with the comparison's `using`
        walks: List[Walk] = []
        sample = None
        seed = None
        self._skip_annot()
        if (not start_each and entity in THING_COLUMNS and not self._ctx_mode
                and self._thing_first_ahead()):
            # `get authors at [UBC](I141945490) since 2022 who published works where ...`
            # (oxjob #1555): a split of works by the thing, the thing's own record first
            group_by.append(self._parse_thing_head(entity))
            entity = self._entity = "works"
            self._skip_annot()
        elif not start_each and not self._ctx_mode and self._place_ahead(entity):
            # `get authors in [Brazil](BR) since 2022 where it has an ORCID` (#1494's log,
            # oxjob #1555): a list of the things by their own record
            while self._place_ahead(entity):
                filters.append(self._parse_place_phrase(entity))
                self._skip_annot()
        if (start_each or entity == "works") and self.word_is("in") \
                and (set_at := self._set_words(1)) is not None \
                and (start_each or not self._link_to_other_kind(set_at)):
            # `get works in (col_mylist)` too: a saved list of works (Haiku's cow path)
            # `get each institution in (MIT, Stanford)`: the start's own ids; one
            # reads `in [MIT](I63966007)`, a collection `in [Our lab](col_x)` (#1555)
            self.i += set_at
            filters.append(self._parse_in_set("openalex id", _BY_COLUMN["ids.openalex"], False))
            self._skip_annot()
        # After a complete entity with nothing typed yet, the cursor sits in the
        # "where / sort by / group by / sample / end" slot.
        self._want(CTX_DIRECTIVE)
        if self.word_is("where"):
            self.next()
            cond = self._parse_expr(top=True)
            # Top-level filter_rows is an implicit AND -> flatten the AND tree
            # transitively (the canonicalizer does not merge AND-branches that
            # sit as top-level filter_rows elements, so we produce the flat form).
            if isinstance(cond, BranchFilter) and cond.join == "and" and not cond.is_negated:
                filters = filters + _flatten_and(cond)
            else:
                filters = filters + [cond]
        if start_each and entity == "works":
            raise oql_error("OQL_EACH_WORK",
                            "a query about works starts with `get works where ...`",
                            "drop `each`: get works where ...", None)
        # what the query holds as its steps run (oxjob #1535): walks change it
        cur, cur_each = entity, start_each
        # directives (classic) and steps (the pipeline language, oxjob #1530)
        while True:
            self._skip_annot()
            t = self.peek()
            if t is None:
                break
            if t.kind == "SEMI":
                self.next()
                continue
            bare_verb = (t.kind == "WORD" and t.val.lower() in _BARE_STEP_VERBS
                         and self._after_semi())
            if bare_verb or t.kind == "WORD" and (t.val.lower() == "then" or (
                    t.val.lower() in _STEP_OPENERS and self._after_semi())):
                # `; then <step>` (the `;` is optional on input before `then`);
                # `first`, `next`, `finally`, `lastly` open a step after a `;`, and
                # a comma after the opener is optional (oxjob #1555: the echo reads
                # `; first, ...; then, ...; finally, ...`); `summarize` and `compare`
                # need no opener after a `;`
                if not bare_verb:
                    self.next()
                if self.peek() is not None and self.peek().kind == "COMMA":
                    self.next()
                self._skip_annot()
                if calculate:
                    nt = self.peek()
                    if compare_measures:
                        raise self._after_compare_measures(nt or t)
                    raise oql_error("OQL_STEP_AFTER_SUMMARY",
                                    "the summary must be the last step",
                                    "move `summarize using ...` to the end of the query",
                                    nt.pos if nt else t.pos)
                if (self.word_is("get") and cur == "works" and not group_by
                        and self.word_is("works", k=1) and self.word_is("where", k=2)):
                    # `then get works where B` on works narrows them: accepted and
                    # folded into the step that made them (#1512 open question 7:
                    # the canonical form merges them), the start's conditions or the
                    # walk back's `where`
                    self.i += 3
                    cond = self._parse_expr(top=True)
                    extra = (_flatten_and(cond) if isinstance(cond, BranchFilter)
                             and cond.join == "and" and not cond.is_negated else [cond])
                    if walks and walks[-1].to is not None:
                        prev = walks[-1].where
                        parts = ((_flatten_and(prev) if isinstance(prev, BranchFilter)
                                  and prev.join == "and" else [prev]) if prev else [])
                        merged = parts + extra
                        walks[-1] = replace(walks[-1], where=merged[0] if len(merged) == 1
                                            else BranchFilter("and", merged))
                    else:
                        filters = filters + extra
                    continue
                if self.word_is("get"):
                    # a walk (oxjob #1535): the current things change
                    self._walk_start = (entity, corpus, filters) if not walks else None
                    w = self._parse_walk(cur, cur_each, walks, group_by)
                    walks.append(w)
                    if w.to is not None:
                        cur = w.to
                    else:
                        from query_translation.walks import entity_for_link
                        cur, cur_each = entity_for_link(w.column_id), w.each
                    self._entity = cur
                    continue
                # after a walk to authors, sources ... a split needs their works first; a
                # query that starts from them splits them as it always has (the classic
                # `institutions where ... group by type`, echoed `then, group those
                # institutions by institution type`; #1555 regression fix)
                if cur != "works" and (self.word_is("compare") or (walks and self.word_is("group"))):
                    from query_translation.walks import plural, possessive
                    raise oql_error(
                        "OQL_SPLIT_NEEDS_WORKS",
                        f"this query holds {plural(cur)} now, and splits divide works",
                        f"walk back to their works first: then get all "
                        f"{possessive(cur, cur_each)} works; then group those works by ...",
                        t.pos)
                each_thing = self._summarize_each_thing()
                if (each_thing and not group_by and not walks and cur == "works"):
                    # `get works where ...; then, summarize each topic using count`: one row
                    # per topic, the thing-first split (#1494's log, oxjob #1555)
                    group_by.append(GroupBy(column_id=THING_COLUMNS[each_thing]))
                elif (self.word_is("summarize") and len(walks) == 1 and walks[0].to is None
                        and (walks[0].each or each_thing == _walk_entity(walks[0]))
                        and not group_by
                        and walks[0].column_id in THING_BY_COLUMN):
                    # `get each author of those works where ...; then, summarize using count`
                    # (#1494's cow path, oxjob #1555): one row per author over those works,
                    # which is the thing-first split
                    w = walks.pop()
                    group_by.append(GroupBy(column_id=w.column_id, where=w.where))
                    cur, cur_each = "works", False
                    self._entity = "works"
                kind, val = self._parse_step(cur, len(group_by), group_by)
                if kind == "compare":
                    gbs, measures = val
                    if group_by:
                        raise oql_error(
                            "OQL_COMPARE_AFTER_SPLIT",
                            "a comparison comes before any other split",
                            "put the comparison first and add the split as a "
                            "breakdown: compare A versus B by year", t.pos)
                    group_by = group_by + gbs
                    if len(group_by) > MAX_SPLITS:
                        raise oql_error(
                            "OQL_TOO_MANY_SPLITS",
                            f"a query can split its {_plural_noun(entity)} at most "
                            f"{MAX_SPLITS} times; this comparison and its breakdowns "
                            f"make {len(group_by)}",
                            "drop a breakdown", t.pos)
                    if measures:
                        calculate, compare_measures = measures, True
                    continue
                if kind == "split":
                    group_by.append(val)
                    group_by.extend(getattr(self, "_more_splits", []))
                    self._more_splits = []
                    if len(group_by) > MAX_SPLITS:
                        raise oql_error(
                            "OQL_TOO_MANY_SPLITS",
                            f"a query can split its {_plural_noun(entity)} at most "
                            f"{MAX_SPLITS} times; this one splits {len(group_by)} times",
                            "drop a split, or run one query per value of the outer split",
                            t.pos)
                elif kind == "calculate":
                    calculate = val
                    scope, self._summary_scope = self._summary_scope, None
                    if self._check_summary_scope(scope, cur, cur_each, group_by, walks,
                                                 start_entity, start_each) == "walk":
                        # `summarize all those authors using ...` after a thing-first
                        # start: the combined set of authors (a walk), not one row each
                        g0 = group_by.pop(0)
                        walks.append(Walk(column_id=g0.column_id, each=False, where=g0.where))
                        cur = THING_BY_COLUMN[g0.column_id]
                        self._entity = cur
                else:  # sample
                    if walks:
                        raise oql_error("OQL_SAMPLE_AFTER_WALK",
                                        "sample the starting works, before any walk",
                                        "move `sample (...)` to right after the first step",
                                        t.pos)
                    sample, seed = val
                continue
            if calculate:
                if compare_measures:
                    raise self._after_compare_measures(t)
                raise oql_error("OQL_STEP_AFTER_SUMMARY",
                                "the summary must be the last step",
                                "move `summarize using ...` to the end of the query", t.pos)
            if t.kind == "WORD" and t.val.lower() == "group" and self.word_is("by", k=1):
                self.i += 2
                group_by = group_by + self._parse_group_by()
                if len(group_by) > MAX_SPLITS:
                    raise oql_error(
                        "OQL_TOO_MANY_SPLITS",
                        f"a query can split its {_plural_noun(entity)} at most "
                        f"{MAX_SPLITS} times; this one splits {len(group_by)} times",
                        "drop a split, or run one query per value of the outer split",
                        t.pos)
            elif t.kind == "WORD" and t.val.lower() == "sample":
                self.next()
                sample, seed = self._parse_sample()
            else:
                if self._ctx_mode:
                    # trailing junk after a complete query: offer directives / end
                    self._ctx = (CTX_END, {})
                    raise _CtxFound()
                raise oql_error("OQL_TRAILING_TOKENS",
                               f'unexpected text near "{t.val}" (position {t.pos})',
                               None, t.pos)   # the registry's fix: the sentence shapes
        # Collapse alias spellings to one canonical identity at the parse boundary
        # (#455) — covers leaf and group uniformly, so the leaf path's entity-resolve
        # and the (previously un-canonicalized) group path both emit the canonical
        # column_id. Idempotent; downstream sees one spelling.
        return canonicalize_oqo_column_ids(
            OQO(get_rows=entity, corpus=corpus, filter_rows=filters,
                group_by=group_by, sample=sample, seed=seed, calculate=calculate,
                walks=walks, each=start_each))

    # -- editor-context entry (dual mode; oxjob #363, decision 15) --
    def parse_for_context(self) -> dict:
        """Run the SAME grammar over a prefix in context mode and report what the
        grammar expects at the cursor (= end of the tokens). Returns
        ``{"category", "entity", **payload}``. Never raises: a `_CtxFound` carries
        the recorded expectation; a real OQLError in the prefix degrades to the
        best expectation recorded so far, else END/NONE. This is what lets the
        editor's `oql_context` retire its parallel grammar-state walker."""
        self._ctx_mode = True
        try:
            self.parse()
            # Parsed a complete query with no pending expectation: the cursor is
            # past a finished query — offer directives / end.
            return {"category": CTX_END, "entity": self._entity}
        except _CtxFound:
            cat, payload = self._ctx
            return {"category": cat, "entity": self._entity, **payload}
        except OQLError:
            # A genuine error sits before the cursor. Prefer any expectation we
            # already recorded; otherwise we can't classify (suppressed).
            if self._ctx is not None:
                cat, payload = self._ctx
                return {"category": cat, "entity": self._entity, **payload}
            return {"category": CTX_NONE, "entity": self._entity}

    # -- editor-recover entry (dual mode; oxjob #363, decision 15) --
    def parse_collecting(self) -> Tuple[Optional[OQO], List[OQLError]]:
        """Run the SAME grammar over the full input collecting ALL clause-level
        diagnostics instead of failing on the first. Returns
        ``(oqo_or_None, diagnostics)``.

        Recovery happens at two boundaries (charter decision 15): each
        ``_operand()`` and each value-list element catches its ``OQLError``, records
        it, and synchronizes to the next safe boundary so parsing of the rest of the
        query resumes. An error OUTSIDE a recoverable boundary (entity, a directive,
        trailing tokens, an unbalanced paren at the top level) is recorded as the
        terminal diagnostic. The returned OQO is best-effort (it may contain recovery
        placeholders) and is meant only for the caller to know whether the parse was
        clean — when ``diagnostics`` is non-empty the editor uses the diagnostics, not
        the OQO. Strict ``parse()`` never enters this mode."""
        self._recover_mode = True
        oqo = None
        try:
            oqo = self.parse()
        except OQLError as e:
            self._diagnostics.append(e)
        return oqo, list(self._diagnostics)

    def _recovery_placeholder(self) -> LeafFilter:
        """A throwaway leaf inserted where a clause failed to parse, so the enclosing
        expression keeps a valid shape during recovery. Never reaches execution: the
        editor surfaces diagnostics, not this OQO."""
        return LeafFilter(column_id="__recovery_error__", value=None, operator="is")

    def _operand(self) -> FilterType:
        """Parse one operand. In recover mode an ``OQLError`` is recorded and we
        synchronize to the next clause boundary, returning a placeholder so the
        enclosing ``_parse_expr`` keeps its shape; strict mode just delegates (the
        recover branch is dead code on the strict path)."""
        if not self._recover_mode:
            return self._parse_operand()
        start_i = self.i
        try:
            return self._parse_operand()
        except OQLError as e:
            self._diagnostics.append(e)
            self._synchronize()
            if self.i == start_i and self.peek() is not None:
                self.next()  # guarantee forward progress -> no infinite loop
            return self._recovery_placeholder()

    def _operand_tracked(self) -> FilterType:
        """`_operand()` wrapped to record the operand's token span + whether it was a
        bare `field op value` clause (vs a `(...)` group / `not …`) — bookkeeping the
        post-connective sectioned-menu context reads (oxjob #357). Reset-then-parse so
        a non-simple operand can't leave a stale `_last_value_start_i` behind."""
        start_i = self.i
        self._last_operand_simple = False
        self._last_value_start_i = None
        out = self._operand()
        self._last_operand_span = (start_i, self.i)
        return out

    def _synchronize(self):
        """Recovery: advance to the next safe boundary so clause parsing can resume
        after an error — a top-level connective (and/or), a directive keyword
        (sort/group/sample), the start of a new field clause (so an
        adjacency-after-error still gets reported, not swallowed), a closing paren, a
        semicolon, or end. Parens are depth-tracked so a half-parsed group doesn't let
        recovery escape it. Forward progress at the error site is guaranteed by the
        caller (`_operand` force-advances when synchronize consumes nothing AND the
        operand consumed nothing), so a clause-start sitting right at the cursor is
        safe to stop on."""
        depth = 0
        while True:
            t = self.peek()
            if t is None:
                return
            if t.kind == "LP":
                depth += 1
                self.next()
                continue
            if t.kind == "RP":
                if depth == 0:
                    return  # let the enclosing group's _expect_rp consume it
                depth -= 1
                self.next()
                continue
            if depth == 0:
                if t.kind == "SEMI":
                    return
                if t.kind == "WORD" and t.val.lower() in _CONNECTIVES:
                    return
                if t.kind == "WORD" and t.val.lower() in ("group", "sample", "then"):
                    return
                # A new field clause begins here (e.g. `... year is abc title is x`):
                # stop so the connective loop reports the missing AND/OR rather than
                # swallowing the clause.
                if self._starts_new_clause(0):
                    return
            self.next()

    def _parse_entity(self) -> str:
        # Greedy longest match against ENTITY_TYPES (handles "source types").
        self._want(CTX_ENTITY)
        t = self.peek()
        if t is None or t.kind != "WORD":
            raise oql_error("OQL_MISSING_ENTITY",
                           "a query must start with an entity type",
                           'e.g. "works where ..."', t.pos if t else None)
        # try two-word then one-word
        two = None
        if self.peek(1) and self.peek(1).kind == "WORD":
            two = f"{t.val} {self.peek(1).val}".lower()
        if two and entity_named(two):
            self.i += 2
            return two.replace(" ", "-")
        one = t.val.lower()
        if entity_named(one):
            self.next()
            return one
        if self._ctx_mode:
            # a leading word that isn't (yet) a known entity is still the entity slot
            self._ctx = (CTX_ENTITY, {})
            raise _CtxFound()
        raise oql_error("OQL_UNKNOWN_ENTITY",
                       f'unknown entity type "{t.val}"',
                       # every statement starts with `get` (oxjob #1555, 2026-10-20); the hint
                       # shows the three shapes, so any bad first word gets the way back in
                       "write `get works ...`, `get authors ...` (or institutions, sources, ...), or a "
                       "table: `get the count of works about kelp by country`", t.pos)

    def _parse_corpus_opt(self) -> str:
        """Optional corpus selector parenthetical immediately after the entity
        (#481): `(core corpus)` / `(core)` / `(all corpora)` / `(all)` /
        `(expansion corpus)` / `(expansion)` / `(xpac)` / `(xpac corpus)`.

        Returns the canonical corpus value ("core" when no parenthetical). A `(`
        at this position is unambiguous — nothing else is valid between the
        entity and `where`."""
        self._skip_annot()
        t = self.peek()
        if t is None or t.kind != "LP":
            return "core"
        open_pos = t.pos
        self.next()  # consume "("
        words: List[str] = []
        while True:
            self._skip_annot()
            tk = self.peek()
            if tk is None:
                raise oql_error("OQL_BAD_CORPUS",
                               "the corpus parenthetical was opened but never closed",
                               "e.g. works (all corpora) where ...", open_pos)
            if tk.kind == "RP":
                self.next()
                break
            if tk.kind != "WORD":
                raise oql_error("OQL_BAD_CORPUS",
                               f'unexpected "{tk.val}" inside the corpus parenthetical',
                               "e.g. works (all corpora) where ...", tk.pos)
            words.append(tk.val)
            self.next()
        phrase = " ".join(words)
        corpus = normalize_corpus(phrase)
        if corpus is None:
            raise oql_error("OQL_BAD_CORPUS",
                           f'"({phrase})" is not a corpus',
                           "use (core corpus), (expansion corpus), or (all corpora)",
                           open_pos)
        return corpus

    # -- boolean expression; mixed and/or resolved by precedence (AND > OR) --
    def _parse_expr(self, top=False) -> FilterType:
        operands = [self._operand_tracked()]
        conns: List[str] = []
        while True:
            self._skip_annot()
            # A complete operand with the cursor right after it: the slot wants a
            # connective (and / or) — or a directive / closing paren / end.
            self._want(CTX_CONNECTIVE)
            t = self.peek()
            if t is None or t.kind in ("RP", "SEMI"):
                break
            if self._compare_mode and t.kind == "WORD" and t.val.lower() in _COMPARE_STOPS:
                break   # `versus`, `by`, `on`, `using` end a compared item
            if self._thing_head and self._at_thing_verb():
                break   # `get authors where h-index is above 20 who published works ...`
            if t.kind == "WORD" and t.val.lower() in _CONNECTIVES and self.word_is("by", k=1):
                break   # `... and by year`: the next split, not a condition
            if t.kind == "WORD" and t.val.lower() == "not":
                # NOT at a connective position means "a NOT b" with no AND/OR.
                if self._recover_mode:
                    self._diagnostics.append(self._adjacency_err(t))
                    operands.append(self._operand_tracked())  # recover: implicit AND
                    continue
                self._adjacency_error(t)
            if t.kind == "WORD" and t.val.lower() in _CONNECTIVES:
                conn = t.val.lower()
                conns.append(conn)
                # Snapshot the sibling clause (the operand the cursor sits after)
                # BEFORE we consume the connective + parse the next operand, so the
                # post-connective FIELD context can describe it for the editor's
                # "add another value" auto-paren rewrite (oxjob #357).
                sib_span, sib_simple = self._last_operand_span, self._last_operand_simple
                sib_fld, sib_val_start = self._cur_fld, self._last_value_start_i
                self.next()
                # cursor right after the connective (empty slot) -> sectioned-menu
                # FIELD context carrying the sibling clause (no-op unless ctx_mode +
                # out of tokens; strict path untouched).
                self._want(CTX_FIELD, after_connective=conn, sibling_fld=sib_fld,
                           sibling_simple=sib_simple, sibling_clause_span=sib_span,
                           sibling_value_start=sib_val_start)
                operands.append(self._operand_tracked())
                continue
            # directive keywords end the where-expression
            if t.kind == "WORD" and t.val.lower() in ("group", "sample", "then"):
                break
            # a comma ends one condition in `into (A, B)` (oxjob #1555)
            if t.kind == "COMMA" and self._in_condition_list:
                break
            # anything else with no connective = implicit adjacency
            if self._recover_mode:
                self._diagnostics.append(self._adjacency_err(t))
                operands.append(self._operand_tracked())  # recover: implicit AND
                continue
            self._adjacency_error(t)
        # Mixed and/or at one level is NOT an error — it's resolved by the standard
        # precedence AND > OR (WoS/Scopus/boolean-algebra convention). The canonical
        # render re-parenthesizes the grouping so it's never implicit on the page.
        return _precedence_tree(operands, conns)

    def _adjacency_error(self, t: Tok):
        raise self._adjacency_err(t)

    def _adjacency_err(self, t: Tok) -> OQLError:
        return oql_error("OQL_IMPLICIT_ADJACENCY",
                        f'two conditions with no AND/OR between them (near "{t.val}")',
                        'insert an explicit AND or OR', t.pos)

    def _consume_not(self, t: Tok):
        """Consume a bare `not` prefix keyword (charter decision 23). `not` is a
        prefix operator that negates the single value-node / operand that follows
        it — no parentheses required (`not FR`, `not dog`, `not col_x`). A
        `not (a or b)` still works: the following `(...)` parses as the operand
        and the canonicalizer pushes negation down to the leaves (NNF). Precedence
        is the SR/PubMed convention — `not` binds the next operand only, so
        `not a or b` = `(not a) or b`. Leaves the cursor right after `not` so the
        caller's normal operand/group/scalar parse handles the argument."""
        self.next()  # consume 'not'
        self._skip_annot()

    def _parse_operand(self) -> FilterType:
        self._skip_annot()
        # An empty operand slot (start of conditions, or just after "(" / a
        # connective) expects a field clause.
        self._want(CTX_FIELD)
        t = self.peek()
        if t is None:
            raise oql_error("OQL_EMPTY", "expected a condition", "")
        if t.kind == "WORD" and t.val.lower() == "not":
            self._consume_not(t)              # bare prefix `not` (decision 23)
            inner = self._parse_operand()     # negate the next operand (clause/group)
            if isinstance(inner, LeafFilter) and isinstance(inner.value, bool) \
                    and inner.operator == "is" and not inner.is_negated:
                # `not has DOI` is `has DOI is false`, the way `is not true` folds
                return LeafFilter(inner.column_id, not inner.value, "is")
            self._last_operand_simple = False  # negated -> not a plain clause (#357)
            return _negate(inner)
        if t.kind == "LP" and self._compare_mode and self._compare_prev is not None \
                and self._compare_prev[1].kind == "search" \
                and not self._at_known_field(self.i + 1):
            # `compare title-abstract has "a" versus ("b" NOT c)`: after a search,
            # parentheses hold the next search unless a field opens them (#1555)
            return self._parse_clause()
        if t.kind == "LP":
            self.next()
            e = self._parse_expr()
            self._expect_rp()
            self._last_operand_simple = False  # a (...) group -> not a plain clause (#357)
            return e
        return self._parse_clause()

    def _expect_rp(self):
        self._skip_annot()
        t = self.peek()
        if t is not None and t.kind == "COMMA":
            raise oql_error("OQL_COMMA_IN_GROUP",
                           "items in a (…) group are separated by 'or'/'and', "
                           "not commas",
                           "replace the comma with 'or' (or 'and')", t.pos)
        if t is None or t.kind != "RP":
            raise oql_error("OQL_UNBALANCED_PARENS", "missing a closing parenthesis",
                           "add a )", t.pos if t else None)
        self.next()

    # -- clauses --
    def _parse_clause(self) -> FilterType:
        self._skip_annot()
        # A bare `field op value` clause is the one shape the sectioned menu can
        # "add another value" to via an auto-paren rewrite (oxjob #357). Bool/search
        # clauses also pass here but leave `_last_value_start_i` None, so the editor
        # gates them out (no enum value list to extend).
        self._last_operand_simple = True
        # group filters (oxjob #1530): measures, `that <noun>`, co-author/collaborator
        if self._group_ctx is not None:
            gc = self._parse_group_clause()
            if gc is not None:
                return gc
        t_it = self.peek()
        if t_it is not None and t_it.kind == "WORD" \
                and t_it.val.lower() in ("it", "it's", "it\u2019s", "its"):
            # a yes/no flag as a sentence, the June 2026 phrasing (`it's open access`,
            # `it doesn't have a DOI`, `it has DOI`): accepted input (oxjob #1555, Jason
            # 2026-10-08: "accept either"); canonical stays `<flag> is true|false`
            from query_translation.oql_bool_phrases import match as _bool_phrase
            words = []
            for k in range(14):
                tk = self.peek(k)
                if tk is None or tk.kind != "WORD":
                    break
                words.append(tk.val)
            bp = _bool_phrase(words, self._entity)
            if bp is not None and self._entity and _is_column_of(bp[0], self._entity):
                # the sentence already names the entity's own column: an institution
                # `it's from the global south` is its `is_global_south` (it read back as
                # the works column, a 400, until 6 Nov, oxjob #1555)
                self.i += bp[2]
                return LeafFilter(bp[0], bp[1], "is")
            if bp is not None and bp[0] in _BY_COLUMN:
                self.i += bp[2]
                fld = _entity_resolve_field(_BY_COLUMN[bp[0]], self._entity)
                return LeafFilter(fld.column, bp[1], "is")
            hv = self._match_has_value(self.i)
            if hv is not None:
                fld, has, n = hv
                self.i += n
                return LeafFilter(fld.column, None, "is", is_negated=has)
        mp = match_published(self.toks, self.i)
        if mp is not None:
            return self._parse_published(mp)
        if self._compare_mode and self._compare_prev is not None \
                and self._compare_value_start(0):
            # `compare institution [MIT] versus [Stanford]`: a bare value takes the
            # field and verb of the condition before it (oxjob #1555); before any
            # pronoun reading, so `versus (IT)` is Italy, not `it`
            field, fld, op = self._compare_prev
            self._cur_fld = fld
            self._cur_search_word = field if fld.kind == "search" else None
            if fld.kind == "search":
                tree = self._parse_search_value(fld.column)
                return _negate(tree) if op == "nhas" else tree
            return self._parse_value_clause(field, fld, op)
        # co-occurrence at the top level (oxjob #1535): `get authors where co-author
        # is (A1)`, `get institutions where collaborator is not (I1)`; also inside a
        # walk's `where` on authors or institutions. Same words and meaning as the
        # group filters (#1530).
        t0 = self.peek()
        w0 = t0.val.lower() if t0 is not None and t0.kind == "WORD" else ""
        if self._group_ctx is None and not self._ctx_mode:
            if w0 in ("co-author", "coauthor", "co-authors", "coauthors") \
                    and self._entity == "authors":
                self.next()
                return self._parse_group_set_clause("co-author", "co_author", "authors")
            if w0 in ("collaborator", "collaborators") and self._entity == "institutions":
                self.next()
                return self._parse_group_set_clause("collaborator", "collaborator",
                                                    "institutions")
        # negated relations on the verb (oxjob #1535; decided 2026-10-03):
        # `it doesn't cite works in (...)`, `it isn't cited by works in (...)`
        neg = match_negated_relation(self.toks, self.i)
        if neg is not None:
            column, n = neg
            start = self.toks[self.i]
            self.i += n
            q = self._parse_relation_query(column, True)
            if q is not None:
                return q
            fld = _entity_resolve_field(_BY_COLUMN[column], self._entity)
            self._cur_fld, self._cur_search_word = fld, None
            subj, verb, _bare = _ROW_SUBJECT_RENDER[column]
            return _negate(self._parse_value_clause(f"{subj}{verb.rstrip()}", fld, "is"))
        # row-subject leaf: `it cites (…)` / `it's cited by (…)` / `it's related
        # to (…)` — the pronoun claims the field slot (oxjob #557).
        rs = match_row_subject(self.toks, self.i)
        if rs is not None:
            column, n, complete = rs
            if complete:
                save = self.i
                self.i += n
                q = self._parse_relation_query(column, False)
                if q is not None:
                    return q
                self.i = save
            return self._parse_row_subject_clause(rs)
        # same-type membership names the queried entity: `location is in collection
        # (col_x)` on locations (oxjob #1524). `work is in collection` stays accepted
        # on every entity (what earlier renders said).
        n = _collection_subject_len(self.toks, self.i, self._entity)
        if n:
            field = " ".join(t.val for t in self.toks[self.i:self.i + n])
            self.i += n
            fld = _BY_COLUMN["collection"]
        else:
            field, fld = self._parse_field()
        self._cur_fld = fld
        self._cur_search_word = field if fld.kind == "search" else None
        # a complete field with the cursor right after it -> operator slot
        self._want(CTX_OPERATOR, fld=fld)
        if fld.kind == "bool" and not self._compare_mode \
                and match_operator(self.toks, self.i) is None \
                and not self.word_is("is", "does", "doesn't", "doesnt", "contains") \
                and self._at_condition_end():
            # `where has DOI and global south`: a yes/no field alone is true (Haiku's
            # cow path, oxjob #1555; `not has DOI` is false through `not`)
            return LeafFilter(fld.column, True, "is")
        if self._compare_mode and match_operator(self.toks, self.i) is None \
                and not self.word_is("is", "does", "doesn't", "doesnt", "contains"):
            # in a comparison `is` goes unsaid: `institution [MIT]`; a yes/no
            # field alone is true: `open access` (oxjob #1555)
            op = "is"
            if fld.kind == "bool" and not self.word_is("true", "false") and \
                    (self.peek() is None or self.peek().kind != "LP"):
                self._compare_prev = None
                return LeafFilter(fld.column, True, "is")
        else:
            op = self._parse_operator()
        if self._compare_mode:
            self._compare_prev = (field, fld, op)
        if fld.kind != "search" and op in ("has", "nhas") and _searched_too(self._entity, fld.column):
            # `acronym has (catt)`: a field the API filters exactly and also searches (clinical trials' acronym and
            # registration number) reads `has` as its search, as the echo writes it (oxjob #3262)
            fld = self._cur_fld = replace(fld, kind="search")
        if fld.kind == "search":
            if op == "similar":
                return self._parse_semantic(fld)
            k = 1 if self.peek() is not None and self.peek().kind == "LP" else 0
            if op == "is" and self.peek(k) is not None and self.peek(k).kind == "STRING" \
                    and (not k or (self.peek(2) is not None and self.peek(2).kind == "RP")):
                # `title is "Bottles Up"`: a paper by its title (#1494's log, 13 refusals,
                # oxjob #1555) is the exact phrase; the echo writes `title has ("...")`
                op = "has"
            if op not in ("has", "nhas"):
                raise oql_error("OQL_BAD_OPERATOR_FOR_FIELD",
                               f'search field "{field}" needs "has" (not "{op}")',
                               'use: <field> has <terms>')
            tree = self._parse_search_value(fld.column)
            # `has ("a" OR "b") AND (teacher* OR ...)`: a search that goes on past its
            # parentheses with a capital AND / OR / NOT reads as one search (#1494's log,
            # oxjob #1555); a clause after it (`AND year ...`, `AND (type is ...)`) doesn't
            operands, conns = [tree], []
            while self._search_goes_on():
                w = self.next().val
                rhs = self._parse_search_value(fld.column)
                operands.append(_negate(rhs) if w == "NOT" else rhs)
                conns.append("or" if w == "OR" else "and")
            if conns:
                tree = _precedence_tree(operands, conns)
            if op == "nhas":
                tree = _negate(tree)
            return tree
        # non-search
        if op in ("has", "nhas", "similar"):
            raise oql_error("OQL_BAD_OPERATOR_FOR_FIELD",
                           f'field "{field}" does not support "{op}"',
                           'use "is" / a comparison')
        return self._parse_value_clause(field, fld, op)

    def _parse_row_subject_clause(self, m) -> FilterType:
        """One row-subject verb-phrase leaf (oxjob #557): the pronoun + verb
        phrase select a relation column; the value clause is the ordinary `is`
        machinery (parenthesized groups, value-level `not`, `unknown`)."""
        column, n, complete = m
        t = self.peek()
        if not complete:
            # The pronoun is there but the verb phrase is absent/partial. Editor:
            # if everything from the pronoun to the cursor is still (partial)
            # phrase words — nothing but WORDs, within the longest phrase's span —
            # this is the verb-phrase slot (mirrors the incomplete-operator
            # special case in `_parse_operator`). Strict: a targeted error.
            rest = self.toks[self.i + 1:]
            if (self._ctx_mode and len(rest) <= 3
                    and all(tk.kind == "WORD" for tk in rest)):
                # same curly-apostrophe normalization as match_row_subject, so
                # the editor's per-subject verb suggestions match `it’s` too
                self._ctx = (CTX_VERB,
                             {"subject": t.val.lower().replace("’", "'"),
                              "phrase_start_i": self.i + 1})
                raise _CtxFound()
            raise oql_error("OQL_BAD_VERB_PHRASE",
                           f'expected a relation verb phrase after "{t.val}"',
                           None, t.pos)
        fld = _entity_resolve_field(_BY_COLUMN[column], self._entity)
        self._cur_fld = fld
        self._cur_search_word = None
        self.i += n
        subj, verb, _bare = _ROW_SUBJECT_RENDER[column]
        return self._parse_value_clause(f"{subj}{verb.rstrip()}", fld, "is")

    def _at_known_field(self, i: int) -> bool:
        """True if a known field alias begins at token index ``i``. Mirrors the
        resolution order of ``_parse_field`` (curated alias, then the two
        non-ctx fallback doors) so the optional-``the`` guard only fires when
        what follows really is a field."""
        if match_field(self.toks, i) is not None:
            return True
        if not self._ctx_mode:
            if match_entity_fallback(self.toks, i, self._entity) is not None:
                return True
            t = self.toks[i] if i < len(self.toks) else None
            if (t is not None and t.kind == "WORD"
                    and _registry_fallback_field(t.val) is not None):
                return True
        return False

    def _parse_field(self) -> Tuple[str, Field]:
        # Optional leading determiner: a bare `the` immediately before a known
        # field is ignorable input sugar (`works where the title is foo`), so it
        # reads like a sentence. Dropped at parse — never round-trips; canonical
        # render stays `title is foo`. Guarded on a real field following, so a
        # search value that opens with "the" (`title has (the great gatsby)`)
        # keeps its `the` (that value is parsed elsewhere, but the guard also
        # keeps the field slot from ever eating a `the` that isn't a determiner).
        if (self.word_is("the") and self.peek(1) is not None
                and self._at_known_field(self.i + 1)):
            self.i += 1
        # an empty / partially-typed field slot at the cursor
        self._want(CTX_FIELD)
        # greedy longest alias match (up to `_MAX_ALIAS_WORDS`) — shared with the editor walker
        m = match_field(self.toks, self.i)
        # Non-works GUI-faceted registry field (oxjob #406 1b): a non-works column's
        # display_name / alias / raw id (e.g. `issn-l` on sources, `works count` on
        # funders). LONGEST-match wins over the curated matcher — a multi-word label
        # ("works count") must beat a curated word that is merely its first token
        # ("works", the collection alias); on a tie the curated match is preferred.
        # Skipped in ctx_mode so the editor still offers curated completions.
        if not self._ctx_mode:
            em = match_entity_fallback(self.toks, self.i, self._entity)
            if em is not None and (m is None or em[2] > m[2]):
                spelling, efld, en = em
                self.i += en
                # a reused curated Field carries the works column: re-point it (topics'
                # `parent subfield` read as works' primary_topic.subfield.id, #1555)
                return spelling, _entity_resolve_field(efld, self._entity, word=spelling)
        if m is None:
            # Fallback B: a single WORD that is a raw works-registry column_id is
            # always accepted as an input alias (oxjob #363), even with no curated
            # friendly name. Synthesized from the registry; renders back to the
            # raw id. Skipped in ctx_mode so the editor still offers completions.
            t0 = self.peek()
            if not self._ctx_mode and t0 is not None and t0.kind == "WORD":
                raw = _registry_fallback_field(t0.val)
                if raw is not None:
                    # A works raw-column word typed on ANOTHER entity resolves to
                    # that entity's own column for the same word when one exists
                    # (`version` on locations → locations' bare `version`, not
                    # the works alias target `locations.version`, which the
                    # validator would 400 as invalid_column). Works behavior is
                    # unchanged — its column is always in its own props.
                    # (oxjob #850)
                    raw = _entity_resolve_field(raw, self._entity, word=t0.val)
                    self.i += 1
                    return t0.val, raw
            if self._ctx_mode:
                # an unknown / still-being-typed word where a field is expected is
                # the FIELD slot (the editor offers field completions there)
                self._ctx = (CTX_FIELD, {})
                raise _CtxFound()
            t = self.peek()
            retired = _RETIRED_FIELD_WORDS.get(t.val.lower()) if t and self._entity in (None, "works") else None
            if retired:
                raise oql_error("OQL_UNKNOWN_FIELD", f'"{t.val}" was retired: {retired[0]}', retired[1], t.pos)
            raise oql_error("OQL_UNKNOWN_FIELD",
                           f'unknown field "{t.val if t else ""}"',
                           None, t.pos if t else None)
        spelling, fld, n = m
        fld = _entity_resolve_field(fld, self._entity)   # entity-correct the column (#406)
        self.i += n
        return spelling, fld

    def _parse_operator(self) -> str:
        self._skip_annot()
        self._want(CTX_OPERATOR, fld=self._cur_fld)
        t = self.peek()
        if t is None:
            raise oql_error("OQL_MISSING_OPERATOR", "expected an operator")
        # The shared matcher recognizes every COMPLETE operator (incl. the collection
        # `is [not] in collection` forms); for those, consume exactly what it reports.
        m = match_operator(self.toks, self.i)
        # Editor context: an INCOMPLETE multi-word operator (`is any`, `is not`,
        # `is similar`, `does not`) whose tokens run right up to the cursor is
        # "still being typed" — offer operator completion rather than the strict
        # path's degrade-to-`is`. This is the one intentional parser/editor split
        # (see match_operator's docstring); it lives HERE so it can't drift.
        if (self._ctx_mode and m is not None and not m[2]
                and self.i + m[1] >= len(self.toks)):
            self._ctx = (CTX_OPERATOR, {"fld": self._cur_fld})
            raise _CtxFound()
        if m is not None and m[2]:  # complete
            op, n, _complete = m
            wo = _match_word_op(self.toks, self.i)
            if wo is not None and wo[0] == ">" and wo[2] == "date":   # `date after 2021-06-01`
                fld = self._cur_fld
                word = (fld.date_axis or fld.oql) if fld is not None else "date"
                raise _after_a_date_error(PHRASE_OF_WORD.get(word, (word,))[0], self.toks,
                                          self.i + n, t.pos)
            self.i += n
            return op
        # Legacy `contains` was renamed to `has` (#363 decision 27). It's a HARD
        # error (no lenient parse), with a fix-it echoing the new keyword — the
        # same greenfield, no-back-compat stance as decisions 23 & 24.
        if t.kind == "WORD" and t.val.lower() == "contains":
            raise oql_error("OQL_CONTAINS_RENAMED",
                           "`contains` was renamed to `has`",
                           "use: <field> has <terms>", t.pos)
        # Not a complete operator. Replicate the fail-fast fallbacks: a partial
        # `is …` (e.g. `is any`, `is similar`) degrades to the bare `is` operator
        # (the tail becomes the value); a partial `does …` has no shorter form, so
        # it's a missing-operator error; anything else isn't an operator at all.
        if t.kind == "WORD" and t.val.lower() == "is":
            self.next()
            return "is"
        if t.kind == "WORD" and t.val.lower() in ("does", "doesn't", "doesnt"):
            # `does not contain` is the renamed-away negation sugar; `does not have`
            # is accepted above (the complete `nhas` operator). Echo the fix-it.
            nxt = self.toks[self.i + 1] if self.i + 1 < len(self.toks) else None
            after = self.i + (2 if nxt and nxt.kind == "WORD"
                              and nxt.val.lower() == "not" else 1)
            af = self.toks[after] if after < len(self.toks) else None
            if af and af.kind == "WORD" and af.val.lower() == "contain":
                raise oql_error("OQL_CONTAINS_RENAMED",
                               "`does not contain` was renamed to `does not have`",
                               "use: <field> does not have <terms>", t.pos)
            raise oql_error("OQL_MISSING_OPERATOR", 'expected "does not have"')
        # Bare row-subject verb form (#557, EXPLORE decision 6): for the relation
        # columns the field word IS the verb — `cites (W…)`, `cited by (W…)`,
        # `related to (W…)` — so a value group directly after the field word
        # implies `is`. Render restores the canonical pronoun form (`it cites
        # (…)`). Row-subject columns ONLY; `year (2020)` stays an error.
        if (t.kind == "LP" and self._cur_fld is not None
                and self._cur_fld.column in _ROW_SUBJECT_RENDER):
            return "is"
        raise oql_error("OQL_MISSING_OPERATOR",
                       f'expected an operator, got "{t.val}"', None, t.pos)

    def _open_scalar_group(self) -> bool:
        """Consume a `(` opening a SCALAR value group, if present (#554 —
        canonical form always parenthesizes a condition's value, so every
        scalar-domain operator accepts an exactly-one-atom group). Returns
        whether a group was opened; the caller closes it via
        `_close_scalar_group`."""
        t = self.peek()
        if t is None or t.kind != "LP":
            return False
        self.next()
        self._skip_annot()
        return True

    def _close_scalar_group(self, one_value_msg: str, one_value_fixit: str):
        """Close an exactly-one-atom scalar group: anything but `)` after the
        single atom is a loud arity diagnostic (#554 — scalar domains never
        distribute over a multi-atom group: `year >= (2019 or 2020)` and
        `retracted is (true or false)` are errors, not unions)."""
        self._skip_annot()
        t = self.peek()
        if t is not None and t.kind != "RP":
            raise oql_error("OQL_GROUP_NEEDS_ONE_VALUE", one_value_msg,
                           one_value_fixit, t.pos)
        self._expect_rp()

    def _parse_bool_value(self, fld: Field, negated: bool) -> LeafFilter:
        # A boolean is an ordinary value clause: `<name> is true|false` (oxjob #363,
        # replacing the old `it's …`/`it has …` special form). `is not` folds into the
        # value (`is not true` -> false), so a bool leaf never carries is_negated.
        # A bool has no value LIST to extend (no `is (true or false)`), so clear the
        # value-start marker the sectioned "add another value" menu reads.
        self._last_value_start_i = None
        self._want(CTX_VALUE, kind="bool")
        # canonical parens (#554): `is (true)`; `(not true)` folds like `is not true`.
        grouped = self._open_scalar_group()
        if grouped:
            self._want(CTX_VALUE, kind="bool")
            while self.word_is("not"):
                self.next()
                negated = not negated
                self._skip_annot()
        t = self.peek()
        if t is None or t.kind != "WORD" or t.val.lower() not in ("true", "false"):
            raise oql_error("OQL_BAD_BOOL_VALUE",
                           f'"{fld.oql}" is a yes/no property — its value must be '
                           f'true or false',
                           f'e.g. {fld.oql} is (true)', t.pos if t else None)
        val = (t.val.lower() == "true")
        self.next()
        if negated:
            val = not val
        self._skip_annot()
        if grouped:
            self._close_scalar_group(
                f'"{fld.oql}" is a yes/no property — it takes exactly one value',
                f'{fld.oql} is (true) or {fld.oql} is (false), never both in '
                f'one group')
        if self._continues_value():
            t2 = self.peek()
            raise oql_error("OQL_UNDELIMITED_TERM_LIST",
                           f'"{fld.oql}" got more than one value',
                           f'a yes/no property takes one value: {fld.oql} is (true)',
                           t2.pos if t2 else None)
        return LeafFilter(fld.column, val, "is")

    def _parse_value_clause(self, field: str, fld: Field, op: str) -> FilterType:
        # Record where this clause's value begins (token index) so the post-connective
        # sectioned menu can frame the existing value(s) for the auto-paren rewrite
        # (oxjob #357). Bookkeeping only — read in context mode.
        self._last_value_start_i = self.i
        # (no _skip_annot here — _parse_scalar must SEE a lone annotation so it
        # can raise OQL_MISSING_ENTITY_ID for "institution is [Harvard]".)
        # collection membership: is [not] in collection (col_…) (oxjob #363; #554
        # canonical parens)
        if op in ("incoll", "nincoll"):
            negated = (op == "nincoll")
            # bare `not` prefix on the value (decision 23): canonical is
            # `work is in collection (not col_x)`; `is not in collection` is the
            # accepted input alias (op == "nincoll"). Both land on is_negated.
            if self.word_is("not"):
                self.next()
                self._skip_annot()
                negated = not negated
            grouped = self._open_scalar_group()
            if grouped:
                while self.word_is("not"):     # (not col_x) — not inside the group
                    self.next()
                    negated = not negated
                    self._skip_annot()
            v = self._parse_scalar(fld)
            if grouped:
                self._close_scalar_group(
                    'one collection per clause',
                    'e.g. work is in collection (col_abc123); union several '
                    'with or-clauses')
            if not (isinstance(v, str) and v.startswith("col_")):
                raise oql_error("OQL_BAD_COLLECTION_REF",
                               f'"is in collection" needs a collection id (col_…), got "{v}"',
                               'e.g. work is in collection (col_abc123)')
            return LeafFilter(fld.column, v, "in collection",
                              is_negated=negated)
        # comparison — a single scalar, canonically parenthesized (D5; #554)
        if op in (">", ">=", "<", "<="):
            grouped = self._open_scalar_group()
            v = self._parse_scalar(fld)
            if grouped:
                self._close_scalar_group(
                    'a comparison takes exactly one bound',
                    f'e.g. {field} {op} ({v})')
            # date axis fields route inclusive bounds to the from_*/to_* params
            # (the only inclusive form at ES); strict >/< stay on the base column.
            # (oxjob #407 — see the `date` kind notes in the Field dataclass.)
            if fld.kind == "date":
                if op == ">=" and fld.date_from_col:
                    return LeafFilter(fld.date_from_col, v, "is")
                if op == "<=" and fld.date_to_col:
                    return LeafFilter(fld.date_to_col, v, "is")
                # strict >/< (or a bound column given a comparison) -> base column
                return LeafFilter(fld.column, v, op)
            return LeafFilter(fld.column, v, op)
        # is / is not
        negated = (op == "isnot")
        # a set (oxjob #1530): `is [not] in (col_x)` or `is [not] in (A, B)`;
        # `is [not] in the set (...)` (oxjob #1555)
        if self.word_is("in") and fld.kind != "bool":
            k = self._set_words(1)
            if k is not None:
                self.i += k
                return self._parse_in_set(field, fld, negated)
        # boolean flag: `<name> is true|false` (oxjob #363)
        if fld.kind == "bool":
            return self._parse_bool_value(fld, negated)
        # a parenthesized boolean group of values: `country is (us or uk)`,
        # `country is not (us or uk)` (the base operator negates the whole group).
        # implicit_and=False (#554): `type is (article review)` is a loud error,
        # never a silent AND.
        grp = self._parse_grouped_operand(lambda: self._parse_value_operand(fld),
                                          implicit_and=False)
        if grp is not None:
            return _negate(grp) if negated else grp
        # unknown / null
        if self.word_is("unknown", "null", "none"):
            self.next()
            return LeafFilter(fld.column, None, "is", is_negated=negated)
        # the dash range literal (`year is 2019-2023` / `2019-` / `-2023`) was
        # REMOVED — charter decision 24. Reject it with a targeted fix-it pointing
        # at the explicit endpoint form, rather than letting it fall through to a
        # generic "not a number". The URL range form + OQO bounds are unaffected;
        # only the OQL literal goes away (a URL range still renders endpoints).
        if fld.kind == "num":
            t = self.peek()
            ends = (_range_endpoints(t.val)
                    if t is not None and t.kind == "WORD" and "-" in t.val else None)
            if ends is not None:
                raise oql_error("OQL_RANGE_LITERAL_REMOVED",
                               f'numeric ranges like "{t.val}" were removed; '
                               "write explicit endpoint clauses",
                               f"e.g. {_range_endpoint_fixit(field, *ends)}", t.pos)
        # a single bare value; 2+ bare values must be parenthesized (D1)
        v = self._parse_scalar(fld)
        self._skip_annot()
        if self._continues_value():
            t2 = self.peek()
            raise oql_error("OQL_UNDELIMITED_TERM_LIST",
                           f'"{field}" got more than one value with no parentheses',
                           f'wrap the values, e.g. {field} is (a or b)',
                           t2.pos if t2 else None)
        return LeafFilter(fld.column, v, "is", is_negated=negated)

    def _parse_in_set(self, field: str, fld: Field, negated: bool) -> FilterType:
        """`in (...)` always holds a set (oxjob #1530): one collection (`col_...`)
        or an inline list of values (read as `is (A or B)`)."""
        example = f"{field} is in (A, B)"
        nxt = self.peek(1)
        if nxt is not None and nxt.kind == "WORD" and (
                nxt.val.lower() == "get" or _starts_set_phrase(self.toks, self.i + 1)):
            # a whole query in parentheses (oxjob #1535), or a set phrase for one
            # (`works where ...`, oxjob #1555)
            pos = self.peek().pos
            inner = self._parse_subquery()
            self._check_query_type(fld.column, inner, pos)
            return LeafFilter(fld.column, inner, "in", is_negated=negated)
        open_tok = self._list_open("set", example)
        values: List = []
        while True:
            v = self._parse_scalar(fld)
            if v not in values:
                values.append(v)
            if not self._list_next("set", example, len(values), open_tok):
                break
        cols = [v for v in values if isinstance(v, str) and v.startswith("col_")]
        if cols:
            if len(values) > 1:
                raise oql_error("OQL_BAD_LIST",
                                "a set is one collection or a list of values, not both",
                                f"e.g. {field} is in (col_abc123), or {example}",
                                open_tok.pos)
            return LeafFilter(fld.column, cols[0], "in collection", is_negated=negated)
        leaves = [LeafFilter(fld.column, v, "is") for v in values]
        tree = leaves[0] if len(leaves) == 1 else BranchFilter("or", leaves)
        return _negate(tree) if negated else tree

    def _parse_value_operand(self, fld: Field) -> FilterType:
        """One operand inside an `is (...)` value group: a `not`-prefixed operand,
        a nested `(...)` group, the null sentinel `unknown`/`null`, or one scalar
        value (-> an `is` leaf)."""
        t = self.peek()
        if t is not None and t.kind == "WORD" and t.val.lower() == "not":
            self._consume_not(t)  # bare prefix `not` (decision 23)
            return _negate(self._parse_value_operand(fld))
        grp = self._parse_grouped_operand(lambda: self._parse_value_operand(fld),
                                          implicit_and=False)
        if grp is not None:
            return grp
        if t is not None and t.kind == "COMMA":
            raise oql_error("OQL_COMMA_IN_GROUP",
                           "items in a (…) group are separated by 'or'/'and', "
                           "not commas",
                           "replace the comma with 'or' (or 'and')", t.pos)
        # `unknown` / `null` inside a value group is the null sentinel, same as
        # the top-level `is unknown` (#554 — it previously fell through to
        # `_parse_scalar` and misparsed as a literal string). This makes mixed
        # groups expressible: `language is (en or unknown)`. A literal value
        # spelled "unknown" stays reachable via quotes (the canonical render
        # quotes it — see `_value_needs_quote`).
        if self.word_is("unknown", "null", "none"):
            self.next()
            return LeafFilter(fld.column, None, "is")
        v = self._parse_scalar(fld)
        return LeafFilter(fld.column, v, "is")

    def _continues_value(self) -> bool:
        """At the cursor, just after a single bare term/value: does another bare
        operand (or a same-level connective leading to one) follow? If so the user
        wrote an undelimited 2+ list (D1) and must parenthesize it. A connective
        that begins a NEW field clause, a directive, a closing paren / `;` / end
        are all fine (the value is complete)."""
        t = self.peek()
        if t is None or t.kind in ("RP", "SEMI", "COMMA"):
            return False
        if t.kind == "WORD" and t.val.lower() in ("group", "sample", "then"):
            return False
        if self._compare_mode and t.kind == "WORD" and t.val.lower() in _COMPARE_STOPS:
            return False
        if self._thing_head and self._at_thing_verb():
            return False
        if self._compare_mode and t.kind == "WORD" and t.val.lower() in _CONNECTIVES \
                and (self._compare_value_start(1) or self._at_known_field(self.i + 1)
                     or self.word_is("not", k=1)):
            # `country [US] and [CN]`: the next value reuses the field; `... and open
            # access`, `... or institution [MIT]`: a new condition (no `is` to see)
            return False
        if t.kind == "WORD" and t.val.lower() in _CONNECTIVES and self.word_is("by", k=1):
            # `... where country is [Canada](CA) and by language`: the next split
            # (`_parse_expr` stops there too), not a second value (oxjob #1555)
            return False
        if t.kind == "WORD" and t.val.lower() in _CONNECTIVES:
            # Editor context: a connective with NOTHING after it (cursor sits right
            # after `... or`/`and`) is ambiguous between an undelimited value list
            # and the start of a new clause. Don't fail-fast — treat the value as
            # complete so `_parse_expr` consumes the connective and the next operand
            # records the (post-connective) FIELD context for the sectioned menu
            # (oxjob #357). Strict parsing is untouched (guarded on `_ctx_mode`).
            if self._ctx_mode and self.peek(1) is None:
                return False
            # `... and year is 2020` (new clause) is fine; `... or bar` is not.
            return not self._looks_like_new_clause(1)
        # an adjacent token that starts a new field clause is handled upstream as
        # implicit adjacency; anything else is a second bare term/value.
        if self._looks_like_new_clause(0):
            return False
        return True

    def _parse_scalar(self, fld: Field):
        # an empty value slot at the cursor (scalar or list element)
        self._want(CTX_VALUE, fld=fld, in_list=self._in_list)
        if fld.column in _SELF_ID_COLUMNS:
            ns = self._entity or "works"
        else:
            ns = (entity_type_for_column(fld.column, self._entity)
                  if fld.kind in ("id", "enum") else None)
            if fld.kind == "string" and ns is None:
                # licenses are strings the echo writes as links (`[CC-BY](cc-by)`)
                et = entity_type_for_column(fld.column, self._entity)
                ns = et if et in _READABLE_SLUG_TYPES else None
        labeled = self._labeled_value(fld, ns) if ns is not None else None
        if labeled is None and ns is None and fld.kind in ("string", "enum") \
                and _is_link_text(self.toks, self.i):
            # a code written as a link, the way the echo writes closed vocabularies:
            # `any location version is [published version](publishedVersion)` (map
            # cow path, oxjob #1555 2026-10-09); the code in parentheses decides
            labeled = self._labeled_value(fld, "")
        if labeled is not None:
            t, val = labeled
        else:
            # An entity ref with only a [display name] annotation and no ID is the
            # classic v1.1 footgun — the ID is authoritative, so require it.
            if fld.kind == "id":
                t0 = self.peek()
                if t0 is not None and t0.kind == "ANNOT":
                    raise oql_error("OQL_MISSING_ENTITY_ID",
                                   f'"[{t0.val}]" needs its OpenAlex ID',
                                   'write it as a link, the ID in parentheses after the '
                                   'name: institution is [Harvard University](I136199984)',
                                   t0.pos)
            self._skip_annot()
            t = self.peek()
            if t is None:
                raise oql_error("OQL_MISSING_VALUE", f'expected a value for "{fld.oql}"', "")
            if t.kind == "STRING":
                self.next()
                val = t.val
            elif t.kind == "WORD":
                self.next()
                val = t.val
            else:
                raise oql_error("OQL_MISSING_VALUE",
                               f'expected a value for "{fld.oql}", got "{t.val}"', "", t.pos)
            self._skip_annot()  # drop a trailing [display name] annotation
        if ns is not None and isinstance(val, str):
            val = _short_id(ns, val)
        # type coercion per kind
        if fld.kind == "date":
            return _coerce_date(val, fld, t.pos)
        if fld.kind == "num":
            return _coerce_number(val, fld, t.pos)
        if fld.kind == "bool":
            low = val.lower()
            if low in ("true", "yes"):
                return True
            if low in ("false", "no"):
                return False
        return _canon_value_case(val, fld)

    def _labeled_value(self, fld: Field, ns: str):
        """An entity value written as a Markdown link (oxjob #1555, Jason 2026-10-08):
        `[Massachusetts Institute of Technology](I63966007)`, the name optional
        (`(I63966007)` is the one-value group it always was), or `[I63966007]`.
        Returns (token, ID), or None for every other form, which the caller reads
        as before (`I63966007`, `I63966007 [MIT]`). The name is a label: the
        parser never reads it; the ID decides."""
        t0 = self.peek()
        if t0 is None or t0.kind != "ANNOT":
            return None
        t1 = self.peek(1)
        if t1 is not None and t1.kind == "LP":
            # (a space between `]` and `(` is forgiven here, where a value must be)
            t2, t3 = self.peek(2), self.peek(3)
            if t2 is None or t2.kind not in ("WORD", "STRING") or t3 is None \
                    or t3.kind != "RP":
                raise oql_error("OQL_BAD_ENTITY_LINK",
                                f'"[{t0.val}](...)" needs one ID in its parentheses',
                                f"e.g. {fld.oql} is "
                                f"{_ID_EXAMPLE.get(ns, '[its name](its ID)')}", t0.pos)
            self.i += 4
            self._labels.append((fld.column, t2.val, t0.val))
            return t2, t2.val
        if _is_entity_id(ns, t0.val):
            self.next()             # `[I63966007]`: an ID in brackets
            self._skip_annot()
            return t0, t0.val
        return None

    # -- search sub-grammar --
    def _parse_semantic(self, fld: Field) -> LeafFilter:
        self._skip_annot()
        self._want(CTX_VALUE, fld=fld, kind="search")
        # canonical parens (#554): `is similar to ("...")`; bare `"..."` accepted.
        grouped = self._open_scalar_group()
        if grouped:
            self._want(CTX_VALUE, fld=fld, kind="search")
        t = self.peek()
        if t is None or t.kind != "STRING":
            raise oql_error("OQL_SEMANTIC_NEEDS_TEXT",
                           '"is similar to" needs a quoted text passage',
                           'e.g. abstract is similar to ("...")',
                           t.pos if t else None)
        self.next()
        if grouped:
            self._close_scalar_group(
                '"is similar to" takes exactly one quoted passage',
                'e.g. abstract is similar to ("...")')
        return LeafFilter(fld.column + ".search.semantic", t.val, "has")

    def _parse_search_value(self, base: str) -> FilterType:
        """Top-level value after `has`: a single bare atom, or a `(...)`
        boolean group. 2+ bare atoms (`title has foo bar`, `... foo or bar`)
        are a loud OQL_UNDELIMITED_TERM_LIST (D1) — that's the rule that kills the
        silent-keyword-truncation footgun, since a reserved word can only float
        when there are 2+ unparenthesized terms."""
        self._skip_annot()
        self._want(CTX_VALUE, fld=self._cur_fld, kind="search")
        t = self.peek()
        if t is not None and t.kind == "WORD" and t.val.lower() == "not":
            # Bare prefix `not` negates the next search operand (decision 23):
            # `title has not dog` -> one negated leaf, rendered
            # `title has not dog`. A multi-word run is one value-node, so
            # `not machine learning` negates the whole run.
            return self._parse_search_operand(base)
        # leading list proximity `within N (a, b, ...)` (oxjob #514) — the ONE proximity
        # surface; intercept before the value group so the trailing `(...)` is read as the
        # operand list, not a boolean group.
        if self.word_is("within"):
            return self._parse_proximity_list(base)
        # a `(...)` boolean group — `_parse_grouped_operand` consumes it.
        grp = self._parse_grouped_operand(lambda: self._parse_search_operand(base))
        if grp is not None:
            return grp
        leaf = self._parse_search_atom(base)
        self._skip_annot()
        if self._continues_value():
            t2 = self.peek()
            raise oql_error("OQL_UNDELIMITED_TERM_LIST",
                           "two or more search terms with no parentheses "
                           "(a reserved word could be silently swallowed)",
                           'wrap the terms, e.g. has (a or b), or quote a '
                           'phrase, e.g. has "a b"', t2.pos if t2 else None)
        return leaf

    def _parse_grouped_operand(self, parse_operand,
                               implicit_and=True) -> Optional[FilterType]:
        """If the cursor is at a bare `(` group opener, parse the whole group
        (consuming its `)`) and return its filter; else return None without
        consuming. The group is `or`/`and`-separated (the existing
        `_parse_bool_expr` machinery); groups nest freely via `parse_operand`.
        `implicit_and=False` (the `is (...)` value side, #554) makes bare
        space-adjacency between operands a loud error instead of a silent AND."""
        t = self.peek()
        if t is None or t.kind != "LP":
            return None
        self.next()                       # (
        e = self._parse_bool_expr(parse_operand, implicit_and=implicit_and)
        self._expect_rp()
        return e

    def _parse_bool_expr(self, parse_operand, implicit_and=True) -> FilterType:
        """A boolean group body inside `(...)`: explicit-connective-separated
        *runs* of space-adjacent operands (implicit AND). Mixing a space-run or an
        explicit `and` with an explicit `or` at one level is resolved by the
        standard precedence AND > OR (not an error) — each implicit/explicit AND
        run becomes one OR-operand. `parse_operand` reads one operand (search term
        or value, per the caller). Shared by the search side (`has (...)`) and the
        value side (`is (...)`) so they can't drift — but the value side passes
        `implicit_and=False`: between VALUES a bare space is never a silent join
        (#554; a user who pastes `type is (article review)` almost certainly means
        `or`, and implicit AND gave a silent count-0). The `has` side keeps its
        run-merge (D2 reversal, #363) — a bare-word run there is ONE stemmed node
        consumed by `_parse_search_atom` before this machinery sees a second
        operand, so `implicit_and` only bites mixed-operand adjacency."""
        outer = self._in_list
        self._in_list = True
        try:
            unit, n = self._parse_bool_run(parse_operand, implicit_and=implicit_and)
            units = [unit]
            conns: List[str] = []
            while True:
                self._skip_annot()
                t = self.peek()
                if t is None or t.kind in ("RP", "SEMI", "COMMA"):
                    break
                if t.kind == "WORD" and t.val.lower() in _CONNECTIVES:
                    # inside a (...) group every connective is a group connective —
                    # no `_starts_new_clause` check (there are no clauses in a group,
                    # and a value like the language code `it` must not be mistaken
                    # for the `it's …` boolean-phrase clause-start).
                    conns.append(t.val.lower())
                    self.next()
                    unit, n = self._parse_bool_run(parse_operand,
                                                   implicit_and=implicit_and)
                    units.append(unit)
                    continue
                break
            # AND > OR precedence over the (implicit-AND-grouped) units. A space-run
            # is already one AND-unit; the helper groups explicit `and`-joined units
            # too, then ORs across — never silently flat, never an error.
            return _precedence_tree(units, conns)
        finally:
            self._in_list = outer

    def _group_operand(self, parse_operand) -> FilterType:
        """Read one group operand. In recover mode (``parse_collecting``) a bad
        operand is recorded and we synchronize to the next group boundary (the
        next connective / ``)`` / ``;`` / end) so every bad item in a group is
        collected, not just the first. Strict mode is a plain ``parse_operand()``."""
        if not self._recover_mode:
            return parse_operand()
        si = self.i
        try:
            return parse_operand()
        except OQLError as e:
            self._diagnostics.append(e)
            self._synchronize()
            if self.i == si:
                t = self.peek()
                if t is not None and t.kind not in ("RP", "SEMI", "COMMA") and not (
                        t.kind == "WORD" and t.val.lower() in _CONNECTIVES):
                    self.next()  # guarantee forward progress
            return self._recovery_placeholder()

    def _parse_bool_run(self, parse_operand,
                        implicit_and=True) -> Tuple[FilterType, int]:
        """One or more space-adjacent operands = implicit AND (one AND-precedence
        unit). Returns (filter, n_operands); the caller treats the unit as a single
        operand when building the AND > OR precedence tree.

        With `implicit_and=False` (the `is (...)` value side, #554) a second
        space-adjacent operand is a LOUD error — between values the join must be
        explicit ("did you mean or?"). In recover mode the error is collected and
        parsing continues (so the editor squiggles every gap); in editor-context
        mode we stay lenient so completion still works mid-typing."""
        atoms = [self._group_operand(parse_operand)]
        while True:
            self._skip_annot()
            t = self.peek()
            if t is None or t.kind in ("RP", "SEMI", "COMMA"):
                break
            if t.kind == "WORD" and t.val.lower() in _CONNECTIVES:
                break  # explicit connective -> handled by _parse_bool_expr
            if t.kind == "WORD" and t.val.lower() in ("group", "sample"):
                break
            # `keyword is (algorithm not task)`: a bare `not` before the next
            # value can only mean "but not", so it joins with AND, as it already
            # does on the `has (...)` side (oxjob #1108, ZD 23733). Only plain
            # adjacency (`(article review)`) stays the loud #554 error.
            bare_not = t.kind == "WORD" and t.val.lower() == "not"
            if not implicit_and and not self._ctx_mode and not bare_not:
                err = oql_error("OQL_GROUP_VALUES_NEED_CONNECTIVE",
                               f'two values with no connective between them '
                               f'(before "{t.val}")',
                               "add 'or' between the values (or 'and' if you "
                               "mean both)", t.pos)
                if self._recover_mode:
                    self._diagnostics.append(err)
                else:
                    raise err
            atoms.append(self._group_operand(parse_operand))  # implicit AND
        if len(atoms) == 1:
            return atoms[0], 1
        return BranchFilter(join="and", filters=atoms), len(atoms)

    def _starts_new_clause(self, k: int) -> bool:
        """After a connective at offset k, do the tokens begin a new field clause?
        (a known field/boolean phrase followed by an operator)."""
        return self._clause_lookahead(k, require_known_field=True)

    def _looks_like_new_clause(self, k: int) -> bool:
        """Like `_starts_new_clause`, but does NOT require the field to be a known
        alias — any word (or `it's …`) followed within a few tokens by an operator
        looks like a new clause (a bare `(` counts too). Used by the arity guard
        (`_continues_value`) so a misspelled/unknown next field (`year is 2020 and
        bogus is 5`) is treated as a new (bad) clause to report, not as a second
        undelimited value."""
        return self._clause_lookahead(k, require_known_field=False)

    def _clause_lookahead(self, k: int, require_known_field: bool) -> bool:
        """Shared body of the two clause-boundary probes above."""
        save = self.i
        self.i += k
        self._skip_annot()
        try:
            t = self.peek()
            # `... and not <condition>`: look past the `not` (oxjob #1555)
            while t is not None and t.kind == "WORD" and t.val.lower() == "not":
                self.i += 1
                self._skip_annot()
                t = self.peek()
            # a `(` opens a clause-group (only the relaxed probe accepts this)
            if not require_known_field and t and t.kind == "LP":
                return True
            # a yes/no flag as a sentence (`it's not open access`) or alone (`has DOI`
            # then a connective, `;`, `)` or the end) opens a clause (oxjob #1555)
            if t is not None and t.kind == "WORD":
                from query_translation.oql_bool_phrases import match as _bool_phrase
                words = []
                for j in range(14):
                    tk = self.peek(j)
                    if tk is None or tk.kind != "WORD":
                        break
                    words.append(tk.val)
                if _bool_phrase(words, self._entity) is not None:
                    return True
                mf = match_field(self.toks, self.i)
                if mf is not None and mf[1].kind == "bool":
                    after = self.peek(mf[2])
                    if after is None or after.kind in ("RP", "SEMI") or (
                            after.kind == "WORD" and after.val.lower() in _CONNECTIVES):
                        return True
            # a COMPLETE row-subject verb phrase followed by `(` (`it cites (…`)
            # opens a clause (oxjob #557); an incomplete one (`… and it`) does
            # not — inside a bare search run, a lone `it` stays an ordinary
            # search term. The `(` requirement keeps prose like `… and it cites
            # wonder` a loud D1 undelimited-run error instead of silently
            # manufacturing a garbage id filter.
            mrs = match_row_subject(self.toks, self.i)
            if mrs is not None and mrs[2]:
                after = self.peek(mrs[1])
                if after is not None and after.kind == "LP":
                    return True
                # ... or by a link (`it cites [Attention Is All You Need](W2963403868)`,
                # oxjob #1555): the name comes before the `(`
                if after is not None and _is_link_text(self.toks, self.i + mrs[1]):
                    return True
                # `it cites a work in the set (...)`, `it cites works in (...)` (#1555)
                j = mrs[1] + (1 if self.word_is("a", "any", k=mrs[1]) else 0)
                if self.word_is("work", "works", k=j) and self.word_is("in", k=j + 1):
                    return True
            if match_negated_relation(self.toks, self.i) is not None:
                return True   # `it doesn't cite any work in the set (...)`
            if match_published(self.toks, self.i) is not None:
                return True   # `published since 2020` (#1555)
            if self._match_has_value(self.i) is not None:
                return True   # `it has an SDG` (#1555)
            # a (known, when required) field word-run followed by an operator
            parts = []
            for j in range(0, _MAX_ALIAS_WORDS):
                tt = self.peek(j)
                if not tt or tt.kind != "WORD":
                    break
                parts.append(tt.val)
                if require_known_field and " ".join(parts).lower() not in _ALIAS:
                    continue
                # an operator follows (`is`, `>=`, `has`, `since 2020` ...): one matcher
                if match_operator(self.toks, self.i + j + 1) is not None:
                    return True
            return False
        finally:
            self.i = save

    def _parse_search_operand(self, base: str) -> FilterType:
        """One operand inside a `has (...)` group: a `not`-prefixed operand, a nested
        `(...)` group, or one search atom."""
        self._skip_annot()
        # an empty search-term slot at the cursor (`title has |`)
        self._want(CTX_VALUE, fld=self._cur_fld, kind="search")
        t = self.peek()
        if t is None:
            raise oql_error("OQL_MISSING_VALUE", "expected a search term", "")
        if t.kind == "BANG":
            # a leading `!` (the WoS within-value NOT) — not an OQL operator (#432)
            raise oql_error("OQL_BANG_NOT_SUPPORTED", position=t.pos)
        if t.kind == "WORD" and t.val.lower() == "not":
            self._consume_not(t)  # bare prefix `not` (decision 23)
            return _negate(self._parse_search_operand(base))
        # leading list proximity `within N (a, b, ...)` nested in a group (oxjob #514).
        if self.word_is("within"):
            return self._parse_proximity_list(base)
        # a `(...)` boolean group — `_parse_grouped_operand` consumes it.
        grp = self._parse_grouped_operand(lambda: self._parse_search_operand(base))
        if grp is not None:
            return grp
        operand = self._parse_search_atom(base, in_group=True)
        # `!` (the WoS / classic-OXURL within-value NOT, e.g. `England!"New England"`)
        # is NOT an OQL operator — OQL negates with not(…). It is lexed as a BANG
        # token only so we can reject it loudly with a fix-it, instead of silently
        # folding it into the stemmed value (the #432 mis-parse). The compact
        # `term!"phrase"` form lives only on the classic OXURL surface (#431).
        if self.peek() is not None and self.peek().kind == "BANG":
            raise oql_error("OQL_BANG_NOT_SUPPORTED", position=self.peek().pos)
        return operand

    def _parse_proximity_list(self, base: str) -> LeafFilter:
        """Leading list proximity `within N (op, op, ...)` — the ONE OQL proximity
        surface (oxjob #514).

        K operands (2+) that must appear within an N-word window of each other,
        unordered. Quotes FREEZE an operand into an adjacent phrase; listing operands
        separately lets them move relative to each other. Stemming is per-leaf: all
        operands bare => stemmed (`.search`); all quoted => exact (`.search.exact`);
        mixing is rejected (one leaf, one column). Encodes to the canonical `~`-string
        `"op1"~N~"op2"~...`, which the engine compiles to an ES `intervals` `all_of`
        query (binary K=2 reuses the #355 binary path byte-for-byte; K>=3 the #514 list
        path). The OXURL `~` surface is untouched — it still only parses single/binary.
        """
        wt = self.peek()                       # `within`
        self.next()
        nt = self.peek()
        if not nt or nt.kind != "WORD" or not nt.val.isdigit():
            raise oql_error("OQL_BAD_PROXIMITY", 'expected a number after "within"',
                           'e.g. (smart and phone within 3 words of each other)', nt.pos if nt else wt.pos)
        n = int(nt.val)
        self.next()
        lp = self.peek()
        if not lp or lp.kind != "LP":
            raise oql_error("OQL_BAD_PROXIMITY",
                           'proximity needs a parenthesized operand list',
                           'e.g. (smart and phone within 3 words of each other)', lp.pos if lp else wt.pos)
        self.next()                            # (
        operands: List[Tuple[str, bool]] = []  # (text, quoted)
        while True:
            self._skip_annot()
            ot = self.peek()
            if ot is None:
                raise oql_error("OQL_BAD_PROXIMITY",
                               'unterminated proximity list — expected ")"',
                               'e.g. (smart and phone within 3 words of each other)', wt.pos)
            if ot.kind == "RP":
                break
            if ot.kind == "STRING":
                operands.append((ot.val, True))
                self.next()
            elif ot.kind == "WORD" and not self._is_run_break_word(ot.val):
                operands.append((ot.val, False))
                self.next()
            else:
                raise oql_error("OQL_BAD_PROXIMITY",
                               f'unexpected "{ot.val}" in a proximity operand list',
                               'list bare words or quoted phrases, '
                               'e.g. (smart and phone within 3 words of each other)', ot.pos)
            self._skip_annot()
            sep = self.peek()
            if sep is not None and sep.kind == "COMMA":
                self.next()
                continue
            if sep is not None and sep.kind == "RP":
                continue                        # loop breaks on the RP next pass
            raise oql_error("OQL_BAD_PROXIMITY",
                           'proximity operands must be separated by commas',
                           'e.g. (smart and phone within 3 words of each other)', sep.pos if sep else wt.pos)
        self.next()                            # )
        if len(operands) < 2:
            raise oql_error("OQL_PROXIMITY_NEEDS_OPERANDS",
                           'proximity needs at least two operands',
                           'e.g. (smart and phone within 3 words of each other)', wt.pos)
        # on a field with no stemmed mode bare and quoted are the same text (oxjob #400)
        stemless = is_stemless_search_column(base + ".search.exact")
        if len({q for _, q in operands}) > 1 and not stemless:
            raise oql_error("OQL_PROXIMITY_MIXED_OPERANDS",
                           'proximity operands must be all bare (stemmed) or all quoted '
                           '(exact), not a mix',
                           'quote every operand or none, e.g. ("smart phone" and "battery" within 5 words of each other)',
                           wt.pos)
        quoted = operands[0][1]
        for op_text, _ in operands:
            _reject_engine_chars(op_text, wt.pos)
        # exact-column availability degrades quoted operands to the stemmed
        # column on entities with no `.search.exact` (#611 follow-up).
        col, _ = self._effective_search_col(base, exact=quoted or stemless)
        # Wildcards: a bare (stemmed) operand can't carry one (#364 — stemming strips the
        # literal prefix); a quoted operand can, validated per-token + a shared expansion
        # budget across the whole intervals query (#355 guard).
        all_tokens = [w for text, _ in operands for w in text.split()]
        has_wild = any("*" in w or "?" in w for w in all_tokens)
        # #800: exact-availability FIRST, regardless of quoting — if this column has
        # no `.search.exact` sibling, no amount of quoting helps, so never emit the
        # "quote it" hint (the old order sent users in a quote-it -> remove-it
        # circle), and name the COLUMN, not the entity (the entity may well have
        # exact search on other columns — works does).
        # on unstemmed text (oxjob #2606) a wildcard runs as typed, quoted or not
        wild_needs_exact = has_wild and not _search_unstemmed(self._entity, base + ".search")
        if wild_needs_exact:
            _, no_exact = self._effective_search_col(base, exact=True)
            if no_exact:
                word = self._cur_search_word or _search_word_of(base)
                raise oql_error("OQL_WILDCARD_NEEDS_EXACT",
                               f'wildcards need exact (no-stem) search, and '
                               f'"{word}" has no exact search variant'
                               f'{f" on {self._entity}" if self._entity else ""}',
                               "remove the wildcard", wt.pos)
        if wild_needs_exact and not quoted and not stemless:
            bad = next(w for w in all_tokens if "*" in w or "?" in w)
            raise oql_error("OQL_WILDCARD_NEEDS_EXACT",
                           f'wildcards run on exact (no-stem) text: {bad}',
                           f'quote the operand: "{bad}"', wt.pos)
        if has_wild:
            for w in all_tokens:
                _validate_wildcards(w, wt.pos)
            _validate_wildcard_budget(all_tokens, wt.pos)
        # Canonical `~`-string: `"op1"~N~"op2"~"op3"~...` (binary K=2 is `"op1"~N~"op2"`,
        # byte-identical to the #355 form). Operands are always quoted in the value (the
        # quotes are structural delimiters); the COLUMN carries stem-vs-exact.
        parts = [f'"{operands[0][0]}"', f"~{n}~", f'"{operands[1][0]}"']
        parts += [f'~"{text}"' for text, _ in operands[2:]]
        return LeafFilter(col, "".join(parts), "has")

    def _is_run_break_word(self, val: str) -> bool:
        """A bare word that TERMINATES a multi-word search run (#1) rather than
        folding into its stemmed value: a boolean connective, `not`, or a
        search/directive keyword the grammar handles after the run."""
        return val.lower() in _SEARCH_RUN_RESERVED

    def _effective_search_col(self, base: str, exact: bool) -> Tuple[str, bool]:
        """The column an exact-vs-stemmed search value runs on, degrading exact →
        stemmed when the queried entity has no `.search.exact` sibling (#611
        follow-up: NO non-works entity ships exact search columns, so a quoted
        value there used to mint an invalid column and hard-error). On such an
        entity the quoted value stays on `<base>.search` — a stemmed PHRASE, the
        closest supported semantic (the engine executes quoted values on `.search`
        as real adjacency queries). Returns ``(column, degraded)``. Entity-less
        contexts and entities that DO carry the exact column keep the frozen
        behavior."""
        col = base + (".search.exact" if exact else ".search")
        if not exact or not self._entity:
            return col, False
        try:
            from core.properties import get_entity_properties
            props = get_entity_properties(self._entity)
        except Exception:
            return col, False
        if not props or col in props or (base + ".search") not in props:
            return col, False
        return base + ".search", True

    def _parse_search_atom(self, base: str, in_group: bool = False) -> LeafFilter:
        # Stemming is ON by default; quotes turn it OFF (exact). `stemmed "phrase"`
        # is the bridge: an adjacent phrase that STAYS stemmed (recall).
        #   bare term          -> stemmed          (.search)
        #   "phrase"           -> exact, adjacent  (.search.exact)
        #   stemmed "phrase"   -> stemmed, adjacent (.search)
        self._skip_annot()
        stemmed_phrase = False
        if self.word_is("stemmed") and self.peek(1) and self.peek(1).kind == "STRING":
            self.next()
            stemmed_phrase = True
        t = self.peek()
        if t is None or t.kind not in ("WORD", "STRING"):
            raise oql_error("OQL_MISSING_VALUE", "expected a search term",
                           "", t.pos if t else None)
        if t.kind == "STRING":
            _reject_engine_chars(t.val, t.pos)
            # A quoted title's `?` is a question mark, as on the URL (oxjob #1327):
            # `"Should we ditch impact factors?"`; one quoted word keeps it (`"psoriati?"`).
            text = wildcard_chars_as_punctuation(t.val).strip() or t.val
            self.next()
            # A wildcard inside quotes is accepted: a quoted phrase is exact (no-stem),
            # which is where wildcards belong (#364 reversed #337's old
            # OQL_WILDCARD_IN_QUOTES reject). A single quoted word (`"bar*"`) routes to
            # the `.search.exact` column and renders bare (corpus #19 -- mirrors the raw
            # API, where strip_singleton_wildcard_quotes unwraps it, zd#9063); a
            # multi-word phrase compiles to an ES `intervals` query (oxjob #355). The
            # blocks below validate each token's shape and pick the column.
            phrase = True
        else:
            # #1 (D2 reversal, oxjob #363): inside a `has (...)` group a
            # maximal run of space-adjacent bare words is ONE stemmed value node
            # (the engine adjacency-boosts the whole run), NOT per-word AND leaves.
            # An embedded *quoted* token is an escape — a literal word that stays
            # stemmed — so a reserved word can live inside a stemmed value:
            # `road traffic safety "and" Ghana` -> one node "road traffic safety
            # and Ghana". Explicit and/or/not (read by _parse_bool_expr) still
            # build the boolean tree between such nodes. At the top level (no
            # parens) we do NOT merge — the D1 arity rule still requires 2+ terms
            # to be parenthesized (the canonical render always parenthesizes).
            _reject_engine_chars(t.val, t.pos)
            run = [(t.val, t.pos)]  # wildcard shapes are checked once the run is read
            self.next()
            if in_group:
                while True:
                    nt = self.peek()
                    if nt is None:
                        break
                    # a `(` mid-run starts a nested group, not more stemmed words —
                    # break the run so `has (machine learning (a or b))` reads the
                    # run then the group.
                    if nt.kind == "LP":
                        break
                    if nt.kind == "WORD" and not self._is_run_break_word(nt.val):
                        _reject_engine_chars(nt.val, nt.pos)
                        run.append((nt.val, nt.pos))
                        self.next()
                        continue
                    # quoted escape -> a literal stemmed word, but ONLY a lone reserved
                    # word (the render's `"and"` escape). Any other quoted token is a
                    # phrase and ends the run, so `survey "coverage path planning"`
                    # reads as survey AND the exact phrase, the same as the other
                    # order (#1494's report, oxjob #1555, 2026-10-11).
                    if nt.kind == "STRING" and nt.val.lower() in _SEARCH_RUN_RESERVED:
                        run.append((nt.val, nt.pos))
                        self.next()
                        continue
                    break
            # A run of 2+ bare words is text, so a `?` that ends a word or stands alone is
            # a question mark (oxjob #1327): `(Should we ditch impact factors?)`. One bare
            # word keeps it as a wildcard (`psoriati?`, #1555's exact reading below).
            words = []
            for v, p in run:
                v = wildcard_chars_as_punctuation(v, as_text=len(run) > 1).strip()
                if v:
                    _validate_wildcards(v, p)
                    words.append(v)
            text = " ".join(words) or t.val
            phrase = False
        # quoted => exact (.exact column) unless `stemmed` keeps it stemmed —
        # degraded to the stemmed column on entities with no exact sibling
        # (#611 follow-up; see _effective_search_col).
        if not phrase and not stemmed_phrase and " " not in text \
                and ("*" in text or "?" in text):
            phrase = True   # `adolescen*`: read as `"adolescen*"` (Haiku's cow path, #1555)
        # no stemmed mode (raw affiliation, oxjob #400): bare words are exact text
        stemless = is_stemless_search_column(base + ".search.exact")
        stemmed = ((not phrase) or stemmed_phrase) and not stemless
        col, degraded = self._effective_search_col(base, exact=not stemmed)
        if degraded:
            stemmed = True
        has_wildcard = "*" in text or "?" in text
        # on unstemmed text (oxjob #2606) a wildcard runs as typed, quoted or not
        wild_needs_exact = has_wildcard and not _search_unstemmed(self._entity, base + ".search")
        if wild_needs_exact:
            # #800: exact-availability FIRST, whatever the quoting — if this column
            # has no `.search.exact` sibling, neither quoting nor dropping `stemmed`
            # can help, so emit ONE terminal error instead of a fix-hint that leads
            # straight to another rejection (the old quote-it -> remove-it circle).
            # Name the COLUMN, not the entity (works has exact search on other
            # columns, so "works has no exact search field" was simply wrong).
            _, no_exact = self._effective_search_col(base, exact=True)
            if no_exact:
                word = self._cur_search_word or _search_word_of(base)
                raise oql_error("OQL_WILDCARD_NEEDS_EXACT",
                               f'wildcards need exact (no-stem) search, and '
                               f'"{word}" has no exact search variant'
                               f'{f" on {self._entity}" if self._entity else ""}',
                               "remove the wildcard", t.pos)
        self._skip_annot()
        # `within` is now ONLY the leading list operator `within N (a, b, ...)` (oxjob
        # #514), intercepted before the atom in _parse_search_value / _parse_search_operand.
        # A `within` TRAILING an atom is the removed suffix form (`"foo bar" within 3
        # words`, `"a" within 3 words of "b"`) — reject loudly with a pointer to the new
        # surface. (The OXURL `~` notation is unaffected; this is the OQL surface only.)
        if self.word_is("within"):
            raise oql_error("OQL_PROXIMITY_SUFFIX_REMOVED",
                           'proximity names the words and the distance',
                           'e.g. (smart and phone within 3 words of each other)',
                           self.peek().pos)
        # #364: outside a proximity phrase, a wildcard must run on exact (no-stem)
        # text — stemming at index time removes the literal prefix, so a wildcard
        # on a stemmed field is silently wrong (`studies*` = 2.4k stemmed vs 2.2M
        # no-stem). A bare term and a `stemmed` phrase are stemmed → reject with a
        # quote-it fix-it. A quoted phrase is exact → the sanctioned wildcard path.
        # (This deliberately REVERSES #337's old OQL_WILDCARD_IN_QUOTES guidance:
        # quotes are now where wildcards belong.)
        if wild_needs_exact and stemmed:
            if stemmed_phrase:
                raise oql_error("OQL_WILDCARD_NEEDS_EXACT",
                               f'wildcards run on exact (no-stem) text, but "stemmed" '
                               f'keeps the phrase stemmed: "{text}"',
                               'drop "stemmed" so the wildcard runs on exact text', t.pos)
            raise oql_error("OQL_WILDCARD_NEEDS_EXACT",
                           f'wildcards run on exact (no-stem) text: {text}',
                           f'quote it: "{text}"', t.pos)
        # A quoted wildcard (`"studies*"`) is exact — validate each token's shape
        # so #337's leading / sub-3-char-prefix rejections still hold inside quotes.
        if has_wildcard:   # exact or unstemmed by now: a stemmed wildcard was refused above
            for word in text.split():
                _validate_wildcards(word, t.pos)
            _validate_wildcard_budget(text.split(), t.pos)
        # encode value: a quoted phrase keeps its quotes; a bare single word is bare
        # (the column suffix carries exact-vs-stemmed). EXCEPTION: a quoted single
        # "word" that the analyzer splits into >1 subtoken (a hyphen/slash token like
        # "3xTg-AD" or "APP/PS1") is NOT equivalent to the bare form — on a stemmed
        # .search column quoted = adjacent subtokens (phrase), bare = subtokens AND'd,
        # which return different result sets (measured live: `"3xTg-AD"` 2027 vs
        # `3xTg-AD` 2354; `"APP/PS1"` 6440 vs 8056). So keep the quotes whenever
        # dropping them would change tokenization; a truly atomic single token (cat)
        # still renders bare so the common case stays unquoted. (oxjob #363 case W3.3)
        # On `.search.exact` the same holds (oxjob #3479): the column suffix carries
        # exactness, but bare `post-growth` there is still post AND growth anywhere
        # (310,714 works on title_and_abstract, 15 Dec 2026) and `"post-growth"` the
        # phrase (5,938). So a quoted exact token the engine splits keeps its quotes
        # (exact_token_words); one word (`"cat"`, `"don't"`) and a wildcard pattern
        # ("foo*bar": `*`/`?` are metachars there, not delimiters) stay bare.
        if stemless:
            # one value, as typed; quotes kept where they make a phrase (oxjob #400)
            value = canonical_stemless_search_value(f'"{text}"') if phrase else text
        elif phrase and (len(text.split()) > 1
                         or (stemmed and len(re.findall(r"\w+", text)) > 1)
                         or (not stemmed and exact_token_words(text))):
            value = f'"{text}"'
        else:
            value = text
        return LeafFilter(col, value, "has")

    # -- directives --
    def _parse_group_by(self) -> List[GroupBy]:
        dims = []
        while True:
            field, fld = self._parse_field()
            dims.append(GroupBy(column_id=fld.column))
            self._skip_annot()
            t = self.peek()
            if t and t.kind == "COMMA":
                self.next(); continue
            break
        return dims

    def _parse_sample(self):
        self._want(CTX_VALUE, kind="num", field="sample")
        t = self.peek()
        if not t or t.kind != "WORD" or not t.val.isdigit():
            raise oql_error("OQL_BAD_SAMPLE", 'expected a number after "sample"',
                           'e.g. sample 100', t.pos if t else None)
        n = int(t.val)
        self.next()
        seed = None
        if self.word_is("seed"):
            self.next()
            st = self.peek()
            if st and st.kind in ("WORD", "STRING"):
                seed = st.val
                self.next()
        return n, seed

    # -- pipeline steps (oxjob #1530) --------------------------------------------
    # `get works where ...; then group those works by ... [where ...]; then,
    # summarize using ...`. Splits become GroupBy entries (outermost first), the
    # summary the OQO's `calculate`. Spec: #1512 SYNTAX.md "The language now".

    def _parse_step(self, entity: str, n_splits: int, splits=None):
        """One step after `then`: ("split", GroupBy) | ("calculate", [Measure]) |
        ("sample", (n, seed))."""
        self._skip_annot()
        t = self.peek()
        if t is None:
            raise oql_error("OQL_UNKNOWN_STEP", "expected a step after `then`",
                            None, None)
        w = t.val.lower() if t.kind == "WORD" else ""
        if w == "group":
            self.next()
            return "split", self._parse_split(entity, n_splits)
        if w == "summarize":
            # `summarize using count, mean FWCI` (oxjob #1555); `with`, `by` and
            # nothing are accepted too. `calculate` is gone (Jason 2026-10-08): it
            # fails like any other word that doesn't start a step. The summary may
            # name what it summarizes (Jason 2026-10-09): `summarize each author
            # using`, `summarize all those works using`
            self.next()
            scope = self._summary_scope = self._parse_summary_scope()
            if self.word_is("using") or self.word_is("with") or self.word_is("by"):
                self.next()
            thing = THING_BY_COLUMN.get(splits[0].column_id) if splits else None
            if (scope is not None and scope[0] == "all" and thing is not None
                    and len(splits) == 1 and (scope[1] or thing) == thing):
                # `summarize all those authors using mean works count`: the authors' own
                # fields, over the combined set (oxjob #1555)
                ent = THING_BY_COLUMN[splits[0].column_id]
                saved, self._entity = self._entity, ent
                try:
                    return "calculate", self._parse_measures(ent, [])
                finally:
                    self._entity = saved
            return "calculate", self._parse_measures(entity, splits or [])
        if w == "sample":
            self.next()
            return "sample", self._parse_sample_step(entity)
        if w == "compare":
            self.next()
            return "compare", self._parse_compare(entity)
        if w == "keep":
            # `keep` is gone (Jason 2026-10-09 18:37 CT: "Drop it"): no map question
            # filters groups on anything but a count, and it was the slow path (oxjob
            # #1555): more conditions on the things a thing-first query started with
            self.next()
            raise oql_error(
                "OQL_NO_KEEP", "`keep` isn't a step",
                "filter on a count in the start: get authors who published more than 5 works "
                "where ...; for any other calculation, download the table and filter it",
                t.pos)
        raise oql_error("OQL_UNKNOWN_STEP", f'"{t.val}" doesn\'t start a step', None,
                        t.pos)

    # -- walks (oxjob #1535) ----------------------------------------------------------
    # `get each <noun> of those works [where ...]` and `get <nouns> of those works`
    # walk out; `get all that <noun>'s works` / `get all those <nouns>' works` walk
    # back. Spec: #1512 work/oql_draft.md "Walk out"; OQO shape: oqo.Walk.

    def _walk_noun(self, want_plural: Optional[bool]):
        """The thing a walk goes to: (entity, plural?) from the next word."""
        from query_translation.walks import NOUNS, ROLE_LINKS, noun_entity
        t = self.peek()
        self._walk_link = None
        if t is not None and t.kind == "WORD" and t.val.lower() == "corresponding":
            # `get each corresponding author of those works` (#1494's log, oxjob #1555)
            nxt = noun_entity(_word_at(self.toks, self.i + 1) or "")
            role = next((c for c, (e, _w) in ROLE_LINKS.items() if nxt and e == nxt[0]), None)
            if role is not None:
                self.next()
                t = self.peek()
                self._walk_link = role
        got = noun_entity(t.val) if t is not None and t.kind == "WORD" else None
        start = getattr(self, "_walk_start", None)
        if got is None and t is not None and t.kind == "WORD" \
                and t.val.lower() in ("work", "works") and start is not None:
            # works aren't walked to: the works these works cite (or that cite them)
            # are a set, written with the relation (oxjob #1535)
            from query_translation.oql_pipeline import render_pipeline_line
            ent, corpus, filters = start
            s = render_pipeline_line(OQO(get_rows=ent, corpus=corpus, filter_rows=filters))
            raise oql_error(
                "OQL_BAD_WALK_NOUN",
                "works aren't walked to; the works these works cite, or the works citing "
                "them, are a set",
                f"for the works they cite: get works where it's cited by works in ({s}) | "
                f"for the works citing them: get works where it cites works in ({s})",
                t.pos)
        if got is None:
            said = t.val if t is not None else "nothing"
            raise oql_error(
                "OQL_BAD_WALK_NOUN",
                f'a walk goes to related things; "{said}" isn\'t one',
                "walk to one of: " + ", ".join(p for _s, p in NOUNS.values()),
                t.pos if t is not None else None)
        self.next()
        ent, is_plural = got
        if want_plural is not None and is_plural != want_plural:
            from query_translation.walks import plural, singular
            fix = (f"get each {singular(ent)} of those works" if not want_plural
                   else f"get {plural(ent)} of those works")
            raise oql_error(
                "OQL_BAD_WALK_NOUN",
                ("`get each` takes one thing at a time: write the singular"
                 if not want_plural else
                 "`get <things> of those works` names the set: write the plural"),
                fix, t.pos)
        return ent

    def _parse_each_start_noun(self) -> str:
        """`get each institution ...`: the singular noun after a starting `each`."""
        t = self.peek()
        if t is not None and t.kind == "WORD" and t.val.lower() in ("work", "works"):
            raise oql_error("OQL_EACH_WORK",
                            "a query about works starts with `get works where ...`",
                            "drop `each`: get works where ...", t.pos)
        return self._walk_noun(want_plural=False)

    def _parse_walk(self, cur: str, cur_each: bool, walks: List[Walk],
                    splits: List[GroupBy]) -> Walk:
        from query_translation.walks import (WALK_LINKS, WHERE_ENTITIES, plural,
                                             possessive, singular)
        t = self.next()   # `get`
        self._skip_annot()
        if splits:
            raise oql_error("OQL_WALK_AFTER_SPLIT",
                            "walk before splitting: a walk follows the whole set of works",
                            "move `get ... of those works` before `group those works by ...`",
                            t.pos)
        if self.word_is("all"):
            # walk back: `get all that author's works` / `get all those authors' works`
            self.next()
            if cur == "works":
                raise oql_error(
                    "OQL_NOTHING_TO_WALK_BACK",
                    "this query holds works; `get all ...'s works` walks back from "
                    "authors, sources or other things",
                    "walk out first: get each author of those works; then get all that "
                    "author's works", t.pos)
            if any(w.to is not None for w in walks):
                raise oql_error("OQL_ONE_WALK_BACK", "a query walks back once",
                                "start a new query from these works", t.pos)
            marker = self.peek()
            m = marker.val.lower() if marker is not None and marker.kind == "WORD" else ""
            if m not in ("that", "those"):
                raise oql_error("OQL_BAD_WALK_BACK", 'expected "that" or "those" after "get all"',
                                f"get all {possessive(cur, cur_each)} works",
                                marker.pos if marker is not None else t.pos)
            self.next()
            owner = self.peek()
            word = owner.val.lower().replace("’", "'") if owner is not None else ""
            want = possessive(cur, cur_each).split(" ", 1)[1].lower()
            if m != ("that" if cur_each else "those") or word != want:
                raise oql_error(
                    "OQL_WRONG_SET",
                    f"this query holds {'each' if cur_each else 'the set of'} "
                    f"{plural(cur) if not cur_each else singular(cur)}"
                    f"{'' if cur_each else ''}; the walk back names them",
                    f"get all {possessive(cur, cur_each)} works",
                    owner.pos if owner is not None else t.pos)
            self.next()
            if not self.word_is("works"):
                nt = self.peek()
                raise oql_error("OQL_BAD_WALK_BACK", "a walk back goes to works",
                                f"get all {possessive(cur, cur_each)} works",
                                nt.pos if nt is not None else t.pos)
            self.next()
            where = self._parse_walk_where("works")
            return Walk(to="works", where=where)
        # walk out
        if cur != "works":
            raise oql_error(
                "OQL_WALK_FROM_THINGS",
                f"this query holds {plural(cur)}; a walk out starts from works",
                f"walk back to their works first: get all {possessive(cur, cur_each)} works",
                t.pos)
        if any(w.to is None for w in walks):
            raise oql_error("OQL_ONE_WALK_OUT",
                            "a query walks out once (for now)",
                            "save the first walk's result as a collection and start a new "
                            "query from it", t.pos)
        each = False
        if self.word_is("each"):
            self.next()
            each = True
        ent = self._walk_noun(want_plural=not each)
        self._skip_annot()
        if self.word_is("of"):
            self.next()
            self._parse_those(cur, required=True)
        where = None
        self._skip_annot()
        if self.word_is("where"):
            if ent not in WHERE_ENTITIES:
                nt = self.peek()
                raise oql_error("OQL_WALK_WHERE_NOT_AVAILABLE",
                                f"{plural(ent)} have no fields of their own to filter on here",
                                "filter the works instead, before the walk", nt.pos)
            where = self._parse_walk_where(ent)
        return Walk(column_id=self._walk_link or WALK_LINKS[ent], each=each, where=where)

    def _parse_walk_where(self, entity: str) -> Optional[FilterType]:
        """`where ...` after a walk: the walked things' own fields."""
        self._skip_annot()
        if not self.word_is("where"):
            return None
        self.next()
        saved = self._entity
        self._entity = entity
        try:
            return self._parse_expr(top=True)
        finally:
            self._entity = saved

    # -- sets defined by a whole query (oxjob #1535) ----------------------------------
    def _parse_subquery(self) -> OQO:
        """`(get works where ...; then get authors of those works)`: a whole query in
        parentheses, parsed on its own. The cursor sits on the `(`."""
        open_tok = self.next()
        depth, j = 1, self.i
        while j < len(self.toks):
            k = self.toks[j].kind
            if k == "LP":
                depth += 1
            elif k == "RP":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if depth:
            raise oql_error("OQL_UNCLOSED_QUERY", "the query in parentheses isn't closed",
                            "add the closing )", open_tok.pos)
        body = self.toks[self.i:j]
        if body and not (body[0].kind == "WORD" and body[0].val.lower() == "get"):
            body = _set_phrase_query(body, open_tok.pos)
        inner = _Parser(body).parse()
        # where the inner query sits in the text, for a fix-it that rewrites it
        self._subquery_span = (open_tok.pos + 1, self.toks[j].pos)
        self.i = j + 1
        return inner

    def _check_query_type(self, column_id: str, inner: OQO, pos):
        """A query in `in (...)` must return the things the field or relation takes:
        `author is in (...)` takes authors, `it cites works in (...)` works."""
        from query_translation.oqo import has_query_value, result_entity
        from query_translation.walks import WALK_LINKS, plural
        from query_translation.oql_pipeline import render_pipeline_line
        if inner.calculate or inner.group_by:
            raise oql_error(
                "OQL_QUERY_SET_RETURNS_NUMBERS",
                "a query in parentheses must return things, not numbers or groups",
                "end it at the step that names the things: drop its `group ...`, "
                "`compare ...` and `summarize using ...` steps", pos)
        if any(has_query_value(f) for f in inner.filter_rows) or any(
                w.where is not None and has_query_value(w.where) for w in inner.walks):
            raise oql_error("OQL_NESTED_QUERY_DEPTH",
                            "a query in parentheses can't hold another one (for now)",
                            "save the inner set as a collection and use it by name", pos)
        from dataclasses import replace as _replace
        from query_translation.walks import possessive
        want = ("works" if column_id in _ROW_SUBJECT_RENDER
                else entity_type_for_column(column_id, self._entity or "works"))
        got = result_entity(inner)
        if want is None or got == want:
            return
        fixes = []   # (reading, the inner query that would fit)
        if inner.get_rows == want and want != "works" and inner.walks:
            # it starts from the right things and walks away from them: stop at them
            fixes.append((f"the {plural(want)} themselves",
                          render_pipeline_line(_replace(inner, walks=[], each=False))))
        elif got == "works" and want in WALK_LINKS and not any(
                w.to is None for w in inner.walks):
            # the usual slip: the works, not their authors
            fixes.append((f"the {plural(want)} of those works", render_pipeline_line(inner)
                          + f"; then get {plural(want)} of those works"))
        elif want == "works" and got in WALK_LINKS and inner.walks:
            last = inner.walks[-1]
            fixes.append(("the works themselves",
                          render_pipeline_line(_replace(inner, walks=inner.walks[:-1]))))
            # inside parentheses a walk is a set: `get authors`, then their works
            as_set = _replace(inner, walks=inner.walks[:-1] + [_replace(last, each=False)])
            fixes.append(("all their works", render_pipeline_line(as_set)
                          + f"; then get all {possessive(got, False)} works"))
        err = oql_error(
            "OQL_QUERY_SET_TYPE",
            f"this takes {plural(want) if want in WALK_LINKS else want}; the query in "
            f"parentheses returns {plural(got) if got in WALK_LINKS else got}",
            None, pos)
        # `parse()` turns these into whole fixed queries (the span is in the text)
        err.inner_fixes = fixes
        err.inner_span = getattr(self, "_subquery_span", None)
        raise err

    def _set_words(self, k: int) -> Optional[int]:
        """At `in` (offset k-1 is `in`): the tokens up to the set's `(`, counted from
        the cursor (`in (` 1, `in set (` 2, `in the set (` 3; `collection` as `set`,
        oxjob #1555), or None."""
        j = k
        if self.word_is("the", k=j) and self.word_is("set", "collection", k=j + 1):
            j += 2
        elif self.word_is("set", "collection", k=j):
            j += 1
        t = self.peek(j)
        if t is not None and t.kind == "ANNOT" and _is_link_text(self.toks, self.i + j):
            return j            # a collection's link: `[Climate topics](col_x)`
        return j if t is not None and t.kind == "LP" else None

    def _link_to_other_kind(self, j: int) -> bool:
        """At a set's start (offset j): a link to something other than works or a
        collection, `get works in [Austria](AT)`, which the sentence reads as a place
        (oxjob #1555, 4 Nov), not as works listed by ID. (`_set_words` checked the link.)
        A link's name is optional, so a bare ID of another kind is one too: the echo
        `get works in (S137773608)` read back as works listed by ID (a 400; 5 Nov)."""
        if self.peek(j).kind == "LP":
            from query_translation.oql_core import IN_LINK_KINDS  # lazy: core imports this module
            k = j + 1
            while self.peek(k) is not None and self.peek(k).kind == "LP":
                k += 1          # `in ((S1) or (S2))`
            t = self.peek(k)
            v = t.val if t is not None and t.kind == "WORD" else ""
            # a bare two-letter word isn't a country link to the sentence (it echoes `(US)'s works`)
            return bool(v) and not _is_entity_id("works", v) and any(
                _is_entity_id(kind, v) for kind in IN_LINK_KINDS if kind != "countries")
        if self.peek(j).kind != "ANNOT":
            return False
        t = self.peek(j + 2)
        v = t.val if t is not None and t.kind == "WORD" else ""
        return bool(v) and not v.startswith("col_") and not _is_entity_id("works", v)

    def _parse_relation_query(self, column: str, negated: bool) -> FilterType:
        """`it cites a work in the set (works where ...)` (oxjob #1555), `it cites works
        in (get works where ...)`: the relation's set of works."""
        k = 0
        if self.word_is("a", "any"):
            k = 1
        if not (self.word_is("work", "works", k=k) and self.word_is("in", k=k + 1)):
            return None
        n = self._set_words(k + 2)
        if n is None:
            return None
        self.i += n
        # a query, a collection of works, or listed works (`_parse_in_set` takes all)
        fld = _entity_resolve_field(_BY_COLUMN[column], self._entity)
        return self._parse_in_set(_ROW_SUBJECT_RENDER[column][2], fld, negated)

    def _parse_those(self, entity: str, required: bool = False):
        """`those <plural noun>` naming the current things; optional on input, and
        when written it must name what the query holds (type check)."""
        noun = _plural_noun(entity)
        if not self.word_is("those"):
            if required:
                t = self.peek()
                raise oql_error("OQL_WRONG_SET", f'expected "those {noun}"',
                                f'write "of those {noun}"', t.pos if t else None)
            return
        t = self.next()
        words = noun.split()
        got = [self.peek(k) for k in range(len(words))]
        if all(g is not None and g.kind == "WORD" and g.val.lower() == w
               for g, w in zip(got, words)):
            self.i += len(words)
            return
        nt = self.peek()
        said = nt.val if nt is not None else ""
        raise oql_error(
            "OQL_WRONG_SET",
            f'this query holds {noun}, not {said}: every step works on the {noun} '
            f'the query started with',
            f'write "those {noun}" (to split {noun} by {said.rstrip("s")}: '
            f'group those {noun} by {said.rstrip("s")})',
            nt.pos if nt is not None else t.pos)

    def _parse_of_those(self, entity: str):
        """Optional `of those <noun>` after a measure."""
        if self.word_is("of") and self.word_is("those", k=1):
            self.next()
            self._parse_those(entity, required=True)

    # -- comparisons (oxjob #1555, Jason 2026-10-08) -------------------------------
    # `compare institution [MIT] versus [Stanford] using count and mean FWCI by year`:
    # the things compared (one group each; the summary row is the whole set), then
    # optional measures (`using ...`, Jason 2026-10-08; `on ...` too, before or after
    # the breakdowns) and breakdowns (`by <field>`, joined `and`).
    # Underneath it's a split: listed values of one field, listed searches of one
    # search field, or a list of conditions; a collection's members with `each`.

    def _parse_published(self, mp) -> FilterType:
        """`published since 2020`, `published after 2020`, `published before 2020`,
        `published through 2024` (`until`, `up to`), `published in 2023` (or a list, or
        `in 2020 or later` / `or earlier`), `published from 2015 through 2024` (`to`,
        `until`), `published between 2015 and 2024`; a full date reads the publication
        date (`published on or after 2021-06-01`), and `added since 2025-01-01` the
        created date. `after` a date is refused as ambiguous (Jason 2026-10-09). The
        year and date forms are the echo; the rest is accepted input (oxjob #1555)."""
        op, n, word = mp                  # word: the field it reads ("year", "date", ...)
        if op == ">" and word != "year":
            raise _after_a_date_error(self.toks[self.i].val.lower(), self.toks, self.i + n,
                                      self.toks[self.i + n].pos)
        fld = _entity_resolve_field(_ALIAS[word], self._entity)
        self._cur_fld = fld
        if self._compare_mode and op not in ("range", "is"):
            # `compare published since 2020 versus 2010`: the next bare value reuses it
            self._compare_prev = (word, fld, op)
        self.i += n
        if op == "range":
            low = self._parse_value_clause(word, fld, ">=")
            if not self.word_is("through", "to", "until", "till", "and"):
                t = self.peek()
                raise oql_error("OQL_BAD_RANGE", "a range needs both ends",
                                "e.g. published from 2015 through 2024", t.pos if t else None)
            self.next()
            high = self._parse_value_clause(word, fld, "<=")
            return BranchFilter("and", [low, high])
        if op == "is":
            if self.word_is("or", k=1) and self.word_is("later", "earlier", k=2):
                later = self.word_is("later", k=2)
                leaf = self._parse_value_clause(word, fld, ">=" if later else "<=")
                self.i += 2
                return leaf
            return self._parse_value_clause(word, fld, "is")
        return self._parse_value_clause(word, fld, op)

    def _match_has_value(self, i: int):
        """`it has a funder`, `it has an SDG`, `it doesn't have a license`, `it has no
        keyword` at token ``i``: whether the field has any value (map cow path, oxjob
        #1555 2026-10-09). -> (Field, has, tokens used) or None. The canonical form
        stays `<field> is not unknown` / `<field> is unknown`. Yes/no flags have their
        own sentences (`oql_bool_phrases`); searches aren't values."""
        def w(k):
            t = self.toks[i + k] if i + k < len(self.toks) else None
            return t.val.lower().replace("\u2019", "'") if t is not None and t.kind == "WORD" else None
        if w(0) != "it":
            return None
        if w(1) == "has" and w(2) == "no":
            has, k = False, 3
        elif w(1) == "has":
            has, k = True, 2
        elif w(1) in ("doesn't", "doesnt") and w(2) == "have":
            has, k = False, 3
        elif w(1) == "does" and w(2) == "not" and w(3) == "have":
            has, k = False, 4
        else:
            return None
        if w(k) in ("a", "an", "any"):
            k += 1
        m = match_field(self.toks, i + k)
        em = None if self._ctx_mode else match_entity_fallback(self.toks, i + k, self._entity)
        if em is not None and (m is None or em[2] > m[2]):
            m = em
        if m is None or m[1].kind in ("bool", "search", "collection"):
            return None
        save = self.i
        self.i = i + k + m[2]
        try:
            if not self._at_condition_end():
                return None
        finally:
            self.i = save
        return _entity_resolve_field(m[1], self._entity), has, k + m[2]

    def _at_condition_end(self) -> bool:
        """Nothing more of this condition follows: the end, `)`, `;`, a connective or a
        step word."""
        t = self.peek()
        return (t is None or t.kind in ("RP", "SEMI", "COMMA")
                or (t.kind == "WORD" and t.val.lower() in (_CONNECTIVES | _COMPARE_STOPS
                                                           | {"then", "group", "sample"}))
                or (self._thing_head and self._at_thing_verb()))

    def _compare_value_start(self, k: int) -> bool:
        """Does a bare value (not a field) start at offset k? A link, a quoted
        string, a number, or a word that isn't a field name."""
        t = self.peek(k)
        if t is None:
            return False
        if _is_link_text(self.toks, self.i + k):
            return True
        if t.kind in ("STRING", "NUMBER"):
            return True
        if t.kind == "LP" and self._compare_prev is not None \
                and self._compare_prev[1].kind == "search":
            return True
        if t.kind == "WORD" and self._compare_prev is not None and self.i + k > 0 \
                and self.toks[self.i + k - 1].kind == "LP" \
                and (self.peek(k + 1) is not None and self.peek(k + 1).kind == "RP"):
            # `versus (BY)`: a lone word in parentheses is a value, even one that is also
            # a step word (Belarus, Indonesia; found by #1744 on an echo with no names)
            return True
        if t.kind == "WORD" and t.val.lower() not in _COMPARE_STOPS \
                and t.val.lower() not in _CONNECTIVES and t.val.lower() != "not" \
                and self._compare_prev is not None:
            # `versus it's cited by a work in the set (...)`: a relation opens a
            # condition of its own (oxjob #1555)
            mrs = match_row_subject(self.toks, self.i + k)
            if (mrs is not None and mrs[2]) or \
                    match_negated_relation(self.toks, self.i + k) is not None:
                return False
            return not self._at_known_field(self.i + k)
        return False

    def _parse_compare(self, entity: str):
        """-> ([GroupBy, ...breakdowns], [Measure] or None)."""
        start = self.peek()
        was = (self._compare_mode, self._compare_prev)
        self._compare_mode, self._compare_prev = True, None
        try:
            if self.word_is("each"):
                self.next()
                first = self._parse_compare_each(entity)
            else:
                items = []
                while True:
                    self._skip_annot()
                    items.append(self._parse_expr())
                    self._skip_annot()
                    if self.peek() is not None and self.peek().kind == "WORD" \
                            and self.peek().val.lower() in _VERSUS:
                        self.next()
                        continue
                    break
                if len(items) < MIN_COMPARE_ITEMS:
                    raise oql_error(
                        "OQL_COMPARE_NEEDS_TWO",
                        "a comparison needs two or more things, separated by versus",
                        "e.g. compare institution [MIT](I63966007) versus "
                        "[Stanford University](I97018004)",
                        start.pos if start else None)
                if len(items) > MAX_LIST_ITEMS:
                    raise oql_error(
                        "OQL_LIST_TOO_LONG",
                        f"a comparison holds more than {MAX_LIST_ITEMS} things",
                        "save them as a collection: compare each institution in the "
                        "collection [name](col_x)", start.pos if start else None)
                first = _compare_split(items)
            splits, measures = [first], None
            self._compare_prev = None
            while True:
                self._skip_annot()
                nt = self.peek()
                if nt is not None and (nt.kind == "COMMA" or self.word_is("and")) \
                        and self.word_is("by", k=1):
                    self.next()
                more = (len(splits) > 1 and nt is not None
                        and (nt.kind == "COMMA" or self.word_is("and"))
                        and not self.word_is("by", k=1) and self._at_known_field(self.i + 1))
                if more:
                    self.next()   # `by year and type`: `by` once for both (#1555)
                if more or self.word_is("by"):
                    if not more:
                        self.next()
                    g = self._parse_split_by(entity)
                    self._skip_annot()
                    if self.word_is("where"):
                        self.next()
                        g = replace(g, where=self._parse_group_where(entity, g))
                    splits.append(g)
                    continue
                if self.word_is("on", "using"):
                    if measures is not None:
                        raise oql_error("OQL_BAD_COMPARE", "the measures are given once",
                                        None, self.peek().pos)
                    self.next()
                    measures = self._parse_measures(entity, splits)
                    continue
                break
            return splits, measures
        finally:
            self._compare_mode, self._compare_prev = was

    @staticmethod
    def _after_compare_measures(t):
        """A step after `compare ... using <measures>`: the measures end the query."""
        return oql_error("OQL_BAD_COMPARE",
                         "a comparison with `using` ends the query",
                         "put every measure after `using` and every breakdown after "
                         "`by`: compare A versus B using count and mean FWCI by year",
                         t.pos)

    def _parse_compare_each(self, entity: str) -> GroupBy:
        """`compare each institution in the collection [Our peers](col_x)`: one group
        per member of a saved collection (Jason 2026-10-08: long lists)."""
        example = "compare each institution in the collection [Our peers](col_abc123)"
        start = self.peek()
        field, fld = self._parse_field()
        self._skip_annot()
        if self.word_is("in"):
            self.next()
        if self.word_is("the"):
            self.next()
        if self.word_is("collection", "set"):
            self.next()
        values = self._parse_value_list(fld)
        if len(values) != 1 or not str(values[0]).startswith("col_"):
            raise oql_error("OQL_BAD_COMPARE",
                            "`compare each` takes the members of one saved collection",
                            f"e.g. {example}; to compare a few, list them: "
                            f"compare {fld.oql} A versus B",
                            start.pos if start else None)
        return GroupBy(column_id=fld.column, values=values)

    # -- thing-first (oxjob #1555, Jason 2026-10-09) ---------------------------------
    # `get authors at [UBC](I141945490) since 2022 where h-index is above 20 who
    # published more than 5 works where ...`: the place and the thing's own conditions,
    # the verb, an optional count, `works`, then the works conditions as for `get works`.

    def _search_goes_on(self) -> bool:
        """A capital AND / OR / NOT right after a search's value, followed by more search
        (a `(...)` group of search words, a quoted phrase, a word that isn't a field)."""
        t = self.peek()
        if t is None or t.kind != "WORD" or t.val not in ("AND", "OR", "NOT"):
            return False
        j = self.i + 1
        if t.val != "NOT" and _word_at(self.toks, j) == "not":
            j += 1                                    # `AND NOT (salmon)`
        n = self.toks[j] if j < len(self.toks) else None
        if n is None:
            return False
        if n.kind == "STRING":
            return True
        if n.kind == "LP":
            k = j + 1
            while k < len(self.toks) and self.toks[k].kind == "LP":
                k += 1
            return not (self._at_known_field(k) or _word_at(self.toks, k) in ("it", "it's", "not"))
        return n.kind == "WORD" and not self._at_known_field(j) \
            and n.val.lower() not in ("it", "it's", "published", "added", "updated", "not")

    def _summarize_each_thing(self) -> Optional[str]:
        """The thing in `summarize each <thing>` at the cursor, when it is one."""
        from query_translation.walks import noun_entity
        if not (self.word_is("summarize") and self.word_is("each", k=1)):
            return None
        got = noun_entity(_word_at(self.toks, self.i + 2) or "")
        return got[0] if got and got[0] in THING_COLUMNS else None

    def _parse_summary_scope(self):
        """`each author`, `all those authors`, `all the works`, `them all`, `all` after
        `summarize`: ("each" | "all", entity or None, position), or None when unsaid."""
        from query_translation.walks import noun_entity
        t = self.peek()
        if self.word_is("each"):
            nt = self.peek(1)
            got = noun_entity(nt.val) if nt is not None and nt.kind == "WORD" else None
            if got is None:
                raise oql_error("OQL_SUMMARY_SCOPE", "expected what each row is after `summarize each`",
                                "e.g. summarize each author using count", t.pos)
            self.i += 2
            return "each", got[0], t.pos
        if self.word_is("them") and self.word_is("all", k=1):
            self.i += 2
            return "all", None, t.pos
        if self.word_is("all"):
            self.next()
            if self.word_is("those", "the", "these"):
                self.next()
            nt = self.peek()
            if nt is not None and nt.kind == "WORD" and nt.val.lower() in ("works", "work"):
                self.next()
                return "all", "works", t.pos
            got = noun_entity(nt.val) if nt is not None and nt.kind == "WORD" else None
            if got is not None:
                self.next()
                return "all", got[0], t.pos
            return "all", None, t.pos
        return None

    def _check_summary_scope(self, scope, cur: str, cur_each: bool, group_by, walks,
                             start: str, start_each: bool):
        """A named summary must name what the query holds: `each author` after a
        thing-first start or `get each author`; `all those works` on works with no
        split; `all those authors` on a set of authors. Returns "walk" when a
        thing-first start is summarized as one set (a walk to the combined set)."""
        from query_translation.walks import plural, singular
        if scope is None:
            return None
        kind, ent, pos = scope
        first = THING_BY_COLUMN.get(group_by[0].column_id) if group_by else None
        if kind == "each":
            if (first == ent and len(group_by) == 1) or (cur_each and cur == ent) \
                    or any(w.each and w.to is None and _walk_entity(w) == ent for w in walks) \
                    or (start_each and start == ent):
                return None
            fix = (f"summarize each {singular(first)} using ..." if first
                   else "summarize using ..." if group_by
                   else f"summarize all those {_plural_noun(cur)} using ...")
            raise oql_error("OQL_SUMMARY_SCOPE",
                            f"this query has no row per {singular(ent)} to summarize",
                            fix, pos)
        # all
        if ent is None:
            ent = first if first else cur
        if not group_by and ent == cur and not cur_each:
            return None
        if first == ent and len(group_by) == 1 and not walks:
            if _has_measure_filter(group_by[0].where):
                raise oql_error(
                    "OQL_SUMMARY_SCOPE",
                    f"a count of works per {singular(ent)} can't filter the whole set of "
                    f"{plural(ent)} yet",
                    f"summarize each {singular(ent)} using ..., or drop the count", pos)
            return "walk"
        raise oql_error("OQL_SUMMARY_SCOPE",
                        f"this query doesn't hold one set of {_plural_noun(ent)} here",
                        (f"summarize each {singular(first)} using ..." if first and len(group_by) == 1
                         else "summarize using ... (after a split, the split says per what)")
                        if group_by else f"summarize all those {_plural_noun(cur)} using ...",
                        pos)

    def _role_ahead(self, entity: str, k: int = 0):
        """`who were (the) corresponding authors of` at offset k: (the role's column, the
        words it takes), or None."""
        if not self.word_is("who", "that", "which", k=k) or not self.word_is("were", "was", "are", "is", k=k + 1):
            return None
        j = k + 2 + (1 if self.word_is("the", k=k + 2) else 0)
        if not self.word_is("corresponding", k=j):
            return None
        noun = _word_at(self.toks, self.i + j + 1) or ""
        col = {"author": "corresponding_author_ids", "authors": "corresponding_author_ids",
               "institution": "corresponding_institution_ids",
               "institutions": "corresponding_institution_ids"}.get(noun)
        if col is None or THING_BY_COLUMN[col] != entity or not self.word_is("of", "on", "for", k=j + 2):
            return None
        return col, j + 3 - k

    def _at_thing_verb(self, k: int = 0) -> bool:
        """`who published`, `that funded`, `with works`, `of works` at offset k: where
        the thing's own conditions end and the works begin."""
        if self._role_ahead("authors", k) is not None \
                or self._role_ahead("institutions", k) is not None:
            return True
        w = _word_at(self.toks, self.i + k)
        if w in ("who", "that", "which"):
            j = k + 1
            while _word_at(self.toks, self.i + j) in _THING_VERB_FILLER:
                j += 1
            return _word_at(self.toks, self.i + j) in _THING_VERBS
        if w in ("with", "of"):
            return self._works_word_ahead(k + 1)
        return False

    def _works_word_ahead(self, k: int) -> bool:
        """`works` at offset k, or after a count (`more than 5 works`)."""
        nw = _number_word_op(self.toks, self.i + k)
        if nw is not None:
            k += nw[1] + 1
        return _word_at(self.toks, self.i + k) in ("works", "work")

    def _thing_first_ahead(self) -> bool:
        """Does this start read `get <things> ... who published works where ...`? A
        top-level `works` (before any `;`) right after a verb, `with`, `of` or a count."""
        depth, prev = 0, None
        for j in range(self.i, len(self.toks)):
            t = self.toks[j]
            if t.kind == "SEMI" and depth == 0:
                return False
            if t.kind == "LP":
                depth += 1
            elif t.kind == "RP":
                depth -= 1
            if t.kind == "ANNOT":
                continue
            if depth == 0 and t.kind == "WORD" and t.val.lower() in ("works", "work") \
                    and prev is not None:
                nxt = _word_at(self.toks, j + 1)
                lead = prev.val.lower() if prev.kind == "WORD" else ""
                if (lead in _THING_LEAD or _NUMBER_RE.match(lead)) and (
                        nxt in (None, "where", "anywhere", "at", "in", "from", "ever")
                        or (j + 1 < len(self.toks)
                            and self.toks[j + 1].kind in ("SEMI", "LP"))):
                    return True
            prev = t
        return False

    def _parse_thing_head(self, entity: str) -> GroupBy:
        """The start of a thing-first query, up to `where` (the works conditions):
        GroupBy(the thing's column, where=its own conditions, ANDed)."""
        from query_translation.walks import plural, singular
        col = THING_COLUMNS[entity]
        g0 = GroupBy(column_id=col)
        parts: List = []
        while True:
            self._skip_annot()
            if self.word_is("ever", "now", "currently") and self.word_is("at", "in", k=1):
                parts.append(self._parse_place_phrase(entity))
                continue
            if self.word_is("not", "never") and self._place_ahead(entity):
                parts.append(self._parse_place_phrase(entity))   # `not at [X] since 2022`
                continue
            neg = 1 if self.word_is("not") else 0
            if self.word_is("in", k=neg) and self.word_is("the", k=neg + 1) \
                    and self.word_is("collection", k=neg + 2):
                # `not in the collection [Our lab](col_x)`: the things' own ids
                self.i += neg + 3
                t0 = self.peek()
                if t0 is not None and t0.kind == "ANNOT":
                    self.next()          # the link's name: a label
                    t0 = self.peek()
                if t0 is not None and t0.kind == "LP":
                    self.next()
                    t0 = self.next()
                    if self.peek() is not None and self.peek().kind == "RP":
                        self.next()
                else:
                    self.next()
                if t0 is None or not str(t0.val).startswith("col_"):
                    raise oql_error("OQL_THING_PLACE", "a collection is named by its id",
                                    "in the collection [Our lab](col_x)",
                                    t0.pos if t0 is not None else None)
                parts.append(LeafFilter("collection", t0.val, "in collection", is_negated=bool(neg)))
                continue
            if self.word_is("at", "in") and not self._works_filler_ahead():
                parts.append(self._parse_thing_place(entity))
                continue
            if self.word_is("where"):
                self.next()
                was, self._thing_head = self._thing_head, True
                try:
                    parts.append(self._parse_group_where("works", g0))
                finally:
                    self._thing_head = was
                continue
            break
        t = self.peek()
        verb = THING_VERBS[entity]
        role = self._role_ahead(entity)
        if role is not None:
            # `who were corresponding authors of works where ...` (#1494's log)
            col, n = role
            self.i += n
            g0 = GroupBy(column_id=col)
        elif self.word_is("who", "that", "which"):
            self.next()
            while _word_at(self.toks, self.i) in _THING_VERB_FILLER:
                self.next()
            if _word_at(self.toks, self.i) not in _THING_VERBS:
                nt = self.peek()
                raise oql_error("OQL_THING_VERB",
                                f"expected what the {plural(entity)} did with the works",
                                f"get {plural(entity)} {verb} works where ...",
                                nt.pos if nt is not None else t.pos)
            self.next()
        elif self.word_is("with", "of"):
            self.next()
        else:
            raise oql_error("OQL_THING_VERB",
                            f'expected "{verb} works where ..." after the {plural(entity)}',
                            f"get {plural(entity)} {verb} works where ...",
                            t.pos if t is not None else None)
        nw = _number_word_op(self.toks, self.i)
        if nw is not None:
            # `who published more than 5 works where ...`: a count of the matching works
            op, n = nw
            self.i += n
            num = self.next()
            if not num.val.isdigit():
                raise oql_error("OQL_BAD_COUNT", "a count of works is a whole number",
                                f"get {plural(entity)} {verb} more than 5 works where ...",
                                num.pos)
            parts.append(MeasureFilter("count", op, int(num.val)))
        if not self.word_is("works", "work"):
            nt = self.peek()
            raise oql_error("OQL_THING_VERB", 'expected "works"',
                            f"get {plural(entity)} {verb} works where ...",
                            nt.pos if nt is not None else None)
        self.next()
        self._skip_works_filler()
        return GroupBy(column_id=col, where=_and_all(parts))

    def _place_ahead(self, entity: str) -> bool:
        """`at [X]`, `in [X]`, `ever at`, `now at` starting a list of things by their own
        record (authors: their affiliations; institutions ...: where they are)."""
        if entity != "authors" and entity not in _THING_IN:
            return False
        k = 1 if self.word_is("ever", "now", "currently", "never") else 0
        if self.word_is("not") and not self.word_is("in", k=1) or (
                self.word_is("not") and self.word_is("in", k=1) and not self.word_is("the", k=2)):
            k = 1 + (1 if self.word_is("ever", "now", "currently", k=1) else 0)
        if not self.word_is("at", "in", k=k) or self.word_is("any", k=k + 1) \
                or self.word_is("the", k=k + 1):
            return False
        return entity == "authors" or self.word_is("in", k=k)

    def _parse_place_phrase(self, entity: str):
        """One place, with `ever` / `now` before it when written; `not at`, `never at`
        (`not ever at`) for the authors whose record doesn't list it (oxjob #1555)."""
        mode, neg = None, False
        if self.word_is("not"):
            self.next()
            neg = True
        if self.word_is("never"):
            self.next()
            neg, mode = True, "ever"
        if self.word_is("ever", "now", "currently"):
            mode = "ever" if self.next().val.lower() == "ever" else "now"
        tree = self._parse_thing_place(entity, ever=mode == "ever", now=mode == "now")
        return _negate(tree) if neg else tree

    def _works_filler_ahead(self) -> bool:
        """`at any institution`, `in any year`: words that say the works may come from
        anywhere, not a place."""
        return self.word_is("any", k=1)

    def _skip_works_filler(self):
        """`works anywhere where`, `works at any institution in any year where`, `works
        (at any institution, in any year) where`: the works may come from anywhere
        and any year, as they always do (accepted, never needed)."""
        while True:
            self._skip_annot()
            if self.word_is("anywhere"):
                self.next()
            elif self.word_is("at", "in", "from") and self.word_is("any", k=1) \
                    and self.word_is("institution", "year", "time", "place", k=2):
                self.i += 3
            elif self.peek() is not None and self.peek().kind == "COMMA" \
                    and self.word_is("in", "at", k=1) and self.word_is("any", k=2):
                self.next()
            elif self.peek() is not None and self.peek().kind == "LP" \
                    and self.word_is("at", "in", k=1) and self.word_is("any", k=2):
                depth, j = 0, self.i
                while j < len(self.toks):
                    if self.toks[j].kind == "LP":
                        depth += 1
                    elif self.toks[j].kind == "RP":
                        depth -= 1
                        if depth == 0:
                            break
                    j += 1
                self.i = j + 1
            else:
                return

    def _parse_thing_place(self, entity: str, ever: bool = False, now: bool = False):
        """`at [UBC](I141945490) since 2022`, `at ([A](I1) or [B](I2)) now`, `ever at
        [UBC]`, `in [Brazil](BR) since 2022` (authors: their own record); `in
        [Asia](Q48)` (institutions, sources, funders, publishers: where they are)."""
        from query_translation.walks import plural
        t = self.next()
        word = t.val.lower()
        if entity == "authors":
            fld = _BY_COLUMN["authorships.institutions.lineage" if word == "at"
                             else "authorships.countries"]
        elif word == "in" and entity in _THING_IN:
            fld = _BY_COLUMN["authorships.countries"]
            k = 0          # the first ID, past `(` and `[name]`: `in ([Europe](Q46) or ...)`
            while (nt := self.peek(k)) is not None and nt.kind in ("LP", "ANNOT"):
                k += 1
            if nt is not None and re.fullmatch(r"(?i)(continents/)?Q\d+", nt.val or ""):
                fld = _BY_COLUMN["authorships.institutions.continent"]
        else:
            raise oql_error(
                "OQL_THING_PLACE",
                f"{plural(entity)} have no place of their own to be {word}",
                ("authors are `at` an institution or `in` a country; institutions, sources, "
                 "funders and publishers are `in` a country or a continent"), t.pos)
        tree = self._parse_value_operand(fld)
        min_years = self._parse_min_years() if entity == "authors" else None
        since, through, mode = ((None, None, "now") if now and entity == "authors"
                                else self._parse_place_years(entity, word, ever))
        if min_years is not None and mode == "now":
            raise oql_error("OQL_THING_PLACE",
                            "`now` is one place; a number of years goes with a period",
                            f"{word} [the place](its ID) in {min_years}+ years since 2022", t.pos)

        def leaf(f):
            if isinstance(f, BranchFilter):
                return replace(f, filters=[leaf(c) for c in f.filters])
            v = f.value
            if entity != "authors":
                column = "continent" if fld.column.endswith("continent") else _THING_IN[entity]
                return replace(f, column_id=column)
            if mode == "now":
                return replace(f, column_id=_AT_NOW[word])
            if mode == "ever" and min_years is None:
                return replace(f, column_id=_AT_EVER[word])
            return AffiliationFilter(_AT_YEARS[word],
                                     str(v).upper() if word == "in" else str(v),
                                     since=since, through=through, is_negated=f.is_negated,
                                     min_years=min_years)
        return leaf(tree)

    def _parse_min_years(self) -> Optional[int]:
        """`in 2+ years`, `for at least 2 years`, `in 2 or more years` after a place:
        the record lists it in at least that many years (oxjob #1555)."""
        k = 1 if self.word_is("in", "for") else 0
        w = _word_at(self.toks, self.i + k) or ""
        n, used = None, 0
        if re.fullmatch(r"\d+\+", w) and self.word_is("years", "year", k=k + 1):
            n, used = int(w[:-1]), k + 2
        elif w == "at" and self.word_is("least", k=k + 1) and (_word_at(self.toks, self.i + k + 2) or "").isdigit() \
                and self.word_is("years", "year", k=k + 3):
            n, used = int(_word_at(self.toks, self.i + k + 2)), k + 4
        elif w.isdigit() and len(w) < 4 and self.word_is("or", k=k + 1) and self.word_is("more", k=k + 2) \
                and self.word_is("years", "year", k=k + 3):
            n, used = int(w), k + 4
        if n is None:
            return None
        self.i += used
        return n

    def _parse_place_years(self, entity: str, word: str, ever: bool):
        """The years after a place: (since, through, mode); mode "now" (the last known
        institution), "ever" (any year: the default, so bare `at [X]` hides no window), or
        "years"."""
        import datetime
        if ever or self.word_is("ever"):
            if not ever:
                self.next()
            return None, None, "ever"
        if entity != "authors":
            return None, None, "place"
        if self.word_is("now", "currently"):
            self.next()
            return None, None, "now"
        y1, y3 = _year_word(self.peek(1)), _year_word(self.peek(3))
        if self.word_is("since") and y1:
            self.i += 2
            return y1, None, "years"
        if self.word_is("from") and y1 and self.word_is("through", "to", "until", k=2) and y3:
            self.i += 4
            return y1, y3, "years"
        if self.word_is("through", "until") and y1:
            self.i += 2
            return None, y1, "years"
        if self.word_is("in") and y1:
            self.i += 2
            return y1, y1, "years"
        if self.word_is("before") and y1:
            self.i += 2
            return None, y1 - 1, "years"
        if self.word_is("after") and y1:
            self.i += 2
            return y1 + 1, None, "years"
        if self.word_is("in") and self.word_is("the", k=1) and self.word_is("last", k=2) \
                and self.peek(3) is not None and self.peek(3).val.isdigit() \
                and self.word_is("years", "year", k=4):
            n = int(self.peek(3).val)
            self.i += 5
            return datetime.date.today().year - n + 1, None, "years"
        return None, None, "ever"

    def _parse_split(self, entity: str, n_splits: int) -> GroupBy:
        self._skip_annot()
        if n_splits and self.word_is("each"):
            # `group each institution's works by year` after a thing-first start
            # (oxjob #1555): the thing's works, split further
            self.next()
            nt = self.peek()
            if nt is not None and nt.kind == "WORD" and re.search(r"(['’]s?)$", nt.val):
                self.next()
            if self.word_is("works", "work"):
                self.next()
        else:
            self._parse_those(entity)
        if self.word_is("again"):
            self.next()
        noun = _plural_noun(entity)
        if self.word_is("by"):
            self.next()
            g = self._parse_split_by(entity)
        elif self.word_is("into"):
            self.next()
            g = self._parse_split_into(entity)
        else:
            t = self.peek()
            raise oql_error("OQL_BAD_SPLIT",
                            f'expected "by" or "into" after "group those {noun}"',
                            f"e.g. group those {noun} by year, or group those {noun} "
                            f"into ((<conditions>), (<conditions>))",
                            t.pos if t else None)
        self._skip_annot()
        if self.word_is("where"):
            self.next()
            g = replace(g, where=self._parse_group_where(entity, g))
        # `group those works by author and by year` (also `, by` and `then by`): more
        # splits in the same step, as a comparison's breakdowns read (oxjob #1555;
        # accepted input, the echo still writes `then, group those works again by`)
        self._more_splits = []
        while True:
            self._skip_annot()
            nt = self.peek()
            last = self._more_splits[-1] if self._more_splits else g
            # `by author and year`, `by year, type, and country`, `and by year`
            lead = 0
            if nt is not None and nt.kind == "COMMA":
                lead = 2 if self.word_is("and", k=1) else 1
            elif self.word_is("and", "then"):
                lead = 1
            by = lead and self.word_is("by", k=lead)
            bare = (lead and not by and last.where is None and last.bins is None
                    and not self.word_is("then") and self._at_known_field(self.i + lead))
            if by or bare:
                self.i += lead + (1 if by else 0)
                m = self._parse_split_by(entity)
                self._skip_annot()
                if self.word_is("where"):
                    self.next()
                    m = replace(m, where=self._parse_group_where(entity, m))
                self._more_splits.append(m)
                continue
            break
        return g

    def _parse_split_by(self, entity: str) -> GroupBy:
        noun = _plural_noun(entity)
        start = self.peek()
        field, fld = self._parse_field()
        self._skip_annot()
        if fld.kind == "search":
            if self.word_is("search"):
                self.next()
            if not self.word_is("in"):
                raise oql_error(
                    "OQL_BAD_SPLIT",
                    f'a search field splits {noun} by a list of searches',
                    f'e.g. group those {noun} by {fld.oql} search in '
                    f'(("machine learning"), ("edge AI" NOT cloud))',
                    start.pos if start else None)
            self.next()
            return GroupBy(column_id=fld.column + ".search",
                           values=self._parse_search_list(fld))
        if self.word_is("in"):
            self.next()
            return GroupBy(column_id=fld.column, values=self._parse_value_list(fld))
        if self.word_is("bins"):
            return GroupBy(column_id=fld.column, bins=self._parse_bins(fld, noun))
        if fld.kind == "num" and fld.is_float:
            raise oql_error(
                "OQL_DECIMAL_NEEDS_BINS",
                f'"{fld.oql}" is a decimal, so it can\'t split {noun} by value',
                f"split it into bins: group those {noun} into {fld.oql} bins at "
                f"(0.5, 1, 2)", start.pos if start else None)
        if fld.kind == "collection":
            raise oql_error("OQL_BAD_SPLIT",
                            f'"{field}" can\'t split {noun} into groups', None,
                            start.pos if start else None)
        return GroupBy(column_id=fld.column)

    def _parse_split_into(self, entity: str) -> GroupBy:
        noun = _plural_noun(entity)
        t = self.peek()
        if t is not None and t.kind == "LP":
            return GroupBy(conditions=self._parse_condition_list(entity))
        field, fld = self._parse_field()
        self._skip_annot()
        if not self.word_is("bins"):
            nt = self.peek()
            raise oql_error(
                "OQL_BAD_SPLIT",
                f'"group those {noun} into" takes bins of a number field or a list '
                f'of conditions',
                f"e.g. group those {noun} into {fld.oql} bins at (1, 10, 100), or "
                f"into ((year <= (2019)), (year >= (2020)))",
                nt.pos if nt else None)
        return GroupBy(column_id=fld.column, bins=self._parse_bins(fld, noun))

    def _list_open(self, what: str, example: str):
        if self.peek() is not None and _is_link_text(self.toks, self.i):
            self.next()         # `[Climate topics](col_x)`: the name is a label
        t = self.peek()
        if t is None or t.kind != "LP":
            raise oql_error("OQL_BAD_LIST", f"expected ( to open the {what}",
                            f"e.g. {example}", t.pos if t else None)
        self.next()
        self._skip_annot()
        return t

    def _list_next(self, what: str, example: str, count: int, open_tok) -> bool:
        """After one list item: True for another item (consumes `,` or `or`), False
        at the closing `)` (consumed)."""
        self._skip_annot()
        t = self.peek()
        if t is not None and (t.kind == "COMMA" or (t.kind == "WORD"
                                                    and t.val.lower() == "or")):
            self.next()
            self._skip_annot()
            if count >= MAX_LIST_ITEMS:
                raise oql_error(
                    "OQL_LIST_TOO_LONG",
                    f"the {what} holds more than {MAX_LIST_ITEMS} items",
                    f"keep it to {MAX_LIST_ITEMS} items; for more, save them as a "
                    f"collection or run several queries", open_tok.pos)
            return True
        if t is not None and t.kind == "RP":
            self.next()
            return False
        raise oql_error("OQL_BAD_LIST",
                        f"items in the {what} are separated by commas",
                        f"e.g. {example}", t.pos if t else None)

    def _parse_value_list(self, fld: "Field") -> List:
        """`in (A, B, C)`: listed values of a split, up to MAX_LIST_ITEMS."""
        example = f"{fld.oql} in (A, B, C)"
        open_tok = self._list_open("list of values", example)
        values: List = []
        while True:
            v = self._parse_scalar(fld)
            if v not in values:
                values.append(v)
            if not self._list_next("list of values", example, len(values), open_tok):
                break
        if any(isinstance(v, str) and v.startswith("col_") for v in values) and len(values) > 1:
            raise oql_error("OQL_BAD_LIST",
                            "a split lists values or names one collection, not both",
                            f"e.g. {fld.oql} in (col_abc123), or {fld.oql} in (A, B)",
                            open_tok.pos)
        return values

    def _parse_search_list(self, fld: "Field") -> List[FilterType]:
        """`search in (("a"), ("b" NOT c))`: one search per group, each a portable
        search string in its own parentheses, up to MAX_SEARCH_OPERATORS each."""
        example = f'{fld.oql} search in (("machine learning"), ("edge AI" NOT cloud))'
        open_tok = self._list_open("list of searches", example)
        items: List[FilterType] = []
        self._cur_fld = fld
        while True:
            t = self.peek()
            if t is None or t.kind != "LP":
                raise oql_error("OQL_BAD_LIST",
                                "each search in the list goes in its own parentheses",
                                f"e.g. {example}", t.pos if t else None)
            start_i = self.i
            item = self._parse_search_value(fld.column)
            n_ops = sum(1 for tk in self.toks[start_i:self.i]
                        if (tk.kind == "WORD" and tk.val.lower() in ("and", "or", "not", "&"))
                        or tk.kind == "BANG")
            if n_ops > MAX_SEARCH_OPERATORS:
                raise oql_error(
                    "OQL_SEARCH_TOO_COMPLEX",
                    f"search {len(items) + 1} in the list uses {n_ops} AND/OR/NOT; "
                    f"the limit is {MAX_SEARCH_OPERATORS} per search",
                    "simplify it, or split it into two searches in the list",
                    t.pos)
            items.append(item)
            if not self._list_next("list of searches", example, len(items), open_tok):
                break
        return items

    def _parse_condition_list(self, entity: str) -> List[FilterType]:
        """`into (<conditions>, <conditions>)`: one group per condition, separated by
        commas (oxjob #1555); each condition in its own parentheses (`into
        ((...), (...))`, the launch form) stays accepted."""
        noun = _plural_noun(entity)
        example = (f"group those {noun} into (institution is [MIT](I63966007), "
                   f"country is [Belgium](BE))")
        open_tok = self._list_open("list of conditions", example)
        conds: List[FilterType] = []
        while True:
            t = self.peek()
            if t is None or t.kind != "LP" or not self._wrapped_condition():
                if t is None or t.kind == "RP":
                    raise oql_error("OQL_BAD_LIST", "a condition group can't be empty",
                                    f"e.g. {example}", t.pos if t else None)
                was, self._in_condition_list = self._in_condition_list, True
                try:
                    conds.append(self._parse_expr(top=True))
                finally:
                    self._in_condition_list = was
                if not self._list_next("list of conditions", example, len(conds),
                                       open_tok):
                    break
                continue
            self.next()
            nt = self.peek()
            if nt is not None and nt.kind == "RP":
                raise oql_error(
                    "OQL_BAD_LIST",
                    "a condition group can't be empty",
                    f"drop it: every grouped result already has a summary of the "
                    f"whole starting set (start from the widest set you compare "
                    f"against), e.g. {example}", nt.pos)
            cond = self._parse_expr(top=True)
            self._expect_rp()
            conds.append(cond)
            if not self._list_next("list of conditions", example, len(conds), open_tok):
                break
        return conds

    def _wrapped_condition(self) -> bool:
        """At a `(` in a list of conditions: does it wrap one whole condition (the
        `into ((...), (...))` form), i.e. is its `)` followed by `,` or the list's
        `)`? Else the `(` opens part of a bare condition (`(A or B) and C`)."""
        depth, j = 0, self.i
        while j < len(self.toks):
            k = self.toks[j].kind
            if k == "LP":
                depth += 1
            elif k == "RP":
                depth -= 1
                if depth == 0:
                    nxt = self.toks[j + 1] if j + 1 < len(self.toks) else None
                    return nxt is None or nxt.kind in ("COMMA", "RP")
            j += 1
        return True

    def _parse_number_group(self, fld: "Field", what: str):
        """A single number, canonically parenthesized: `(10)`."""
        grouped = self._open_scalar_group()
        t = self.peek()
        if t is None or t.kind != "WORD":
            raise oql_error("OQL_BAD_NUMBER", f"expected a number for {what}", None,
                            t.pos if t else None)
        self.next()
        v = _coerce_any_number(t.val, what, t.pos)
        if grouped:
            self._close_scalar_group(f"{what} takes one number", f"e.g. {what} (10)")
        return v

    def _parse_bins(self, fld: "Field", noun: str) -> Dict:
        bt = self.next()  # `bins`
        example = f"group those {noun} into {fld.oql} bins at (1, 10, 100)"
        if fld.kind != "num":
            raise oql_error("OQL_BAD_BINS",
                            f'"{fld.oql}" isn\'t a number, so it can\'t go in bins',
                            f"bins take a number field, e.g. {example}", bt.pos)
        self._skip_annot()
        if self.word_is("at"):
            self.next()
            open_tok = self._list_open("bin edges", example)
            edges: List = []
            while True:
                t = self.peek()
                if t is None or t.kind != "WORD":
                    raise oql_error("OQL_BAD_BINS", "expected a number in the bin edges",
                                    f"e.g. {example}", t.pos if t else open_tok.pos)
                self.next()
                edges.append(_coerce_any_number(t.val, "a bin edge", t.pos))
                if not self._list_next("bin edges", example, len(edges), open_tok):
                    break
            if any(b <= a for a, b in zip(edges, edges[1:])):
                raise oql_error("OQL_BAD_BINS", "bin edges must increase",
                                f"e.g. {example}", open_tok.pos)
            return {"at": edges}
        if self.word_is("of"):
            self.next()
            width = self._parse_number_group(fld, "a bin width")
            if width <= 0:
                raise oql_error("OQL_BAD_BINS", "a bin width must be above 0",
                                f"e.g. group those {noun} into {fld.oql} bins of (10)",
                                bt.pos)
            return {"of": width}
        t = self.peek()
        raise oql_error("OQL_BAD_BINS", 'expected "bins at (...)" or "bins of (...)"',
                        f"e.g. {example}, or bins of (10)", t.pos if t else bt.pos)

    def _parse_measures(self, entity: str, splits=()) -> List[Measure]:
        """`summarize using count, mean FWCI, and percent open access` (commas, `and`,
        or both: the Oxford comma)."""
        measures: List[Measure] = []
        while True:
            m = self._parse_measure(entity, splits)
            if m not in measures:
                measures.append(m)
            self._skip_annot()
            if self.peek() is not None and (self.peek().kind == "COMMA"
                                            or self.word_is("and")):
                comma = self.next().kind == "COMMA"
                self._skip_annot()
                if comma and self.word_is("and"):
                    self.next()
                    self._skip_annot()
                continue
            break
        return measures

    def _parse_measure(self, entity: str, splits=()) -> Measure:
        """One measure. Its field is a field of the measured things (`entity`), even
        inside a group filter, where `self._entity` is the group's entity."""
        noun = _plural_noun(entity)
        t = self.peek()
        w = t.val.lower() if t is not None and t.kind == "WORD" else ""
        named = self._sentence_measure()
        if named is not None:
            self._parse_of_those(entity)
            return named
        if w in ("count", "number"):
            self.next()
            if w == "number" and self.word_is("of") and not self.word_is("those", k=1):
                self.next()   # `number of works`
                self._parse_those_noun_optional(entity)
            else:
                self._parse_of_those(entity)
            return Measure("count")
        if w in _MEASURE_WORDS:
            self.next()
            name = _MEASURE_WORDS[w]
            if name == "percent" and self.word_is("of"):
                self.next()
                self._parse_those(entity, required=True)
                return Measure("percent_of_those")
            saved = self._entity
            self._entity = entity
            try:
                field, fld = self._parse_field()
            finally:
                self._entity = saved
            if name == "percent" and fld.kind != "bool":
                raise oql_error(
                    "OQL_BAD_MEASURE",
                    f'percent takes a yes/no field; "{fld.oql}" isn\'t one',
                    f"e.g. summarize using percent open access; for the share of "
                    f"each {fld.oql}, split by it: group those {noun} by {fld.oql}; "
                    "finally, summarize using share",
                    t.pos)
            # min / max of a date: the earliest / latest (`summarize using max date`)
            if name != "percent" and fld.kind != "num" and not (
                    fld.kind == "date" and name in ("min", "max")):
                raise oql_error(
                    "OQL_BAD_MEASURE",
                    f'{name} takes a number field; "{fld.oql}" isn\'t one',
                    f"e.g. summarize using {name} citation count, or {name} FWCI",
                    t.pos)
            self._parse_of_those(entity)
            return Measure(name, fld.column)
        # A field of a split's own things (`summarize using count, h-index` after `group
        # those works by author`): each group's own value, the same reading a group
        # filter gives a non-calculation field (#1512: other fields belong to the
        # thing itself).
        own = self._group_own_field(entity, splits) if t is not None else None
        if own is not None:
            return own
        # A field where a measure belongs (`summarize using authors count`, `calculate
        # h-index`): say which measure to write, or that it isn't calculated at all.
        if t is not None and t.kind == "WORD":
            m = match_field(self.toks, self.i)
            if m is None:
                m = match_entity_fallback(self.toks, self.i, entity)
            if m is not None and _is_column_of(_entity_resolve_field(m[1], entity).column,
                                               entity):
                spelling, fld, _n = m
                fld = _entity_resolve_field(fld, entity)
                if fld.kind == "num":
                    listing = "" if splits else (
                        f"; or, to list each of the {_plural_noun(entity)} with its "
                        f"{spelling}, drop the summary step (the results show every "
                        f"field and sort by any of them)")
                    raise oql_error(
                        "OQL_BAD_MEASURE",
                        f'"{spelling}" is a field, not a calculation',
                        f"name the calculation: summarize using mean {spelling} (or "
                        f"median, "
                        f"sum, min, max {spelling}){listing}", t.pos)
                if fld.kind == "bool":
                    raise oql_error(
                        "OQL_BAD_MEASURE",
                        f'"{spelling}" is a field, not a calculation',
                        f"name the calculation: summarize using percent {spelling}", t.pos)
            found = [(other, om) for other in ("authors", "institutions", "sources")
                     if other != entity
                     and (om := match_entity_fallback(self.toks, self.i, other)) is not None]
            # a field's own name before another field's alias (`country` is institutions'
            # country, and an alias of authors' institution country)
            found.sort(key=lambda x: _is_column_alias(
                x[0], _entity_resolve_field(x[1][1], x[0]).column, x[1][0]))
            if found:
                other, om = found[0]
                raise oql_error(
                    "OQL_BAD_MEASURE",
                    f'"{om[0]}" belongs to each {other[:-1]}, not to the {noun}, so it '
                    f"isn't calculated",
                    f"split by {other[:-1]} to show it beside each one: group those "
                    f"{noun} by {other[:-1]}; finally, summarize using count and {om[0]}",
                    t.pos)
        raise oql_error(
            "OQL_BAD_MEASURE",
            f'"{t.val if t is not None else ""}" isn\'t a calculation',
            "calculations: count; mean, median, sum, min, max of a number field; "
            "percent of a yes/no field; share (a split's slice)",
            t.pos if t is not None else None)

    def _sentence_measure(self) -> Optional[Measure]:
        """A number named the way the sentence names it where the field words can't say it
        (`share`, `sum of citations`, `percent with a DOI`): one word per concept across
        the two forms (#1589's list, oxjob #1555). Consumes it; None when it isn't one."""
        for words, key in _sentence_measure_words():
            if all(self.word_is(w, k=i) for i, w in enumerate(words)):
                self.i += len(words)
                return Measure(*key)
        return None

    def _group_own_field(self, entity: str, splits) -> Optional[Measure]:
        """A bare field in `summarize using` that belongs to a split's own things (an
        author's h-index) and not to the measured things: Measure("value", column).
        Consumes it; None (nothing consumed) when it isn't one."""
        if self.peek() is None or self.peek().kind != "WORD":
            return None
        m = match_field(self.toks, self.i)
        for g in splits:
            ge = _group_entity(g, entity)
            if ge is None:
                continue
            gm = match_entity_fallback(self.toks, self.i, ge)
            cand = gm if (gm is not None and (m is None or gm[2] >= m[2])) else m
            if cand is None:
                continue
            spelling, fld, n = cand
            col = _entity_resolve_field(fld, ge).column
            if not _is_column_of(col, ge) or fld.kind in ("search", "collection"):
                continue
            # a number or a yes/no field of the group's own, and not also a field of the
            # measured things (`citation count` is both: it needs `mean` / `sum`; `DOAJ`
            # beside sources needs `percent`)
            also_measured = _is_column_of(_entity_resolve_field(fld, entity).column, entity)
            if fld.kind in ("num", "bool") and also_measured:
                continue
            # a name, code or text (`last known institution` beside authors, `country`
            # beside institutions): never calculated, so only the group's own value fits
            # (the map's cow path, oxjob #1555 2026-10-09)
            self.i += n
            return Measure("value", col)
        return None

    def _parse_those_noun_optional(self, entity: str):
        """`number of works` (no `those`): accept the plural noun."""
        words = _plural_noun(entity).split()
        got = [self.peek(k) for k in range(len(words))]
        if all(g is not None and g.kind == "WORD" and g.val.lower() == w
               for g, w in zip(got, words)):
            self.i += len(words)

    def _parse_sample_step(self, entity: str):
        """`sample (100) of those works [with seed (42)]`."""
        grouped = self._open_scalar_group()
        n, seed = self._parse_sample()
        if grouped:
            self._close_scalar_group("a sample takes one number", "e.g. sample (100)")
        self._parse_of_those(entity)
        if self.word_is("with") and self.word_is("seed", k=1):
            self.next()
        if self.word_is("seed"):
            self.next()
            g2 = self._open_scalar_group()
            st = self.peek()
            if st is None or st.kind not in ("WORD", "STRING"):
                raise oql_error("OQL_BAD_SAMPLE", "expected a seed value",
                                "e.g. with seed (42)", st.pos if st else None)
            self.next()
            seed = st.val
            if g2:
                self._close_scalar_group("a seed is one value", "e.g. with seed (42)")
        return n, seed

    # -- group filters ------------------------------------------------------------
    def _parse_group_where(self, entity: str, g: GroupBy) -> FilterType:
        """`where` after a split: calculations on each group's works (`count of
        those works > (10)`) and the group's own fields (`h-index > (20)`,
        `that author is not in (...)`, `co-author is not (...)`)."""
        group_entity = _group_entity(g, entity)
        saved_entity, saved_ctx = self._entity, self._group_ctx
        self._group_ctx = {"entity": entity, "group_entity": group_entity,
                           "split": g}
        if group_entity is not None:
            self._entity = group_entity
        try:
            cond = self._parse_expr(top=True)
        finally:
            self._entity, self._group_ctx = saved_entity, saved_ctx
        return cond

    def _parse_group_clause(self) -> Optional[FilterType]:
        """A group-filter clause that isn't an ordinary own-field clause: a measure
        condition, `that <noun> ...`, `co-author ...`, `collaborator ...`. None to
        fall through to an ordinary clause on the group entity's own fields."""
        gctx = self._group_ctx
        entity, group_entity = gctx["entity"], gctx["group_entity"]
        noun = _plural_noun(entity)
        t = self.peek()
        w = t.val.lower() if t is not None and t.kind == "WORD" else ""
        if w in ("count", "number") or w in _MEASURE_WORDS:
            m = self._parse_measure(entity)
            if m.measure == "percent_of_those":
                raise oql_error(
                    "OQL_BAD_GROUP_FILTER",
                    "a group filter can't test the share",
                    f"filter on the count instead: count of those {noun} > (N)", t.pos)
            op = self._parse_operator()
            if op not in (">", ">=", "<", "<=", "is", "isnot"):
                raise oql_error("OQL_BAD_GROUP_FILTER",
                                "a calculation is compared with a number",
                                f"e.g. count of those {noun} > (10)", t.pos)
            v = self._parse_number_group(None, "a calculation")
            return MeasureFilter(measure=m.measure, column_id=m.column_id,
                                 operator="is" if op == "isnot" else op, value=v,
                                 is_negated=(op == "isnot"))
        singular = _singular_noun(group_entity) if group_entity else None
        if singular and w != "that":
            # `author is not in (...)` on author groups can only mean each group's
            # own author: read it as `that author is not in (...)`
            words = singular.lower().split()
            got = [self.peek(k) for k in range(len(words) + 1)]
            if all(x is not None and x.kind == "WORD" and x.val.lower() == y
                   for x, y in zip(got, words + ["is"])):
                self.i += len(words)
                return self._parse_group_set_clause(
                    f"that {singular}", "ids.openalex", group_entity, allow_collection=True)
        if w == "that":
            self.next()
            if group_entity is None:
                raise oql_error(
                    "OQL_BAD_GROUP_FILTER",
                    "these groups aren't things with their own ids",
                    f"filter by a calculation, e.g. count of those {noun} > (10)", t.pos)
            words = singular.lower().split()
            got = [self.peek(k) for k in range(len(words))]
            if not all(x is not None and x.kind == "WORD" and x.val.lower() == y
                       for x, y in zip(got, words)):
                nt = self.peek()
                raise oql_error("OQL_BAD_GROUP_FILTER",
                                f'these groups are {_plural_noun(group_entity)}',
                                f'write "that {singular}"', nt.pos if nt else t.pos)
            self.i += len(words)
            return self._parse_group_set_clause(
                f"that {singular}", "ids.openalex", group_entity, allow_collection=True)
        if w in ("co-author", "coauthor", "co-authors", "coauthors"):
            if group_entity != "authors":
                raise oql_error("OQL_BAD_GROUP_FILTER",
                                "co-author tests authors' co-authorship",
                                f"split by author first: group those {noun} by author "
                                f"where co-author is not (A...)", t.pos)
            self.next()
            return self._parse_group_set_clause("co-author", "co_author", "authors")
        if w in ("collaborator", "collaborators"):
            if group_entity != "institutions":
                raise oql_error("OQL_BAD_GROUP_FILTER",
                                "collaborator tests institutions' co-authorship",
                                f"split by institution first: group those {noun} by "
                                f"institution where collaborator is not (I...)", t.pos)
            self.next()
            return self._parse_group_set_clause("collaborator", "collaborator",
                                                "institutions")
        if group_entity is None:
            what = _split_label(gctx["split"])
            raise oql_error(
                "OQL_BAD_GROUP_FILTER",
                f"{what} groups have no fields of their own to filter on",
                f"filter by a calculation (count of those {noun} > (10)), or narrow "
                f"the {noun} in the first step: get {noun} where ...",
                t.pos if t is not None else None)
        return None

    def _parse_group_set_clause(self, subject: str, column: str, value_entity: str,
                                allow_collection: bool = False) -> FilterType:
        """`<subject> is [not] (A or B)` / `is [not] in (A, B)` / `is [not] in
        (col_x)` on a group-filter relation or the group's own id."""
        t = self.peek()
        op = self._parse_operator()
        if op in ("incoll", "nincoll"):
            op = "is" if op == "incoll" else "isnot"
        if op not in ("is", "isnot"):
            raise oql_error("OQL_BAD_GROUP_FILTER", f'"{subject}" takes is / is not',
                            f"e.g. {subject} is not (...)", t.pos if t else None)
        negated = op == "isnot"
        fld = Field(column=column, kind="id", oql=subject)
        self._skip_annot()
        if self.word_is("in"):
            self.i += self._set_words(1) or 1    # `in the set (` (oxjob #1555)
            example = f"{subject} is in (A, B)"
            open_tok = self._list_open("set", example)
            values: List = []
            while True:
                v = self._parse_scalar(fld)
                if v not in values:
                    values.append(v)
                if not self._list_next("set", example, len(values), open_tok):
                    break
        else:
            tree = self._parse_grouped_operand(lambda: self._parse_value_operand(fld),
                                               implicit_and=False)
            if tree is None:
                values = [self._parse_scalar(fld)]
            else:
                return _negate(tree) if negated else tree
        cols = [v for v in values if isinstance(v, str) and v.startswith("col_")]
        if cols:
            if not allow_collection or len(values) > 1:
                raise oql_error("OQL_BAD_LIST",
                                f'"{subject}" takes a list of ids'
                                + (" or one collection" if allow_collection else ""),
                                f"e.g. {subject} is in (A, B)", t.pos if t else None)
            return LeafFilter("collection", cols[0], "in collection", is_negated=negated)
        leaves = [LeafFilter(column, v, "is") for v in values]
        tree = leaves[0] if len(leaves) == 1 else BranchFilter("or", leaves)
        return _negate(tree) if negated else tree


# Pipeline limits (oxjob #1530; Jason, 2026-10-03).
MAX_SPLITS = 3
MAX_LIST_ITEMS = 100
MAX_SEARCH_OPERATORS = 5

# Measure words -> OQO measure. `count` is handled on its own.
_MEASURE_WORDS = {
    "mean": "mean", "average": "mean", "median": "median", "sum": "sum",
    "min": "min", "minimum": "min", "max": "max", "maximum": "max",
    "percent": "percent",
}


@functools.lru_cache(maxsize=1)
def _sentence_measure_words():
    """[(words, (measure, column))], longest first: the sentence's names for numbers that
    the field words don't read (`share`, `sum of citations`, `percent with a DOI`)."""
    from query_translation.oql_core import NAME_MEASURES   # lazy: oql_core imports this module
    names = {n: k for n, k in NAME_MEASURES.items()
             if k[0] not in ("value", "count") and (n == "share" or " of " in n or " with " in n)}
    return sorted(((tuple(n.split()), k) for n, k in names.items()), key=lambda x: -len(x[0]))


# -- thing-first (oxjob #1555, Jason 2026-10-09) -----------------------------------
# `get authors at [UBC](I141945490) since 2022 who published works where ...`: a split of
# works by the thing, with a filter on the thing's own record, written thing first.
# Every split by one of these things echoes this way ("it's important to be
# consistent"); the column each one splits works by, as `group those works by <noun>`:
THING_COLUMNS = {"authors": "authorships.author.id",
                 "institutions": "authorships.institutions.lineage",
                 "sources": "primary_location.source.id",
                 "publishers": "primary_location.source.host_organization_lineage",
                 "funders": "funders.id",
                 "countries": "authorships.countries",
                 "topics": "primary_topic.id"}
THING_BY_COLUMN = {c: e for e, c in THING_COLUMNS.items()}
# a role on the works splits by the same things (`group those works by corresponding
# author`): `get authors who were corresponding authors of works where ...`
THING_ROLE_VERBS = {"corresponding_author_ids": "who were corresponding authors of",
                    "corresponding_institution_ids": "that were corresponding institutions of"}
THING_BY_COLUMN.update({"corresponding_author_ids": "authors",
                        "corresponding_institution_ids": "institutions"})
# the echo's verb per thing (any of _THING_VERBS, `with` or `of` reads the same)
THING_VERBS = {"authors": "who published", "institutions": "that published",
               "sources": "that published", "publishers": "that published",
               "funders": "that funded", "countries": "that published", "topics": "of"}
_THING_VERBS = {"published", "publish", "publishes", "wrote", "write", "writes", "authored",
                "author", "authors", "funded", "fund", "funds", "have", "has", "had",
                "produced", "produce", "produces", "cover", "covers", "covered", "include",
                "includes", "included", "hold", "holds", "contributed", "co-authored"}
_THING_LEAD = _THING_VERBS | {"with", "of"}
_THING_VERB_FILLER = ("ever", "have", "has", "also", "all")   # `who have also published`
# `at [UBC]` with no years: any year in the record. OQL hides no assumptions (Jason
# 2026-10-12, reversing the five-year default of 2026-10-09); `ever at` stays accepted
# the author's record (`at` institutions, `in` countries): with years, now, ever
_AT_NOW = {"at": "last_known_institutions.lineage", "in": "last_known_institutions.country_code"}
_AT_EVER = {"at": "affiliations.institution.lineage", "in": "affiliations.institution.country_code"}
_AT_YEARS = _AT_EVER
# a place in a thing's own record: its country column (each has a `continent` column too);
# the echo writes these as `in [X]` (oql_core._own_place)
_THING_IN = {"institutions": "country_code", "sources": "country_code", "funders": "country_code",
             "publishers": "country_codes"}


def _is_column_alias(entity: str, column: str, spelling: str) -> bool:
    """Is `spelling` one of the registry's input aliases for `column` (not its name)?"""
    from core.display_names import DISPLAY_NAME_OVERRIDES
    aliases = DISPLAY_NAME_OVERRIDES.get(entity, {}).get(column, {}).get("aliases") or []
    return spelling.lower() in {a.lower() for a in aliases}


def _walk_entity(w) -> Optional[str]:
    from query_translation.walks import entity_for_link
    return entity_for_link(w.column_id) if w.column_id else None


def _has_measure_filter(node) -> bool:
    if isinstance(node, MeasureFilter):
        return True
    if isinstance(node, BranchFilter):
        return any(_has_measure_filter(c) for c in node.filters)
    return False


def _year_word(t) -> Optional[int]:
    return int(t.val) if t is not None and t.kind == "WORD" and _YEAR_RE.match(t.val) else None


def _and_all(parts) -> Optional[FilterType]:
    """The parts ANDed into one flat tree (None parts skipped); None when there are none."""
    flat = [p for f in parts if f is not None
            for p in (_flatten_and(f) if isinstance(f, BranchFilter) and f.join == "and"
                      and not f.is_negated else [f])]
    return None if not flat else flat[0] if len(flat) == 1 else BranchFilter("and", flat)


def _is_column_of(column: str, entity: str) -> bool:
    """Is `column` a property of `entity` (works have no h-index)? True when the
    registry can't say."""
    try:
        from core.properties import ENTITY_PROPERTIES, resolve_entity_key
        props = ENTITY_PROPERTIES.get(resolve_entity_key(entity))
        return props is None or column in props
    except Exception:
        return True


def _plural_noun(entity: Optional[str]) -> str:
    """The plural noun for an entity in `those <noun>`: `works`, `source types`."""
    return (entity or "works").replace("-", " ")


def _singular_noun(entity: str) -> str:
    """The singular noun for `that <noun>`: the registry's singular name."""
    try:
        from core.entities import get_entity_type
        et = get_entity_type("work-types" if entity == "types" else entity)
        if et is not None and et.display_name_singular:
            return et.display_name_singular
    except Exception:  # pragma: no cover - registry unavailable
        pass
    return entity[:-1] if entity.endswith("s") else entity


def _group_entity(g: GroupBy, entity: str) -> Optional[str]:
    """The entity the groups of split `g` are, when they are things with their own
    records (authors, institutions, ...); None for years, bins, conditions,
    searches and yes/no groups."""
    if g.column_id is None or g.bins is not None or g.conditions is not None:
        return None
    if g.column_id.endswith(".search"):
        return None
    et = entity_type_for_column(g.column_id, entity)
    if et in VALID_ENTITY_TYPES and et != "oa-statuses":
        return et
    if et == "work-types":
        return "types"
    return None


def _split_label(g: GroupBy) -> str:
    if g.conditions is not None:
        return "condition"
    if g.bins is not None:
        return "bin"
    if g.column_id and g.column_id.endswith(".search"):
        return "search"
    return _oql_field(g.column_id)[0] if g.column_id else "these"


def _coerce_any_number(val: str, what: str, pos):
    try:
        return int(val)
    except ValueError:
        try:
            return float(val)
        except ValueError:
            raise oql_error("OQL_BAD_NUMBER", f'"{val}" is not a number for {what}',
                            "", pos)


def _flatten_and(branch: BranchFilter) -> List[FilterType]:
    """Flatten an AND tree into a flat operand list (descend AND-branches; stop
    at OR-branches, negated branches, and leaves)."""
    out: List[FilterType] = []
    for f in branch.filters:
        if isinstance(f, BranchFilter) and f.join == "and" and not f.is_negated:
            out.extend(_flatten_and(f))
        else:
            out.append(f)
    return out


def _negate(f: FilterType) -> FilterType:
    if isinstance(f, LeafFilter):
        return LeafFilter(f.column_id, f.value, f.operator, is_negated=not f.is_negated)
    if isinstance(f, (MeasureFilter, AffiliationFilter, AuthorshipFilter)):
        return replace(f, is_negated=not f.is_negated)
    return BranchFilter(f.join, f.filters, is_negated=not f.is_negated)


def _precedence_tree(operands: List[FilterType], conns: List[str]) -> FilterType:
    """Combine a flat operand sequence joined by `and`/`or` connectives into a
    tree honoring the standard boolean precedence **AND binds tighter than OR**
    (`not` already binds tightest — it's a prefix operator handled at the operand
    level). `conns[i]` is the connective between `operands[i]` and `operands[i+1]`;
    `len(conns) == len(operands) - 1`.

    This is the same precedence Web of Science, Scopus (since early 2026), boolean
    algebra, and every programming language use — so OQL never throws on a mixed
    `and`/`or` level; it groups it. The canonical render makes the grouping
    explicit with parentheses (a nested AND group inside the top-level OR is
    rendered parenthesized), so the structure is never left to the reader's head.

    A pure-AND or pure-OR sequence collapses to a single flat `BranchFilter`
    (no nesting, no added parens) — identical to the pre-precedence behavior.
    """
    if not conns:
        return operands[0]
    # Split the sequence at every `or`: each maximal `and`-joined run becomes one
    # OR-operand. (Implicit-AND units from a value/search group arrive already
    # grouped as one operand; AND is associative, so treating them as a single
    # AND-precedence operand is equivalent.)
    or_groups: List[List[FilterType]] = [[operands[0]]]
    for conn, operand in zip(conns, operands[1:]):
        if conn == "or":
            or_groups.append([operand])
        else:  # "and"
            or_groups[-1].append(operand)
    and_nodes = [grp[0] if len(grp) == 1 else BranchFilter(join="and", filters=grp)
                 for grp in or_groups]
    if len(and_nodes) == 1:
        return and_nodes[0]
    return BranchFilter(join="or", filters=and_nodes)


# oxjob #1260: mirrors core/search.py (ANALYZER_SPLIT_RE / analyzer_subtokens /
# wildcard_prefix_len) — duplicated because this module must import without the
# Flask/ES stack (tests/oql runs in a bare venv). The standard tokenizer splits a
# hyphen/slash token (`e-cigarette` -> `e`, `cigarette`; verified with `_analyze` on
# works-v34) and keeps mid-token `'`/`.`/`_` (`don't`, `1.5`, `pre_print`). The engine
# compiles a split wildcard token as adjacent sub-rules (match `e` + prefix
# `cigarette`), so the prefix that matters is the run right before the `*`.
_ANALYZER_SPLIT_RE = re.compile(r"[^\w*?'.\u2019]+")


def _analyzer_subtokens(word: str) -> List[str]:
    return [p for p in _ANALYZER_SPLIT_RE.split(word) if re.search(r"[\w*?]", p)]


def _wildcard_prefix_len(word: str) -> int:
    m = re.search(r"(\w*)\*", word)
    return len(m.group(1)) if m else 0


def _validate_wildcards(word: str, pos: int):
    if "*" not in word and "?" not in word:
        return
    if word[0] in "*?":
        raise oql_error("OQL_LEADING_WILDCARD",
                       f'leading wildcard "{word}" is not supported (too expensive)',
                       'anchor the wildcard with leading characters, e.g. cycle*', pos)
    star = word.find("*")
    if star > 0:
        # >=3 word chars immediately before the * — measured on the run the engine
        # actually expands, not from the token start: `e-cigarette*` is a prefix on
        # `cigarette` (fine), `covid-19*` a prefix on `19` (too short). Same rule as
        # core/search.py::_validate_wildcard_token (oxjob #1260; the old from-the-start
        # count rejected every hyphenated term with a short first part).
        if _wildcard_prefix_len(word) < 3:
            parts = _analyzer_subtokens(word)
            if len(parts) > 1:
                wild = next((p for p in parts if "*" in p), parts[-1])
                listed = ", ".join(f'"{p}"' for p in parts)
                raise oql_error("OQL_SHORT_WILDCARD_PREFIX",
                               f'the search engine splits "{word}" into the words '
                               f'{listed}, so the * applies only to "{wild}", which '
                               f'needs at least 3 leading characters',
                               'use a longer prefix before the *, e.g. abc*, or drop '
                               'the wildcard', pos)
            raise oql_error("OQL_SHORT_WILDCARD_PREFIX",
                           f'wildcard needs at least 3 leading characters: "{word}"',
                           'add characters before the *, e.g. abc*', pos)
    q = word.find("?")
    if q != -1:
        if q == 0 or not (word[q - 1].isalnum()):
            raise oql_error("OQL_LEADING_WILDCARD",
                           f'"?" needs a character before it: "{word}"',
                           'e.g. wom?n', pos)


# oxjob #355 perf guard: cap prefix-expansion cost inside one ES `intervals` query
# (adjacency, single-phrase proximity, or binary proximity). Two short prefix-wildcards
# multiply postings expansion (live: `"pro* pro*"` ~265ms vs ~45ms once each prefix is
# >=4 chars). Mirrors core/search.py::_validate_wildcard_budget so OQL and the raw API
# reject identically. A lone wildcard is untouched (keeps #337's >=3-char floor).
MAX_WILDCARDS_PER_INTERVALS = 2
MULTI_WILDCARD_MIN_PREFIX = 4


def _validate_wildcard_budget(words: List[str], pos: int):
    wild = [w for w in words if "*" in w or "?" in w]
    if len(wild) <= 1:
        return
    if len(wild) > MAX_WILDCARDS_PER_INTERVALS:
        raise oql_error("OQL_TOO_MANY_WILDCARDS",
                       f'at most {MAX_WILDCARDS_PER_INTERVALS} wildcards are allowed in '
                       f'one phrase or proximity search (this has {len(wild)})',
                       'remove a wildcard, or split into separate searches', pos)
    for w in wild:
        # Only a trailing-`*` prefix drives multiplicative expansion; require a longer
        # anchor for it when a second wildcard is present.
        if w.endswith("*") and w.count("*") == 1 and "?" not in w:
            # Anchor = the run before the `*` after any analyzer split (`x-ray*` expands
            # `ray`, not `x-ray`) — mirrors core/search.py (oxjob #1260).
            if _wildcard_prefix_len(w) < MULTI_WILDCARD_MIN_PREFIX:
                raise oql_error("OQL_MULTI_WILDCARD_SHORT_PREFIX",
                               f'with two wildcards in one phrase or proximity search, '
                               f'each * needs at least {MULTI_WILDCARD_MIN_PREFIX} '
                               f'leading characters (for performance): "{w}"',
                               'use a longer prefix (e.g. abcd*) or drop a wildcard', pos)


def parse(oql: str) -> OQO:
    """OQL text -> OQO. Raises OQLError (with .code/.fixit) on any error case."""
    toks = lex(oql)
    if not toks:
        raise oql_error("OQL_EMPTY", "empty query", 'e.g. "works where year >= (2020)"')
    p = _Parser(toks)
    try:
        oqo = p.parse()
    except OQLError as e:
        _whole_query_fixit(e, oql)
        raise
    return oqo


def _whole_query_fixit(e: OQLError, oql: str):
    """A set of the wrong type (oxjob #1535): the fix-it carries the whole fixed
    query, one per plausible reading, so an agent can run it as is."""
    fixes = getattr(e, "inner_fixes", None)
    span = getattr(e, "inner_span", None)
    if not fixes or not span:
        return
    a, b = span
    wholes = [(reading, oql[:a] + inner + oql[b:]) for reading, inner in fixes]
    e.fixit = " | ".join(f"for {r}: {q}" for r, q in wholes)
    e.args = (f"[{e.code}] {e.message}  Fix: {e.fixit}",)


def parse_collecting(oql: str) -> Tuple[Optional[OQO], List[OQLError]]:
    """OQL text -> (OQO_or_None, [OQLError, ...]) collecting EVERY clause-level parse
    error instead of failing on the first (the editor `/validate` path; oxjob #363).

    The strict ``parse()`` above is unchanged — recovery lives entirely behind the
    parser's ``_recover_mode`` flag, branched only at the operand and list-element
    boundaries. A clean parse returns ``(oqo, [])``; an empty input or a lexer error
    (unterminated string/annotation — there are no tokens to recover across) returns
    a single diagnostic, matching ``parse()``'s first-error for those cases."""
    try:
        toks = lex(oql)
    except OQLError as e:
        return None, [e]
    if not toks:
        return None, [oql_error("OQL_EMPTY", "empty query",
                                'e.g. "works where year >= (2020)"')]
    return _Parser(toks).parse_collecting()


# ---------------------------------------------------------------------------
# Same-type collection subject (oxjob #1524)
# ---------------------------------------------------------------------------
# The `collection` column's subject is the queried entity's singular name, from the
# entity registry (`displayNameSingular`, what the website's "<Entity> is in
# collection" label uses): `locations where location is in collection (col_x)`.
# Unknown entity -> "work", the curated word.
def _collection_subject(entity: Optional[str]) -> str:
    if entity:
        try:
            from core.entities import get_entity_type
            # OQL and the URL call work types `types`; the registry, `work-types`.
            et = get_entity_type("work-types" if entity == "types" else entity)
            if et is not None and et.display_name_singular:
                return et.display_name_singular
        except Exception:  # pragma: no cover - registry unavailable
            pass
    return _BY_COLUMN["collection"].oql


def _collection_subject_len(toks, i: int, entity: Optional[str]) -> int:
    """How many words at `i` spell the queried entity's collection subject, when
    `is [not] in collection` follows them; else 0. Case-insensitive."""
    if not entity:
        return 0
    words = _collection_subject(entity).lower().split()
    n = len(words)
    got = toks[i:i + n]
    if len(got) < n or any(t.kind != "WORD" or t.val.lower() != w for t, w in zip(got, words)):
        return 0
    rest = [t.val.lower() for t in toks[i + n:i + n + 5] if t.kind == "WORD"]
    # `is [not] in [the] collection`: the echo (`oql`, `x_new_oql`) writes `the`, and
    # without this `get countries where country is in the collection (col_x)` read
    # `country` as the works column and 400ed (oxjob #2678)
    if rest[:2] == ["is", "not"]:
        rest = ["is"] + rest[2:]
    if rest[:3] == ["is", "in", "the"]:
        rest = ["is", "in"] + rest[3:]
    if rest[:3] == ["is", "in", "collection"]:
        return n
    return 0


# ---------------------------------------------------------------------------
# Renderer  (OQO -> canonical OQL text)
# ---------------------------------------------------------------------------
def _oql_field(column: str) -> Tuple[str, str]:
    """Return (oql_field_name, mode) for a column_id. mode in '', 'exact', 'semantic'."""
    mode = ""
    base = column
    if column.endswith(".search.semantic"):
        mode = "semantic"; base = column[: -len(".search.semantic")]
    elif column.endswith(".search.exact"):
        mode = "exact"; base = column[: -len(".search.exact")]
    elif column.endswith(".search"):
        base = column[: -len(".search")]
    # Entity-aware SEARCH word (#611 follow-up): on a non-works entity a search
    # column renders its per-entity registry word when that word safely
    # round-trips (authors `default.search` → "name"). Everything else keeps the
    # frozen entity-blind behavior (works words, tiers, raw ids).
    if base != column:
        ent = _RENDER_ENTITY.get()
        if ent and ent != "works":
            w = _entity_search_word(ent, base + ".search")
            if w:
                return w, mode
    # Entity-aware word for every other field (oxjob #1555): on a non-works entity the
    # registry's own name when it parses back to the same column (`subfield`, not
    # `topics.subfield.id`, on authors; `country`, not `country code`, on institutions)
    if base == column:
        ent = _RENDER_ENTITY.get()
        if ent and ent != "works":
            w = _entity_word(ent, column)
            if w:
                return w, mode
    # Prefer the leaf's REAL (mode-encoded) column, then the base — and prefer a
    # search-kind Field: the bare base id may now belong to a distinct non-search
    # column (#799: `raw_affiliation_strings` -> "exact raw affiliation").
    cands = [_BY_COLUMN.get(column), _BY_COLUMN.get(base)]
    fld = next((c for c in cands if c is not None and c.kind == "search"), None) \
        or next((c for c in cands if c is not None), None)
    name = fld.oql if fld else base
    return name, mode


# The entity whose OQO is currently being rendered — set for the extent of
# `_build_tree` (a ContextVar: render runs inside threaded Flask workers).
# `_oql_field` is called many helpers deep with no room to thread a parameter;
# this is the one sanctioned side-channel. (#611 follow-up)
_RENDER_ENTITY: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar(
    "oql_render_entity", default=None)

# (entity, column_id) -> render word or None (None = fall through to the
# entity-blind path). Word must NOT be shadowed by a curated `_ALIAS` spelling
# (curated wins length-ties at parse) and must reparse via the entity fallback
# to this same column — else rendering it would break the round-trip.
_ENTITY_SEARCH_WORD_CACHE: Dict[Tuple[str, str], Optional[str]] = {}


def _entity_search_word(entity: str, cid: str) -> Optional[str]:
    key = (entity, cid)
    if key not in _ENTITY_SEARCH_WORD_CACHE:
        word = None
        try:
            from core.properties import get_entity_properties
            props = get_entity_properties(entity) or {}
            prop = props.get(cid)
            if prop is not None:
                base = cid[: -len(".search")]
                base_prop = props.get(base)
                # Candidate order: the BASE column's label first (`display_name`
                # is labeled 'name' on every non-works entity, and that is the
                # word people think in — `authors where name has …`), then the
                # search column's curated aliases (so awards — whose base label
                # 'title' is works-curated and unusable — still says 'name', not
                # its mechanical 'display name'), then its own label.
                candidates = [getattr(base_prop, "display_name", None)] if base_prop else []
                candidates += list(getattr(prop, "aliases", []) or [])
                candidates += [getattr(prop, "display_name", None)]
                for w in candidates:
                    if not w or w.lower() in _ALIAS:
                        continue     # curated words win parse ties -> not safe
                    fld = _entity_fallback(entity).get(w.lower())
                    if (fld is not None and fld.kind == "search"
                            and fld.column + ".search" == cid):
                        word = w
                        break
                # else the exactly-filtered twin's own word: the parser reads `has` on it as this search
                # (`registration number has (…)`, oxjob #3262)
                if word is None and base_prop is not None and _searched_too(entity, base):
                    word = _entity_word(entity, base)
        except Exception:
            pass
        _ENTITY_SEARCH_WORD_CACHE[key] = word
    return _ENTITY_SEARCH_WORD_CACHE[key]


# Curated words that say more than the registry's name for the same column, or say it
# better (oxjob #1555): sources' `has_issn` is "has issn"; sources' 2-year citedness "2yr ...".
# (Authors' `last_known_institutions.lineage` and `.id` have the same names in both since #2726.)
_KEEP_CURATED_WORDS = {"last known institution", "exact last known institution", "has ISSN",
                       "2-year mean citedness"}
_ENTITY_WORD_CACHE: Dict[Tuple[str, str], Optional[str]] = {}


def _word_field(entity: str, word: str) -> Optional["Field"]:
    """The Field `word` names on `entity`, read the way `_parse_field` reads it."""
    toks = [Tok("WORD", w, 0) for w in word.split()]
    m = match_field(toks, 0)
    em = match_entity_fallback(toks, 0, entity)
    if em is not None and (m is None or em[2] > m[2]):
        m = em
    if m is None or m[2] != len(toks):
        return None
    return _entity_resolve_field(m[1], entity, word=word if m is em else None)


def _word_column(entity: str, word: str) -> Optional[str]:
    """The column `word` names on `entity`, read the way `_parse_field` reads it."""
    fld = _word_field(entity, word)
    return fld.column if fld is not None else None


def _entity_word(entity: str, cid: str) -> Optional[str]:
    """The registry's name for a non-search column on a non-works entity, when it reads
    back as that column and no better curated word does; else None (the entity-blind
    word stands)."""
    key = (entity, cid)
    if _hidden(entity):
        return None
    if key not in _ENTITY_WORD_CACHE:
        word = None
        try:
            from core.properties import get_entity_properties
            prop = (get_entity_properties(entity) or {}).get(cid)
            fld = _BY_COLUMN.get(cid)
            if prop is not None and getattr(prop, "display_name", None) and not (
                    fld is not None and fld.oql in _KEEP_CURATED_WORDS):
                if _word_column(entity, prop.display_name) == cid:
                    word = prop.display_name
        except Exception:  # noqa: BLE001 (no registry: the entity-blind word)
            word = None
        _ENTITY_WORD_CACHE[key] = word
    return _ENTITY_WORD_CACHE[key]


def own_field_word(cid: str) -> Optional[str]:
    """The word for a group's own field shown beside the groups (`country` beside
    institutions), whose entity the measure doesn't carry: the name every entity that
    has the column agrees on, else None."""
    try:
        from core.properties import ENTITY_PROPERTIES
    except Exception:  # noqa: BLE001
        return None
    words = {_entity_word(e, cid) for e, props in ENTITY_PROPERTIES.items()
             if e != "works" and props and cid in props}
    words.discard(None)
    return words.pop() if len(words) == 1 else None


def _is_search_leaf(f) -> bool:
    return isinstance(f, LeafFilter) and isinstance(f.column_id, str) and ".search" in f.column_id


# (entity, column) -> True when the entity being rendered has `<column>` but NO
# `<column>.exact` sibling — there, quoted values are unambiguously stemmed
# phrases (the parser's degrade path), so the render keeps them plain (#611
# follow-up). Boot-static registry → safe to cache.
_EXACT_UNAVAILABLE_CACHE: Dict[Tuple[str, str], bool] = {}


def _search_unstemmed(entity: Optional[str], column: str) -> bool:
    """`entity` indexes the `.search` column's text with no stemming, so a wildcard runs
    there as typed (core.properties.UNSTEMMED_SEARCH_ENTITIES, oxjob #2606)."""
    try:
        from core.properties import search_is_unstemmed
    except ImportError:   # a half-loaded app; never hide other errors
        return False
    return search_is_unstemmed(entity, column)


def _exact_unavailable(column: str) -> bool:
    ent = _RENDER_ENTITY.get()
    if not ent or not column.endswith(".search"):
        return False
    key = (ent, column)
    if key not in _EXACT_UNAVAILABLE_CACHE:
        out = False
        try:
            from core.properties import get_entity_properties
            props = get_entity_properties(ent)
            out = bool(props) and column in props and (column + ".exact") not in props
        except Exception:
            out = False
        _EXACT_UNAVAILABLE_CACHE[key] = out
    return _EXACT_UNAVAILABLE_CACHE[key]



# Search-engine operator characters that must never reach the engine from an OQL
# value with their engine meaning (oxjob #865). `~` is Lucene fuzzy / slop and has
# no OQL surface (proximity is `within N (…)`); `|` is the classic URL's OR-pipe
# (OQL writes `or`); `\\` is Lucene's escape character. Typed in a value — bare
# word, quoted phrase, or proximity operand — each is rejected with a fix-it. The
# canonical proximity encoding `"a"~N~"b"` is generated by the parser itself from
# `within`, never from user text, so it never passes through here.
def _lucene_slop(toks: List[Tok]) -> List[Tok]:
    """`"smart phone"~3` (Lucene's sloppy phrase, which models reach for: #1494's log, 5
    refusals) reads as OQL's proximity, `within 3 (smart, phone)`; the echo writes that.
    A one-word `"x"~2` is Lucene's fuzzy match, which OQL doesn't have: left to fail."""
    out: List[Tok] = []
    i = 0
    while i < len(toks):
        t = toks[i]
        nxt = toks[i + 1] if i + 1 < len(toks) else None
        words = t.val.split() if t.kind == "STRING" else []
        if (len(words) >= 2 and nxt is not None and nxt.kind == "WORD"
                and re.fullmatch(r"~\d+", nxt.val)):
            p = t.pos
            out += [Tok("WORD", "within", p), Tok("WORD", nxt.val[1:], p), Tok("LP", "(", p)]
            for j, w in enumerate(words):
                if j:
                    out.append(Tok("COMMA", ",", p))
                out.append(Tok("WORD", w, p))
            out.append(Tok("RP", ")", p))
            i += 2
            continue
        out.append(t)
        i += 1
    return out


_PROX_STOP = {"and", "or", "not", "has", "where", "within", "&"}


def _english_proximity(toks: List[Tok]) -> List[Tok]:
    """`smart and phone within 3 words of each other` (the echo, Jason 2026-10-09) and
    `smart within 3 words of phone` read as `within 3 (smart, phone)`; operands are
    words or quoted phrases, joined by commas and `and`."""
    def term(t):
        return t is not None and (t.kind == "STRING" or (
            t.kind == "WORD" and t.val.lower() not in _PROX_STOP
            and not re.fullmatch(r"\d+", t.val)))
    out = list(toks)
    i = 0
    while i < len(out):
        t = out[i]
        w = [x.val.lower() if x.kind == "WORD" else None for x in out[i:i + 6]]
        if not (t.kind == "WORD" and w[0] == "within" and len(w) >= 4 and w[1] and w[1].isdigit()
                and w[2] in ("words", "word") and w[3] == "of"):
            i += 1
            continue
        n, end = w[1], i + 4
        ops: List[Tok] = []
        if len(w) >= 6 and w[4] == "each" and w[5] == "other":
            end = i + 6
        elif i + 4 < len(out) and term(out[i + 4]):
            ops_after = [out[i + 4]]
            end = i + 5
        else:
            i += 1
            continue
        # the operands before `within`: term ((`,` | `and` | `, and`) term)*
        j = i - 1
        if not term(out[j] if j >= 0 else None):
            i += 1
            continue
        start = j
        ops = [out[j]]
        j -= 1
        while j >= 1:
            k = j
            if out[k].kind == "WORD" and out[k].val == "and":
                k -= 1
                if out[k].kind == "COMMA":
                    k -= 1
            elif out[k].kind == "COMMA":
                k -= 1
            else:
                break
            if k < 0 or not term(out[k]) or k == j:
                break
            ops.insert(0, out[k])
            start = k
            j = k - 1
        if end == i + 5:
            ops = ops[-1:] + ops_after          # `smart within 3 words of phone`
            start = i - 1
        if len(ops) < 2:
            i += 1
            continue
        p = out[start].pos
        new = [Tok("WORD", "within", p), Tok("WORD", n, p), Tok("LP", "(", p)]
        for k, op in enumerate(ops):
            if k:
                new.append(Tok("COMMA", ",", p))
            new.append(op)
        new.append(Tok("RP", ")", p))
        out[start:end] = new
        i = start + len(new)
    return out


def _reject_engine_chars(text: str, pos) -> None:
    if "~" in text:
        raise oql_error("OQL_NO_FUZZY",
                       f"`~` is not an OQL operator: {text}",
                       'for words near each other write (smart and phone within 3 words '
                       'of each other); fuzzy matching is not available in OQL '
                       'yet — remove the ~', pos)
    if "|" in text:
        raise oql_error("OQL_CHAR_NOT_OPERATOR",
                       f"`|` is not an OQL operator: {text}",
                       "write alternatives with or, e.g. (dog or cat)", pos)
    if "\\" in text:
        raise oql_error("OQL_CHAR_NOT_OPERATOR",
                       f"`\\` has no meaning in OQL: {text}",
                       "remove the backslash", pos)

def _render_term(value: str, column: str) -> str:
    """OQL surface form of one search value, given its column:
      .search (stemmed):       bare word | stemmed "phrase" | within N (a, b, ...)
      .search.exact (exact):   "word"    | "phrase"      | within N ("a", "b", ...)
    """
    stemmed = not column.endswith(".search.exact")  # .search (and anything else) stems
    # No stemmed mode (raw affiliation, oxjob #400): bare reads as exact, so render the
    # way the user types, with no quotes or `stemmed` that mark a mode it doesn't have.
    stemless = is_stemless_search_column(column)

    def operand(op):
        return op if stemmed or (stemless and op and not any(c.isspace() for c in op)) \
            else f'"{op}"'

    # List / binary proximity `"a"~N~"b"[~"c"...]` -> `within N (a, b, ...)` (oxjob #514;
    # the ONE proximity surface, K operands NEAR each other). Operands render bare on a
    # stemmed column, quoted on an exact column — reconstructing the input quoting. Binary
    # (K=2) is the same value shape the OXURL `~` surface uses; rendering it as the list
    # form is intentional (the old `within N words of` suffix surface is gone).
    lst = re.match(r'^"[^"]*"~(\d+)(?:~"[^"]*")+$', value or "")
    if lst:
        slop = lst.group(1)
        operands = re.findall(r'"([^"]*)"', value)
        items = [operand(op) for op in operands]
        return f'within {slop} ({", ".join(items)})'
    # Single-phrase slop `"P"~N` is OXURL-only now (the OQL suffix form was removed). It
    # is reachable only from a URL-authored OQO; render the equivalent list form by
    # splitting the phrase into operands. This is intentionally lossy (it re-parses to the
    # binary `~N~` form) — single-phrase slop has no round-tripping OQL surface (#514).
    prox = re.match(r'^"(.+)"~(\d+)$', value or "")
    if prox is None and "~" in (value or ""):
        # Fuzzy (`term~N`) — a classic-URL value OQL cannot express (oxjob #865).
        # Rendering it as `"term~N"` would be OQL the parser now rejects
        # (OQL_NO_FUZZY) — and before #865 it silently ran as fuzzy. Refuse;
        # `build_x_query` / the translator turn this into `oql: null` + a reason.
        raise OQLError("OQL_NO_FUZZY",
                       f"fuzzy matching (`~`) has no OQL form: {value}",
                       "use the classic URL form; fuzzy matching is not available "
                       "in OQL yet")
    if prox:
        slop = prox.group(2)
        items = [operand(w) for w in prox.group(1).split()]
        return f'within {slop} ({", ".join(items)})'
    if value.startswith('"') and value.endswith('"') and len(value) >= 2:  # multi-word phrase
        # On an entity with NO `.search.exact` sibling (#611 follow-up: every
        # non-works entity), plain quotes can only mean "stemmed phrase" — that's
        # what the parser degrades them to — so render them plain and keep the
        # user's text byte-stable instead of prefixing `stemmed `.
        if stemmed and not _exact_unavailable(column):
            return f"stemmed {value}"
        return value
    if stemless and not ("*" in value or "?" in value):
        return _render_stemmed_search_value(value)   # a bare run, as typed
    if ("*" in value or "?" in value) and _search_unstemmed(_RENDER_ENTITY.get(), column):
        # the wildcard ran on unstemmed text, so the echo keeps it: `name has universit*`
        return _render_stemmed_search_value(value, keep_wildcards=True)
    # (a wildcard renders as on any exact column below: one word bare; several words as
    # the operand list, since the bare-run reading drops a wildcard as punctuation, #1327)
    if not stemmed:
        # A BARE multi-word exact value is no-stem AND-of-words — a DIFFERENT
        # query from the quoted phrase (live: 224,070 vs 36,755 for `cancer
        # treatment` on titles) — so it renders as the quoted-AND operand list
        # `"cancer" and "treatment"` (#633, surface per Jason 2026-07-20; the
        # canonical OQO form is per-token leaves — see split_exact_words — so
        # this leaf shape only arises from direct-OQO submissions; the render
        # re-parses to the canonical split leaves, execution-identical, live
        # count-verified). A value with Lucene structure isn't splittable and
        # falls back to the legacy quoted-phrase render (lossy, pre-existing).
        toks = split_exact_words(value)
        if toks:
            if exact_run_finds_keywords(column):
                # one search per word finds fewer works here: no OQL rather than a
                # different query (oxjob #3110)
                raise oql_error("OQL_NO_EXACT_KEYWORD_RUN",
                                f"OQL has no words yet for an exact search of several words "
                                f"that also finds keywords ({value}); the url form runs it")
            return " and ".join(f'"{t}"' for t in toks)
        # a one-word wildcard renders bare, Scopus-style (`adolescen*`): the parser
        # reads a bare one-word wildcard as exact (Jason 2026-10-08, oxjob #1555)
        if ("*" in value or "?" in value) and not any(c in value for c in ' "()[],;!~'):
            return value
        # exact single word/token => quoted (`.search.exact` carries exactness)
        return f'"{value}"'
    # A stemmed value is ONE node (#1 single node, D2 reversal): emit its inner
    # token form, dropping un-reparseable special chars (#3) and quoting embedded
    # reserved words (#2). No parens of its own (#554): the canonical clause
    # always wraps the whole value in `( … )`, and inside a group a bare
    # multi-token run re-parses to this same single stemmed node (the run-merge),
    # so `title has (machine learning)` round-trips with no inner parens.
    return _render_stemmed_search_value(value)


# Chars that make a bare `.search.exact` token structural rather than a plain
# word: quotes/grouping/OR-pipe/list separators would re-parse as syntax, and
# `~ ^ ! &` are Lucene operators whose meaning spans tokens (fuzzy/boost/
# compact-NOT/AND) — splitting a value containing any of these would change the
# query. Wildcards `* ?` are per-token and split-safe.
#
# `:` was banned here too, as the Lucene FIELD separator, but that operator is
# unreachable through this door and the ban was the single largest cause of a
# lossy oql leg — ~6.3% of all `.exact` traffic, because scholarly titles are
# full of colons ("Beyond Data Gaps: Tracking …"). Prod-measured (#633 session
# 5, `title_and_abstract.search.exact`): the colon is analyzed away as ordinary
# punctuation (`learning machine` = `learning: machine` = `learning : machine` =
# 2,919,096), field syntax does NOT resolve (`display_name:cancer` = 0), and
# splitting is result-preserving (one leaf `learning: machine` = split
# `…exact:learning:,…exact:machine` = 2,919,096). Both renderer legs round-trip
# a colon-bearing token; see tests/oql/test_exact_colon_split.py.
# `^` left the ban and `+`/`-`-leading tokens stopped refusing in #633 session 8:
# on the plain (analyzed) path they were always punctuation (`machine^3 learning`
# = `machine 3 learning` = 229,325; `+cancer -treatment` = `cancer treatment`),
# and since the engine now escapes them outside quotes on the query_string path
# too (core/search.py `escape_undocumented_lucene`), they are literal text at
# every door — so splitting is result-preserving and the per-token oql leg is
# the faithful render (the phrase fallback re-executed to 0 / 199,107).
_EXACT_SPLIT_BANNED_RE = re.compile(r'["()|\[\],;~!&]')
# Uppercase-only Lucene operator words (lowercase `and` is a literal term).
_LUCENE_OPERATOR_WORDS = {"AND", "OR", "NOT", "TO"}


# Columns whose bare multi-word exact value also finds the works carrying a keyword that
# a phrase of it names (core/keyword_search.py, oxjob #1521; routed in core/fields.py
# SearchField.build_query). There one exact search per word is a different query
# (`climate change adaptation`, 2015-2019: 56,758 works as typed, 25,935 as three words),
# so the value stays one leaf, and OQL has no words for it yet: its echo is the url form,
# with `oql` null and a reason (oxjob #3110). Inside a Boolean the keyword rule runs per
# term, so a run there still splits faithfully.
def exact_run_finds_keywords(column: Optional[str]) -> bool:
    if column == "title_abstract_keywords.search.exact":
        return True
    if column in ("fulltext.search.exact", "default.search.exact"):
        import settings   # the broad search's keyword switch (SEARCH_KEYWORDS, core/fields.py)
        return getattr(settings, "SEARCH_KEYWORDS", True)
    return False


def split_exact_words(value: str, column: Optional[str] = None):
    """Split a BARE multi-word `.search.exact` value into its word tokens, or
    return None when it must stay one leaf (oxjob #633).

    On the engine, a bare multi-word exact value is the AND of its word tokens
    on the no-stem field, so the canonical OQO is one exact leaf PER TOKEN
    (ANDed) — live count-verified identical (`display_name.search.exact:cancer
    treatment` = `…:cancer,…:treatment` = 224,070). That gives the AND-of-words
    query a natural OQL surface, `title has ("cancer" and "treatment")`, with
    no new grammar (surface per Jason, 2026-07-20).

    A token the engine's analyzer splits (`post-growth`, `APP/PS1`) is the AND of
    its words there too (310,714 works for `title_and_abstract.search.exact:post-growth`
    = post AND growth, 15 Dec 2026), so it splits into those words, alone or in a run
    (oxjob #3479; see exact_token_words). Only a quoted token is the phrase.

    None (don't split) when: single word; any token carries structural /
    cross-token Lucene chars (see _EXACT_SPLIT_BANNED_RE); a token is an
    uppercase Lucene operator word (`Windows AND DLL` — AND is an operator,
    not a term). Those stay one bare leaf: the URL/OQO echo stays faithful, and the OQL
    render falls back to the (lossy, pre-existing) quoted form.

    A `:` inside a token does NOT block the split (#633 session 6): it is
    ordinary punctuation to this door, not a field separator — see
    _EXACT_SPLIT_BANNED_RE for the prod measurements.

    None on a column where the words as typed also find keywords that no single
    word names (exact_run_finds_keywords, oxjob #3110)."""
    if exact_run_finds_keywords(column):
        return None
    toks = (value or "").split()
    if not toks:
        return None
    for tk in toks:
        if _EXACT_SPLIT_BANNED_RE.search(tk):
            return None
        if tk in _LUCENE_OPERATOR_WORDS:
            return None
    # a token the engine splits (`post-growth`) is the AND of its words (oxjob #3479)
    words = [w for tk in toks for w in (exact_token_words(tk) or [tk])]
    return words if len(words) > 1 else None


def canonical_exact_search_value(value: str) -> str:
    """Normalize a raw `.search.exact` value to the ENGINE's canonical OQO
    spelling (oxjob #568): a single token is BARE (`machin*`, `teacher` — the
    parser strips singleton quotes, mirroring the raw API's
    strip_singleton_wildcard_quotes), a quoted phrase KEEPS its quotes, and
    proximity forms (`"a b"~3`, `"a"~3~"b"`) pass through untouched. A quoted
    single token the engine splits into words (`"post-growth"`, `"APP/PS1"`)
    is a phrase too and keeps its quotes (oxjob #3479; see exact_token_words).

    A BARE multi-word value stays BARE (#633; this REVERSES the #568 behavior
    of quoting it into a phrase): on the engine, bare = no-stem AND-of-words
    and quoted = no-stem adjacent phrase — live-measured DIFFERENT queries
    (`title.search.exact:cancer treatment` = 224,070 works vs
    `…:"cancer treatment"` = 36,755), so quoting here silently rewrote one
    query into another (the echoed x_query.url returned 36,755 for a 224,070
    request). Bare-vs-quoted is real signal; only singleton quotes are
    normalized away.

    The URL parser routes `.search.exact:` values through this so every entry
    door produces ONE canonical OQO for the same intent. Defensive: a value
    with interior quotes that isn't a recognized quoted/proximity shape passes
    through unchanged (never corrupt input)."""
    v = (value or "").strip()
    if not v:
        return value
    if re.search(r'"~\d', v):
        return v                                # proximity forms — as-is
    if v.startswith('"') and v.endswith('"') and len(v) >= 2:
        inner = v[1:-1]
        if '"' in inner:
            return v                            # nested quotes — don't touch
        # a token the engine splits into words (`"post-growth"`) is a phrase only
        # while quoted: bare, it is the AND of its words (oxjob #3479)
        if not inner or any(c.isspace() for c in inner) or exact_token_words(inner):
            return v
        return inner
    return v                                    # bare (single token OR AND-of-words)


# One word of exact (no-stem) text as the engine's analyzer cuts it: letters and digits,
# joined inside the word by an apostrophe or a dot (`don't`, `U.S.`, `E.coli`, `3.5`) or
# by a comma between digits (`5,000`). Any other character in a token (a hyphen or dash,
# a slash, a colon, `+`, `=`) splits it into several words. Measured on the live API,
# display_name.search.exact, quoted vs bare (15 Dec 2026, oxjob #3479): the same count
# for don't, U.S., E.coli, 3.5, 5,000, x_y, C++, covid19; different counts for
# post-growth (1,174 vs 11,979), co-management, well-being, IL-6, APP/PS1, a:b, x+y,
# p=0.05, n-3 and post–growth (en dash).
_EXACT_WORD_RE = re.compile(r"\w+(?:(?:['’.]|(?<=\d),(?=\d))\w+)*")


def exact_token_words(value) -> Optional[List[str]]:
    """The words the engine splits ONE bare exact token into, or None when it stays one
    word (oxjob #3479). Where it splits, quotes change the query: on `.search.exact`
    `"post-growth"` is the phrase (5,938 works on title_and_abstract, 15 Dec 2026) and
    bare `post-growth` is post AND growth (310,714). None for a run of several words, a
    wildcard (the engine unquotes those, and a hyphenated wildcard has its own rules,
    oxjob #2860) or a value with a quote in it."""
    v = (value or "").strip() if isinstance(value, str) else ""
    if not v or any(c.isspace() for c in v) or any(c in v for c in '*?"'):
        return None
    words = _EXACT_WORD_RE.findall(v)
    return words if len(words) > 1 else None


def is_stemless_search_column(column) -> bool:
    """True for a `.search.exact` column whose field has no stemmed mode, so its
    `.search` spelling is only an alias of it: raw affiliation (oxjob #400). Such a
    search keeps the old `.search` handling under the honest name: bare words are
    exact text, a run of them is ONE value, and quotes are kept where they change the
    engine's query (see canonical_stemless_search_value)."""
    if not isinstance(column, str) or not column.endswith(".search.exact"):
        return False
    try:
        from core.properties import stemless_search_columns
    except ImportError:   # a half-loaded app; never hide other errors
        return False
    return column in stemless_search_columns()


def canonical_stemless_search_value(value: str) -> str:
    """A value on a column with no stemmed mode (oxjob #400) in its canonical OQO
    spelling: canonical_exact_search_value's, except a quoted single token the analyzer
    splits keeps its quotes. On raw affiliation `"Paris-Saclay"` is a phrase, 162,495
    works live vs 184,312 for bare `Paris-Saclay` (2026-11-03). Wildcards stay unquoted,
    as the engine unquotes them."""
    v = canonical_exact_search_value(value)
    if (v != (value or "").strip() and "*" not in v and "?" not in v
            and len(re.findall(r"\w+", v)) > 1):
        return f'"{v}"'
    return v


def _value_needs_quote(value: str) -> bool:
    """A bare value atom is one token: it must be quoted if it contains whitespace
    (else `ebook platform` re-parses as the adjacency-AND of two atoms) or collides
    with a grammar keyword / delimiter. (oxjob #363 — first hit by multi-word
    source-type slugs like `ebook platform`, `book series`.)"""
    if not value:
        return False
    return (any(c.isspace() for c in value)
            or value.lower() in _CONNECTIVES
            or value.lower() in ("not", "is", "has", "where", "group",
                                 "sample", "unknown", "null")
            or any(c in value for c in "()[],;\""))


def _render_value(fld, value) -> str:
    if value is None:
        return "unknown"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str) and not value.startswith("col_") and _value_needs_quote(value):
        return f'"{value}"'
    return str(value)


def _call_resolver(resolver, value, column_id):
    """Resolve a value's display name. The engine resolver contract is
    `resolver(value, column_id)`; a legacy 1-arg `resolver(value)` is supported
    via fallback so the corpus harness's `lambda v: ...` keeps working."""
    if not resolver:
        return None
    try:
        return resolver(value, column_id)
    except TypeError:
        return resolver(value)


# Max length of a `[display name]` annotation before it's truncated with an
# ellipsis. Uniform across every resolved name (work titles are the worst case,
# but long institution/source names get clipped too). (oxjob #363 case 7)
_NAME_ANNOTATION_MAX = 50

# Annotation for a shape-valid entity ID the resolver couldn't find (oxjob #418).
# Lowercase/neutral so it never reads as an entity literally named that, and never
# implies the query is invalid. Like `[display name]`, it's discarded on re-parse.
_NO_ENTITY_ANNOTATION = "[no entity found]"


def _column_resolves_name(column_id) -> bool:
    """True if this column is name-resolvable in production — i.e. it derives
    an annotation namespace from the registry (`namespace_for_column`, #565).
    A None namespace means the column never shows a name (entity self-ids like
    `ids.openalex`, readable slugs), so a resolver miss there is "no name for
    this kind of column", NOT "entity not found" — those stay bare (oxjob #418)."""
    return namespace_for_column(column_id) is not None


def _resolver_covers(resolver, column_id) -> bool:
    """Whether the render should consult `resolver` for this column's display
    names — and, on a miss, mark the value `[no entity found]` (#418). An
    entity-aware engine resolver (oql_renderer.make_engine_resolver) exposes
    its own coverage as `.covers`, guaranteeing the gate and the lookup can
    never disagree; plain callables (corpus/test lambdas) fall back to the
    entity-blind registry derivation."""
    covers = getattr(resolver, "covers", None)
    if covers is not None:
        return bool(covers(column_id))
    return _column_resolves_name(column_id)


def _truncate_name(name: str) -> str:
    """Clip a display-name annotation to a uniform length with an ellipsis."""
    name = " ".join(name.split())  # collapse internal whitespace/newlines
    if len(name) > _NAME_ANNOTATION_MAX:
        return name[: _NAME_ANNOTATION_MAX - 1].rstrip() + "…"
    return name


def _uniform_search_base(f: FilterType):
    """If every leaf anywhere under `f` is a plain (non-semantic) search leaf on
    the same *base* field, return a representative column_id; else None. The whole
    boolean subtree then factors into one `field has (...)` clause whose
    parens hold the boolean of bare terms (`title has (a or (b and c))`).
    Grouping by base field (not full column_id) lets a mixed stemmed/exact group
    — `.search` + `.search.exact` — factor; each leaf keeps its own column so
    `_render_term` renders its mode surface (bare vs quoted)."""
    bases = set()
    rep = [None]

    def walk(node) -> bool:
        if isinstance(node, LeafFilter):
            if not _is_search_leaf(node):
                return False
            name, mode = _oql_field(node.column_id)
            if mode == "semantic":
                return False
            bases.add(name)
            if rep[0] is None:
                rep[0] = node.column_id
            return True
        if not isinstance(node, BranchFilter):
            return False          # a calculation or an author's record (oxjob #1555)
        return all(walk(c) for c in node.filters)

    if not walk(f) or len(bases) != 1:
        return None
    return rep[0]


def _uniform_eq_column(f: FilterType):
    """If every leaf anywhere under `f` is an `is` value leaf (any polarity) on the
    same column, return that column_id; else None. The subtree factors into one
    `field is (...)` clause. Comparisons and `in collection` leaves are excluded —
    they are exactly-one-atom surfaces. Null leaves (`value: None`) are ordinary
    group members since #554 (`unknown` in a group is the null sentinel), so
    `language is (en or unknown)` factors like any other value group."""
    cols = set()

    def walk(node) -> bool:
        if isinstance(node, LeafFilter):
            if not (node.operator == "is" and not _is_search_leaf(node)):
                return False
            fld = _BY_COLUMN.get(node.column_id)
            if fld and fld.kind in ("date", "bool"):
                return False  # bools/dates are exactly-one-atom surfaces
            cols.add(node.column_id)
            return True
        if not isinstance(node, BranchFilter):
            return False          # a calculation or an author's record (oxjob #1555)
        return all(walk(c) for c in node.filters)

    if not walk(f) or len(cols) != 1:
        return None
    return cols.pop()


def _build_value_tree(f: FilterType, render_leaf) -> dict:
    """A factored clause's value as a STRUCTURAL tree (#566) — the engine's
    native representation, which the flat segments (`_vtree_segments`), the
    width-aware formatter, and the v2 builder render all project from (nothing
    re-derives structure from output text anymore).

    vleaf = one scalar atom: {value, display, negated, entity?}; vgroup = a
    parenthesized boolean: {join, children}. Internal keys (never serialized;
    the v2 projection strips/uses them): `_f` = the OQO filter object this node
    renders (origins/addressing, #474), `_segs` = the atom's display segments.
    `render_leaf(leaf) -> [Segment]` renders one bare atom."""
    if isinstance(f, LeafFilter):
        segs = render_leaf(f)
        node = {"node": "vleaf", "value": f.value,
                "display": "".join(s.text for s in segs),
                "negated": bool(f.is_negated), "_f": f, "_segs": segs}
        ent = next((s.meta for s in segs if s.meta and s.meta.entity_id), None)
        if ent is not None:
            node["entity"] = {"id": ent.entity_id,
                              "short_id": ent.entity_short_id,
                              "display_name": ent.entity_display_name}
        return node
    return {"node": "vgroup", "join": f.join, "_f": f,
            "children": [_build_value_tree(c, render_leaf) for c in f.filters]}


def _vtree_segments(vt: dict) -> List["Segment"]:
    """Flat segments for a value tree's INNER text (no outer parens): a boolean
    of bare atoms with explicit ` or `/` and ` connectives; any child vgroup is
    wrapped in its own parens (the canonicalizer flattens same-join nesting, so
    a child branch always has the opposite join and needs them). In-group
    negation renders as a structural `not ` prefix segment (kind="negation") on
    the atom (charter decision 23; canonical OQO is NNF, so the argument is
    always one value-node — `not` binds it with no parens to recall)."""
    if vt["node"] == "vleaf":
        if vt["negated"]:
            return [_seg("negation", "not ")] + vt["_segs"]
        return vt["_segs"]
    segs = []
    for i, c in enumerate(vt["children"]):
        if i:
            segs.append(_seg("text", f" {vt['join']} "))
        inner = _vtree_segments(c)
        if c["node"] == "vgroup":
            segs = segs + [_seg("text", "(")] + inner + [_seg("text", ")")]
        else:
            segs = segs + inner
    return segs


def _vnode_text(vt: dict) -> str:
    """One value node's canonical text: a vleaf's (possibly `not `-prefixed)
    display; a vgroup parenthesized. Used by the formatter's structural
    item-split (#566)."""
    if vt["node"] == "vleaf":
        return ("not " if vt["negated"] else "") + vt["display"]
    inner = "".join(s.text for s in _vtree_segments(vt))
    return f"({inner})"


# ---------------------------------------------------------------------------
# Tree-emitting renderer.  The OQL string and the `oql_render` tree share ONE
# source of truth here: `render()` is literally `stringify(_build_tree(...))`,
# so Invariant A (`stringify(tree) == oql`) holds by construction. Every clause
# is a single ClauseNode whose segments concatenate to the canonical clause
# string; boolean structure is GroupNodes. The formatter (#376 Phase 2) hooks
# this one walk. The GUI consumes only the resulting `oql` string today, so the
# tree shape is free as long as the concatenation invariant holds.
# ---------------------------------------------------------------------------
from query_translation.oql_render_tree import (  # noqa: E402
    OQLRenderTree, EntityHead, GroupNode, ClauseNode, Segment, SegmentMeta,
    ClauseMeta, GroupMeta, EntityValue, SampleDirective,
    GroupByDirective, GroupByMeta, SampleMeta, ExprNode, stringify,
)


def _seg(kind, text, **meta):
    return Segment(kind=kind, text=text, meta=SegmentMeta(**meta) if meta else None)


def _value_segments(fld, value, column_id, resolver):
    """Segments for one value: the bare value, then ` [name]` when the column
    resolves a display name (truncated to a uniform length with an ellipsis).
    Whether a column resolves names at all derives from the registry
    (`_resolver_covers` -> `namespace_for_column`, #565) — a non-covered column
    (self-id, readable slug, no entity_type) never consults the resolver and
    stays bare."""
    rendered = _render_value(fld, value)
    segs = [_seg("value", rendered, value=value, column_id=column_id)]
    entity = None
    # fld None = an uncurated column rendering its raw column_id — it can still
    # be covered (registry entity_type), e.g. `authorships.institutions.id`;
    # pre-#565 those always rendered bare because the hand maps missed them.
    if (resolver and (fld is None or fld.kind not in ("search", "collection"))
            and isinstance(value, str) and not value.startswith("col_")
            and _resolver_covers(resolver, column_id)):
        name = _call_resolver(resolver, value, column_id)
        if name:
            shown = _truncate_name(name)
            segs.append(_seg("text", " "))
            segs.append(_seg("id", f"[{shown}]", entity_display_name=shown,
                             entity_display_id=f"[{shown}]", full_name=name))
            entity = EntityValue(id=value, short_id=value, display_name=name)
        else:
            # Resolver consulted, no match → a shape-valid ID that doesn't exist
            # (deleted / merged-not-followed / typo). Mark it so a reader can't
            # confuse it with the resolverless case (no resolver → bare ID,
            # nothing was looked up). Display-only; the `[...]` annotation is
            # discarded on re-parse. Only covered columns reach here — a miss
            # on a self-id column means "no name for this kind of column", not
            # "entity not found", so those stay bare. (oxjob #418)
            segs.append(_seg("text", " "))
            segs.append(_seg("id", _NO_ENTITY_ANNOTATION))
    return segs, entity


def _leaf_node(f: LeafFilter, resolver=None) -> ClauseNode:
    cn = _leaf_node_inner(f, resolver)
    # the OQO leaf this clause renders — the v2 projection reads it for the
    # client edit model (`leaf`) and origins/addressing (#566/#474).
    cn.meta.oqo_ref = f
    return cn


# Co-occurrence relations (oxjob #1530 group filters; top level since #1535): the word
# for each, and the things it filters (`get authors where co-author is (A1)`)
_RELATION_SUBJECTS = {"co_author": "co-author", "collaborator": "collaborator"}
_RELATION_ENTITY = {"co_author": "authors", "collaborator": "institutions"}


# A relation's set (oxjob #1535): (subject, verb) when it holds, and when it doesn't
# oxjob #1555 (Jason 2026-10-08): `in the set`; `works in (...)` stays accepted
_RELATION_SET_RENDER = {
    "referenced_works": (("it", " cites a work in the set "),
                         ("it", " doesn't cite any work in the set ")),
    "cited_by": (("it's", " cited by a work in the set "),
                 ("it", " isn't cited by any work in the set ")),
    "related_to": (("it's", " related to a work in the set "),
                   ("it", " isn't related to any work in the set ")),
}


def _query_leaf_node(f: LeafFilter, resolver=None) -> ClauseNode:
    """`author is in (get works where ...; then get authors of those works)`, `it
    cites works in (get works where ...)`: a set defined by a whole query."""
    from query_translation.oql_pipeline import render_pipeline_line, set_phrase
    column = f.column_id
    if isinstance(f.value, OQO):
        inner = set_phrase(f.value, resolver) or render_pipeline_line(f.value, resolver)
    else:
        # a set already resolved while running (walk_exec.IdSet): the query it came
        # from, so a group's label reads as written
        inner = f.value.label
        column = getattr(f.value, "column", None) or column
    rel = _RELATION_SET_RENDER.get(column)
    if rel is not None:
        subj, verb = rel[1] if f.is_negated else rel[0]
        name = _ROW_SUBJECT_RENDER[column][2]
    else:
        fld = _BY_COLUMN.get(column)
        subj = name = fld.oql if fld else column
        verb = " is not in the set " if f.is_negated else " is in the set "
    segs = [_seg("column", subj, column_id=f.column_id), _seg("operator", verb),
            _seg("text", "("), _seg("value", inner, value=None), _seg("text", ")")]
    return ClauseNode(segments=segs, clause_kind="other", meta=ClauseMeta(
        column_id=f.column_id, operator="in", value=None, column_display_name=name))


def _clause_word(column_id: str) -> str:
    """The word a condition on `column_id` starts with, for one value and for a list of them: on authors, institutions ...
    the entity's own (`subfield`, not `topics.subfield.id`; `country`, not `country code`; oxjob #1555)."""
    ent = _RENDER_ENTITY.get()
    if ent and ent != "works" and column_id not in _ROW_SUBJECT_RENDER:
        word = _entity_word(ent, column_id)
        if word:
            return word
    fld = _BY_COLUMN.get(column_id)
    return fld.oql if fld else _RELATION_SUBJECTS.get(column_id, column_id)


def _leaf_node_inner(f: LeafFilter, resolver=None) -> ClauseNode:
    if isinstance(f.value, OQO) or type(f.value).__name__ == "IdSet":
        return _query_leaf_node(f, resolver)
    # #554: a condition's value is ALWAYS a parenthesized group in canonical
    # OQL — every leaf clause below wraps its value in `( … )` (bare singletons
    # remain accepted on input). Standalone negation moves INSIDE the group
    # (`country is (not FR)`), uniform with the merged case (`(not FR and US)`).
    if _is_search_leaf(f):
        name, mode = _oql_field(f.column_id)
        if mode == "semantic":
            v = (f.value or "").strip('"')
            segs = [_seg("column", name, column_id=f.column_id),
                    _seg("operator", " is similar to "), _seg("text", "("),
                    _seg("value", f'"{v}"', value=f.value), _seg("text", ")")]
        else:
            # decision 23: negation is a bare `not ` prefix on the value, never a
            # `does not have` predicate (`title has (not pediatric)`).
            term = _render_term(f.value, f.column_id)
            if (f.is_negated and f.column_id.endswith(".search.exact")
                    and not is_stemless_search_column(f.column_id)
                    and isinstance(f.value, str)
                    and split_exact_words(canonical_exact_search_value(f.value))):
                # Negated bare multi-word exact leaf = NOT(AND-of-words). The
                # positive multi-word render is the operand list `"a" and "b"`,
                # so a plain `not ` prefix would bind only the first operand —
                # a different query. De Morgan instead: `not "a" or not "b"`.
                # Canonical OQO never carries this one-leaf shape (the parsers
                # and canonicalizer split it into an OR-branch of negated
                # leaves, #633 Category 1); this is the faithful render for a
                # direct-OQO leaf that skipped canonicalization.
                toks = split_exact_words(canonical_exact_search_value(f.value))
                val = " or ".join(f'not "{t}"' for t in toks)
            else:
                val = f"not {term}" if f.is_negated else term
            segs = [_seg("column", name, column_id=f.column_id),
                    _seg("operator", " has "), _seg("text", "("),
                    _seg("value", val, value=f.value), _seg("text", ")")]
        return ClauseNode(segments=segs, clause_kind="text", meta=ClauseMeta(
            column_id=f.column_id, operator=f.operator or "has",
            value=f.value, column_display_name=name))

    fld = _BY_COLUMN.get(f.column_id)
    name = _clause_word(f.column_id)
    # date bound columns (from_*/to_*) render via the axis word + comparison op
    # (oxjob #407). The leaf carries op="is" on the bound column; we print
    # `<axis> >= <date>` / `<axis> <= <date>` (the inverse of the parse routing).
    # A negated comparison keeps its `not` (`not year >= 2015`): the echo dropped it and
    # read as the opposite query (found 2026-10-09, oxjob #1555). Not a flipped operator:
    # `not FWCI >= 1` also holds works with no FWCI, which `FWCI < 1` leaves out.
    neg = [_seg("negation", "not ")] if f.is_negated else []
    if fld and fld.kind == "date" and fld.date_bound and f.value is not None:
        segs = neg + [_seg("column", fld.date_axis, column_id=f.column_id),
                      _seg("operator", f" {fld.date_bound} "), _seg("text", "("),
                      _seg("value", _render_value(fld, f.value), value=f.value),
                      _seg("text", ")")]
        return ClauseNode(segments=segs, clause_kind="comparison", meta=ClauseMeta(
            column_id=f.column_id, operator=fld.date_bound, value=f.value,
            column_display_name=fld.date_axis))
    # boolean flag: a plain `<name> is (true|false)` clause (oxjob #363). Negation
    # folds into the value (`is not true` -> false), so the canonical form is always
    # `is (true)` / `is (false)` — never a separate `not`.
    if fld and fld.kind == "bool" and isinstance(f.value, bool):
        effective = f.value != f.is_negated  # XOR: fold any is_negated into the value
        segs = [_seg("column", name, column_id=f.column_id),
                _seg("operator", " is "), _seg("text", "("),
                _seg("value", "true" if effective else "false", value=effective),
                _seg("text", ")")]
        return ClauseNode(segments=segs, clause_kind="boolean", meta=ClauseMeta(
            column_id=f.column_id, operator="is", value=effective,
            column_display_name=name))
    # row-subject verb-phrase leaf (oxjob #557): `it cites (…)` / `it's cited by
    # (…)` / `it's related to (…)`. The subject seg carries the column_id; the
    # verb phrase is the operator slot; negation and `unknown` sit inside the
    # value group like every other leaf. column_display_name is the BARE verb
    # ("cites"/"cited by"/"related to") — the GUI-chip label.
    rs = _ROW_SUBJECT_RENDER.get(f.column_id)
    if rs is not None and f.operator == "is":
        subj, verb, bare = rs
        entity = None
        if f.value is None:
            val_segs = [_seg("value", "not unknown" if f.is_negated else "unknown",
                             value=None)]
            kind = "null"
        else:
            val_segs, entity = _value_segments(fld, f.value, f.column_id, resolver)
            if f.is_negated:
                # negation on the verb, as people write it and the parser reads it
                # (`it doesn't cite (W1)`; it echoed `it cites (not W1)`, oxjob #1555)
                subj, verb = _ROW_SUBJECT_NEGATED[f.column_id]
            kind = "entity"
        segs = ([_seg("column", subj, column_id=f.column_id),
                 _seg("operator", verb), _seg("text", "(")]
                + val_segs + [_seg("text", ")")])
        return ClauseNode(segments=segs, clause_kind=kind, meta=ClauseMeta(
            column_id=f.column_id, operator="is", value=f.value,
            column_display_name=bare, value_entity=entity))
    if f.value is None:
        # `language is (unknown)` / negated `language is (not unknown)` — the
        # `not` sits inside the group like every other value negation (#554).
        val = "not unknown" if f.is_negated else "unknown"
        segs = [_seg("column", name, column_id=f.column_id),
                _seg("operator", " is "), _seg("text", "("),
                _seg("value", val, value=None), _seg("text", ")")]
        return ClauseNode(segments=segs, clause_kind="null", meta=ClauseMeta(
            column_id=f.column_id, operator="is", value=None,
            column_display_name=name))
    if f.operator in (">", ">=", "<", "<="):
        segs = neg + [_seg("column", name, column_id=f.column_id),
                      _seg("operator", f" {f.operator} "), _seg("text", "("),
                      _seg("value", _render_value(fld, f.value), value=f.value),
                      _seg("text", ")")]
        return ClauseNode(segments=segs, clause_kind="comparison", meta=ClauseMeta(
            column_id=f.column_id, operator=f.operator, value=f.value,
            column_display_name=name))
    if f.operator == "in collection":  # oxjob #363; col_… value, never name-resolved
        # decision 23: negation is a bare `not ` prefix on the value
        # (`work is in collection (not col_x)`), never an `is not in collection`
        # predicate.
        col_val = _render_value(fld, f.value)
        if f.is_negated:
            col_val = f"not {col_val}"
        if f.column_id == "collection":
            name = _collection_subject(_RENDER_ENTITY.get())
        segs = [_seg("column", name, column_id=f.column_id),
                _seg("operator", " is in collection "), _seg("text", "("),
                _seg("value", col_val, value=f.value), _seg("text", ")")]
        return ClauseNode(segments=segs, clause_kind="collection", meta=ClauseMeta(
            column_id=f.column_id, operator="in collection", value=f.value,
            column_display_name=name))
    # `is` / negated `is`: negation renders INSIDE the value group (#554) —
    # `country is (not FR)` — uniform with the merged case `(not FR and US)`.
    # `is not …` stays accepted input only; it never survives canonicalization.
    val_segs, entity = _value_segments(fld, f.value, f.column_id, resolver)
    if f.is_negated:
        val_segs = [_seg("negation", "not ")] + val_segs
    segs = ([_seg("column", name, column_id=f.column_id),
             _seg("operator", " is "), _seg("text", "(")]
            + val_segs + [_seg("text", ")")])
    kind = "entity" if (fld and fld.kind == "id") else "other"
    return ClauseNode(segments=segs, clause_kind=kind, meta=ClauseMeta(
        column_id=f.column_id, operator="is", value=f.value,
        column_display_name=name, value_entity=entity))


def _filter_node(f: FilterType, top=False, resolver=None) -> ExprNode:
    if isinstance(f, LeafFilter):
        return _leaf_node(f, resolver)
    if isinstance(f, AuthorshipFilter):
        # one authorship's conditions (oxjob #2537) read only in the core phrase
        # (`with [X](A1) in the role [Software](software)`)
        raise oql_error("OQL_NO_KEY_VALUE_FORM")
    # BranchFilter. A negated branch is non-canonical (NNF pushes negation to
    # the leaves) and should not survive canonicalization; if one reaches here
    # we render it as a bare `not ` prefix on the group so it still re-parses
    # (decision 23) — `not (a or b)`, which the canonicalizer would distribute.
    if f.is_negated:
        inner = _filter_node(BranchFilter(f.join, f.filters), top=False, resolver=resolver)
        return GroupNode(join=f.join, children=[inner], prefix="not ", suffix="",
                         joiner="", meta=GroupMeta(implicit=False, negated=True,
                                                   oqo_ref=f))
    # factor a single-base-field search subtree -> `field has (a or b)`
    scol = _uniform_search_base(f)
    if scol is not None:
        name, _ = _oql_field(scol)
        vtree = _build_value_tree(
            f, lambda lf: [_seg("value", _render_term(lf.value, lf.column_id),
                                value=lf.value)])
        segs = ([_seg("column", name, column_id=scol),
                 _seg("operator", " has "), _seg("text", "(")]
                + _vtree_segments(vtree) + [_seg("text", ")")])
        return ClauseNode(segments=segs, clause_kind="text", meta=ClauseMeta(
            column_id=scol, operator="has", value=None,
            column_display_name=name, vtree=vtree, oqo_ref=f))
    # factor a single-column equality subtree -> `field is (a or b)` — or the
    # row-subject verb form `it cites (a or b)` for relation columns (#557).
    ecol = _uniform_eq_column(f)
    if ecol is not None:
        fld = _BY_COLUMN.get(ecol)
        vtree = _build_value_tree(
            f, lambda lf: _value_segments(fld, lf.value, lf.column_id, resolver)[0])
        rs = _ROW_SUBJECT_RENDER.get(ecol)
        if rs is not None:
            subj, verb, name = rs
            head = [_seg("column", subj, column_id=ecol),
                    _seg("operator", verb), _seg("text", "(")]
        else:
            name = _clause_word(ecol)
            head = [_seg("column", name, column_id=ecol),
                    _seg("operator", " is "), _seg("text", "(")]
        segs = head + _vtree_segments(vtree) + [_seg("text", ")")]
        kind = "entity" if (fld and fld.kind == "id") else "other"
        return ClauseNode(segments=segs, clause_kind=kind, meta=ClauseMeta(
            column_id=ecol, operator="is", value=None,
            column_display_name=name, vtree=vtree, oqo_ref=f))
    # cross-field boolean group -> `(clause1 or clause2)` / `(… and …)`
    items = _merge_same_field_items(list(f.filters), f.join)  # decision 20
    children = [_filter_node(c, top=False, resolver=resolver) for c in items]
    if len(children) == 1:
        return children[0]
    joiner = f" {f.join} "
    prefix, suffix = ("", "") if top else ("(", ")")
    return GroupNode(join=f.join, children=children, prefix=prefix, suffix=suffix,
                     joiner=joiner, meta=GroupMeta(implicit=False, oqo_ref=f))


def _merge_key(item):
    """Decision-20 grouping key: items (children of one boolean node) that share
    a key merge into ONE factored clause — `field op (tree)` — instead of
    rendering as separate clauses. A key is the (surface, identity) pair behind
    the two factor paths: ("search", base field name) for plain search leaves /
    uniform search subtrees (base-name grouping lets stemmed + exact mix, as in
    a native group), or ("eq", column_id) for `is` value leaves / uniform-eq
    subtrees. None = never merges: comparisons (per-leaf operator — bound
    endpoints stay as separate `>=`/`<=` clauses, decision 24), null / collection
    / semantic leaves, bool & date columns (bools render as human phrases, date
    `is` rides the axis surface), and negated branches (canonical OQO is NNF, so
    none should exist)."""
    if isinstance(item, BranchFilter):
        if item.is_negated:
            return None
        scol = _uniform_search_base(item)
        if scol is not None:
            return ("search", _oql_field(scol)[0])
        ecol = _uniform_eq_column(item)
        if ecol is not None and _eq_mergeable(ecol):
            return ("eq", ecol)
        return None
    if not isinstance(item, LeafFilter):
        return None  # defensive: only leaves/branches reach here
    if _is_search_leaf(item):
        name, mode = _oql_field(item.column_id)
        if mode == "semantic":
            return None
        return ("search", name)
    if item.operator == "is" and _eq_mergeable(item.column_id):
        # includes null leaves (value None) — `unknown` is an ordinary group
        # member since #554, so `language is (en or unknown)` merges/factors.
        return ("eq", item.column_id)
    return None


def _eq_mergeable(column_id) -> bool:
    fld = _BY_COLUMN.get(column_id)
    return not (fld and fld.kind in ("date", "bool"))


def _merge_same_field_items(items, join):
    """Charter decision 20 (the SR branch/leaf "One Right Way", #432): among the
    children of one boolean node — including the implicit top-level AND of
    `filter_rows` — the items sharing a `_merge_key` merge into ONE synthetic
    uniform branch, which the factor paths render as a single `field op (tree)`
    clause with the boolean structure (and any leaf `not`s) inside the value
    group. So `title has (A) and title has (B)` re-merges to
    `title has ((A) and (B))`, and `cat ∧ ¬dog` on one field renders
    `title has (not dog and cat)` instead of two clauses. Order is
    preserved (the canonicalizer's deterministic sort — negated-first, then
    value — already puts same-key items adjacent and makes the render
    idempotent); a singleton key keeps its current render — a standalone
    negated leaf renders bare-prefix too (`title has not dog`, decision 23).
    Same-join members are flattened into the synthetic branch (the canonical
    flat form; also keeps re-parse → re-render byte-stable)."""
    groups = {}
    for i, item in enumerate(items):
        key = _merge_key(item)
        if key is not None:
            groups.setdefault(key, []).append(i)
    merged_at, consumed = {}, set()
    for key, idxs in groups.items():
        if len(idxs) < 2:
            continue
        members = []
        for i in idxs:
            m = items[i]
            if isinstance(m, BranchFilter) and m.join == join and not m.is_negated:
                members.extend(m.filters)
            else:
                members.append(m)
        merged_at[idxs[0]] = BranchFilter(join, members)
        consumed.update(idxs[1:])
    if not merged_at:
        return items
    out = []
    for i, item in enumerate(items):
        if i in merged_at:
            out.append(merged_at[i])
        elif i not in consumed:
            out.append(item)
    return out


def _build_tree(oqo: OQO, resolver=None) -> OQLRenderTree:
    """OQO -> canonical `oql_render` tree. `render()` stringifies this; the two
    never drift (Invariant A by construction)."""
    # Expose the rendered entity to `_oql_field` (deep in the helpers below) for
    # the per-entity search words (#611 follow-up); reset on the way out.
    _tok = _RENDER_ENTITY.set(oqo.get_rows)
    try:
        return _build_tree_inner(oqo, resolver)
    finally:
        _RENDER_ENTITY.reset(_tok)


def _build_tree_inner(oqo: OQO, resolver=None) -> OQLRenderTree:
    head = EntityHead(id=oqo.get_rows, text=oqo.get_rows.lower())
    # Corpus selector parenthetical (#481). Canonical phrase for non-core; "" for
    # core (the default ⇒ omitted, so a core OQO round-trips to the bare entity).
    corpus_phrase = ""
    if getattr(oqo, "corpus", "core") and oqo.corpus != "core":
        corpus_phrase = f" ({CORPUS_CANONICAL_PHRASE.get(oqo.corpus, oqo.corpus)})"
    where_keyword = ""
    where = None
    if oqo.filter_rows:
        where_keyword = " where "
        # A same-column inclusive bound pair (`>= 2019` AND `<= 2023`) stays as two
        # endpoint clauses — the dash range render was removed (decision 24).
        rows = _merge_same_field_items(oqo.filter_rows, "and")  # decision 20
        if len(rows) == 1:
            where = _filter_node(rows[0], top=True, resolver=resolver)
        else:
            # The implicit-AND body renders as an infix `and` list (no wrapper).
            children = [_filter_node(f, top=False, resolver=resolver) for f in rows]
            where = GroupNode(join="and", children=children, prefix="", suffix="",
                              joiner=" and ", meta=GroupMeta(implicit=True))

    directives = []
    if oqo.group_by:
        segs = []
        dims = []
        for i, g in enumerate(oqo.group_by):
            nm = _oql_field(g.column_id)[0]
            if i:
                segs.append(_seg("text", ", "))
            segs.append(_seg("column", nm, column_id=g.column_id))
            dims.append({"column_id": g.column_id, "column_display_name": nm})
        directives.append(GroupByDirective(
            prefix="group by ", segments=segs, meta=GroupByMeta(dimensions=dims)))
    if oqo.sample:
        segs = [_seg("value", str(oqo.sample), value=oqo.sample)]
        if oqo.seed is not None:
            segs.append(_seg("text", " seed "))
            segs.append(_seg("value", str(oqo.seed), value=oqo.seed))
        directives.append(SampleDirective(
            prefix="sample ", segments=segs, meta=SampleMeta(n=oqo.sample)))

    return OQLRenderTree(version="1.0", entity=head, where_keyword=where_keyword,
                         where=where, directives=directives,
                         corpus_phrase=corpus_phrase)


# ---------------------------------------------------------------------------
# Width-aware canonical formatter (#376 Phase 2).
#
# `render()`/`render_tree()` are width-aware: a query whose one-line canonical
# form fits the target width renders flat (unchanged); a longer one is laid out
# multi-line by a recursive fits-or-explode pass (the Black model) over the SAME
# tree. Invariant A thus generalizes from "concatenated segments == oql" to
# "segments in reading order == oql, with newlines + indentation allowed between
# them": the whitespace-blind, trailing-comma-tolerant parser round-trips the
# multi-line form to the identical OQO. Layout is a pure function of
# (tree, width) -> idempotent. Spec: docs/oql-spec.md "Canonical formatting".
# ---------------------------------------------------------------------------
from query_translation.oql_render_tree import (  # noqa: E402
    _stringify_expr, _stringify_clause, _stringify_group, _stringify_directive,
)

FORMAT_WIDTH = 80   # soft target; nodes explode to keep flat forms within it
_INDENT = 2


def _leading_conn(group: GroupNode) -> str:
    """Connective that leads continuation operands of an exploded group
    (`"and "` / `"or "`); empty for a single-child wrapper (e.g. `not (...)`)."""
    j = group.joiner.strip()
    return f"{j} " if j else ""


def _split_list_clause(clause: ClauseNode):
    """If `clause` is a factored group clause (`… has (a or b or …)` /
    `… is (a or b or …)`), return `(head, items, conn)` where `head` ends with
    `"("`, `items` is a list of `(text, vnode)` pairs for the group's top-level
    operands, and `conn` is the connective (`"or"`/`"and"`); else None. Since
    #566 this reads the clause's STRUCTURAL value tree (`meta.vtree`) — the
    old segment/string re-lexers (`_split_group_text`) are gone; an over-width
    item explodes by recursing into its own vnode children."""
    vt = clause.meta.vtree
    if vt is None or vt["node"] != "vgroup" or len(vt["children"]) < 2:
        return None
    segs = clause.segments
    open_idx = next((i for i, s in enumerate(segs)
                     if s.kind == "text" and s.text == "("), None)
    if open_idx is None:
        return None
    head = "".join(s.text for s in segs[:open_idx + 1])
    items = [(_vnode_text(c), c) for c in vt["children"]]
    return head, items, vt["join"]


def _fmt_group_item(item, indent: int, width: int, leading: str) -> str:
    """Lay out one exploded-group item at `indent`, with the parent's leading
    connective (`"and "` / `"or "` / empty for the first item) prefixed to its
    first line. `item` is a `(text, vnode)` pair; an item that fits stays on
    one line; an over-width sub-group (vgroup) explodes recursively via its own
    STRUCTURAL children (#566 — no string re-lexing), its open paren carrying
    the leading connective, its closing paren back at `indent`."""
    it, vnode = item
    pad = " " * indent
    if len(pad) + len(leading) + len(it) <= width:
        return f"{pad}{leading}{it}"
    if vnode is not None and vnode["node"] == "vgroup" and len(vnode["children"]) >= 2:
        sub_items = [(_vnode_text(c), c) for c in vnode["children"]]
        return _fmt_list(f"{pad}{leading}(", sub_items, vnode["join"],
                         indent, width)
    return f"{pad}{leading}{it}"   # unbreakable (e.g. one long term)


def _fmt_list(head: str, items, conn: str, indent: int, width: int) -> str:
    """Lay out an exploded factored group; `items` are `(text, vnode)` pairs
    (#566 structural). `indent` is the clause's own indent
    (where the closing `)` sits); items sit at `indent + _INDENT`. The connective
    LEADS every item but the first — i.e. a wrapped/exploded line begins with
    `and`/`or` (decision 25; matches the leading-connective `where` body, and
    `and`/`or` are infix, never terminal, so a trailing form would dirty two
    lines on append where leading dirties one). The parser is whitespace-blind,
    so the multi-line form re-parses to the identical OQO. >8 items that all fit
    -> fill/pack to `width`; otherwise one per line, recursively exploding any
    over-width sub-group item (decision 20 merged clauses nest whole OR-blocks
    inside an AND)."""
    pad = " " * (indent + _INDENT)
    out = [head]
    n = len(items)

    def piece(i, it):
        return it if i == 0 else f"{conn} {it}"

    all_fit = all(len(pad) + len(conn) + 1 + len(it) <= width
                  for it, _ in items)
    if n > 8 and all_fit:
        line, empty = pad, True
        for i, (it, _) in enumerate(items):
            p = piece(i, it)
            if not empty and len(line) + 1 + len(p) > width:
                out.append(line)
                line, empty = pad, True
            line = f"{pad}{p}" if empty else f"{line} {p}"
            empty = False
        out.append(line)
    else:
        lead = f"{conn} "
        out.extend(_fmt_group_item(item, indent + _INDENT, width,
                                   "" if i == 0 else lead)
                   for i, item in enumerate(items))
    out.append(f"{' ' * indent})")
    return "\n".join(out)


def _fmt_clause(clause: ClauseNode, indent: int, col: int, width: int) -> str:
    flat = _stringify_clause(clause)
    if col + len(flat) <= width:
        return flat
    ref = getattr(clause.meta, "oqo_ref", None)
    if isinstance(ref, LeafFilter) and isinstance(ref.value, OQO):
        # a whole query in parentheses (oxjob #1535): its steps on their own lines,
        # one level deeper, the closing bracket back at `indent`
        from query_translation.oql_pipeline import build_pipeline_tree, format_pipeline
        child = indent + _INDENT
        open_i = next(i for i, s in enumerate(clause.segments) if s.text == "(")
        head = "".join(s.text for s in clause.segments[:open_i + 1])
        inner = format_pipeline(build_pipeline_tree(ref.value), max(40, width - child))
        body = "\n".join(" " * child + ln for ln in inner.split("\n"))
        return f"{head}\n{body}\n{' ' * indent})"
    parts = _split_list_clause(clause)
    if parts is None:
        return flat   # an unbreakable clause (e.g. one long search term)
    head, items, conn = parts
    return _fmt_list(head, items, conn, indent, width)


def _fmt_group(group: GroupNode, indent: int, col: int, width: int) -> str:
    flat = _stringify_group(group)
    if col + len(flat) <= width:
        return flat
    conn = _leading_conn(group)
    if group.prefix:
        # Parenthesized group: open bracket on the current line, every operand
        # on its own line one level deeper, closing bracket back at `indent`.
        child_indent = indent + _INDENT
        pad = " " * child_indent
        out = [group.prefix]
        for i, ch in enumerate(group.children):
            lead = "" if i == 0 else conn
            sub = _fmt_expr(ch, child_indent, child_indent + len(lead), width)
            out.append(f"{pad}{lead}{sub}")
        out.append(f"{' ' * indent}{group.suffix}")
        return "\n".join(out)
    # Bare group (top-level where body / implicit AND): the first operand
    # continues the current line; each subsequent operand starts a new line at
    # `indent`, led by the connective.
    out = []
    for i, ch in enumerate(group.children):
        if i == 0:
            out.append(_fmt_expr(ch, indent, col, width))
        else:
            sub = _fmt_expr(ch, indent, indent + len(conn), width)
            out.append(f"{' ' * indent}{conn}{sub}")
    return "\n".join(out)


def _fmt_expr(node: ExprNode, indent: int, col: int, width: int) -> str:
    if isinstance(node, ClauseNode):
        return _fmt_clause(node, indent, col, width)
    if isinstance(node, GroupNode):
        return _fmt_group(node, indent, col, width)
    return _stringify_expr(node)


def format_oql(tree: OQLRenderTree, width: int = FORMAT_WIDTH) -> str:
    """Lay out `tree` as canonical OQL within `width` columns. A query whose
    one-line form fits returns it unchanged; a longer one explodes top-down:
    the entity head, the `where` body, and each directive onto their own
    line(s)."""
    flat = stringify(tree)
    if len(flat) <= width:
        return flat
    lines = []
    if tree.where is not None:
        # Keep the entity head on the same line as `where` (and the first
        # clause): `works where institution is …`, with continuation operands
        # wrapping below at `_INDENT`. The prefix's width seeds the column so the
        # first clause still wraps correctly when it alone overflows.
        # e.g. "works where " or "works (all corpora) where "
        prefix = f"{tree.entity.text}{tree.corpus_phrase}{tree.where_keyword}"
        body = _fmt_expr(tree.where, _INDENT, len(prefix), width)
        lines.append(f"{prefix}{body}")
    else:
        lines.append(f"{tree.entity.text}{tree.corpus_phrase}")
    lines.extend(_stringify_directive(d) for d in tree.directives)
    return "\n".join(lines)


# The canonical text style (oxjob #1530). "classic" = today's `works where ...
# group by ...`; "pipeline" = `get works where ...; then group those works by ...`.
# An OQO only the pipeline language can say always renders as pipeline. The launch
# switches every query to "pipeline" (Jason, 2026-10-03; his yes before the flip) by
# setting the Heroku config var OQL_CANONICAL_STYLE=pipeline: a config change, no
# deploy, reversible in seconds. Unset (tests, local), it stays "classic".
import os as _os
CANONICAL_STYLE = _os.environ.get("OQL_CANONICAL_STYLE", "classic")


def _pipeline_style(oqo: OQO, style: Optional[str]) -> bool:
    # core (oxjob #1555) falls back to the pipeline text for what it can't say
    style = style or CANONICAL_STYLE
    return style in ("pipeline", "core") or oqo.uses_pipeline


def render_tree(oqo: OQO, resolver=None, style: Optional[str] = None):
    """OQO -> (canonical OQL string, oql_render tree). The string is the
    width-aware `format_oql(tree)`; for queries that fit one line it equals
    `stringify(tree)` (Invariant A), and the multi-line form still round-trips
    to the same OQO. `style` overrides CANONICAL_STYLE."""
    if _pipeline_style(oqo, style):
        from query_translation.oql_pipeline import render_pipeline_tree
        return render_pipeline_tree(oqo, resolver)
    tree = _build_tree(oqo, resolver)
    return format_oql(tree), tree


def render(oqo: OQO, resolver=None, style: Optional[str] = None) -> str:
    """OQO -> canonical OQL (width-aware multi-line when long; see `format_oql`).
    `resolver(value, column_id) -> name|None` (a 1-arg `resolver(value)` is also
    accepted) synthesizes `[display name]` annotations for opaque-ID / country
    columns."""
    return render_tree(oqo, resolver, style)[0]
