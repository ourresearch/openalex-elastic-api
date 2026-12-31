"""Entity properties (#331; formerly the column registry, #294 Phase B) —
build-at-boot, in-memory.

A per-entity catalog of every queryable property, derived from the SAME live
`Field` objects the filter layer executes (each entity's `fields_dict`). Built
once at import by calling `Field.to_property()` on every field, so this catalog
and the executor can never disagree.

"Registry" was a backwards name: nothing *registers* into this — it is a derived
**projection** of the live `Field` objects (the real source of truth). It is a
read-only computed view; editing it does nothing. Hence the #331 rename to
"properties" (a catalog of each entity's queryable properties).

    ENTITY_PROPERTIES[entity_type][property_name] = Property(...)

`entity_type` keys are the OQO `get_rows` strings (hyphenated where the OQO uses
hyphens, e.g. "work-types") so a caller can look up `ENTITY_PROPERTIES[oqo.get_rows]`
directly. `property_name` keys are each field's `param` — the same space the OQO's
`LeafFilter.column_id` and `core.utils.get_field` resolve against.

Consumers: the OQO validator (`query_translation/validator.py`) and the
`GET /properties` endpoint (plus the deprecated `/registry` aliases). The offline
audit tool (`oxjobs/.../check_client_subset.py`) cross-checks against this. This
module — introspecting the live objects — is the runtime source of truth; the
committed `docs/properties-snapshot.json` is its versioned, fingerprinted mirror.
"""

import hashlib
import importlib
import json
import os
import re
from dataclasses import replace

import settings
from core.display_names import resolve_display_name
from core.fields import Property, SearchField
from core.oxurl_documented import OXURL_DOCUMENTED_WORKS_COLUMNS
from core.property_categories import resolve_category
from core.release_gate import GatedDict
from core.validate import group_by_rejection

# The action/capability vocabulary (#450): which clauses may target a property.
# Defined ahead of the boot-time catalog build, which bakes the derived
# `sort`/`group_by` onto every property via `_derive_actions`.
CAP_FILTER = "filter"
CAP_SORT = "sort"
CAP_GROUP_BY = "group_by"
CAP_COLUMN = "column"

# 11.0.0 (#915/#850 locations-v3): locations ingested_at keyword→date
# (TermField→DateTimeField; operators change, range filters now WORK — they
# silently matched nothing on v2's keyword field). Type change = MAJOR per
# convention; no working query breaks (Jason delegated the class call 2026-08-30,
# convention-as-written applied). Rides the locations-v3 index cutover.
# Human-curated semver of the published /properties contract (#331 Decision C).
# MINOR/MAJOR only — no PATCH lane (the fingerprint already records that the
# payload changed). Bumped by a human (Jason/Casey) when the rendered payload
# changes; agents MUST NOT self-bump — flag the human. The CI drift gate ties
# this constant to the change class. See docs/PROPERTIES_VERSIONING.md.
# 1.3.0 (#381): added display_name + aliases to each property (purely additive).
# 1.4.0 (#381 Phase 4): reconciled display_name labels with the GUI (de-paren, GUI-wins,
# is_xpac→"in extended index", #374 works-search labels, alias-param fold-in). Label
# edits = MINOR (no query breaks).
# 1.5.0 (#381 consistency gate): unified the citation/reference family to field-standard
# labels — cited_by_count "citation count" (singular, all entities), referenced_works
# "references", referenced_works_count "reference count" (old spellings kept as aliases).
# Jason-approved 2026-06-07. Label edits = MINOR.
# 1.6.0 (#381 Phase 5): sustainable_development_goals.id label "sustainable development
# goal" → "SDG" (canonical acronym everywhere — registry/GUI/OQL; long forms kept as
# aliases). Jason-approved 2026-06-07. Label edit = MINOR.
# 1.8.0 (#394): every registry entity is collectible (minus locations) — ~30 filter
# properties (countries/continents/languages/licenses/oa-statuses/source-types/
# institution-types/work-types/domains/fields/subfields/awards params, + bare `type` on
# works/sources/institutions) gained `entity_type`. Purely additive (property_count and
# entity_count unchanged). Jason-approved 2026-06-08. = MINOR.
# 1.9.0 (#402 friendly-name audit): curated display_names for long-tail works columns that
# previously rendered the raw humanized column id — batch: biblio.{volume,issue,first_page,
# last_page} → volume/issue/first page/last page; ids.{mag,pmid,pmcid} → MAG ID/PMID/PMCID.
# Net-new curated labels on raw columns (no already-shipped label changed). Jason-approved
# (blanket MINOR for this job) 2026-06-08. = MINOR.
# 1.10.0 (#402 friendly-name audit): batch 6 location/OA mirror string/id cols — curated
# display_names for the best_oa_location.* / locations.* / primary_location.* source id/issn/
# type, license, and version mirrors (matrix scope words: primary unmarked / "best OA …" /
# "any location …"). Resolves the live best_oa_location.license vs locations.license duplicate
# "license" (primary now owns bare "license"). Net-new labels (no already-shipped label
# changed). Jason-approved (blanket MINOR for this job). = MINOR.
# 1.11.0 (#406 OQL multi-entity): corrected the `ids.openalex` display_name on the six
# non-works entities (authors/sources/institutions/topics/publishers/funders) + concepts
# from the singular entity name ("author"/"source"/…) → "openalex id" (matching works + the
# GUI id facet); the entity-name labels were inaccurate and made the entity's own name
# wrongly resolve to its id. Added "subfield" as a parse alias on topics `subfield.id`
# (display_name stays "parent subfield"). display_name tweak + alias add. Jason-approved
# 2026-06-09. = MINOR.
# 1.12.0 (#406 follow-up): capitalize the `ids.openalex` display_name "openalex id" →
# "OpenAlex ID" across all 8 entities that carry it (works + the 7 from 1.11.0), so the
# label is properly cased AND consistent with the gui facet. The 1.11.0 lowercase form
# tripped the #381 label-consistency gate (gui still showed the old singular labels);
# this reconciles BOTH sides to "OpenAlex ID" (gui facetConfigs.js + client_registry.json
# regenerated in the same ship). display_name tweak only. Jason-approved 2026-06-09. = MINOR.
# 1.13.0 (#441): added a nullable `category` to every property — a best-effort organizational
# grouping mirroring the GUI's facetConfigs categories (the 11 + one addition, "dates").
# Purely descriptive (no query-behavior effect), resolved by the builder from
# core/property_categories.py; nullable where no clear bucket (no enforcement gate). Net-new
# attribute on every property → whole snapshot re-renders, but no previously-valid query
# breaks. Jason-approved 2026-06-10. = MINOR.
# 2.0.0 (#446 identity realignment): ~20 duplicate alias spellings on works were DEMOTED from
# the top-level catalog (e.g. is_oa, institution.id/institutions.id, cites, journal,
# title.search[.exact]) — they fold into their ONE canonical property's new public
# `alternate_keys` list. The aliases stay fully accepted by the filter API / OQO validator /
# OQL parse (demoted, NOT deprecated — `fields_dict` is still 1:1), but removing them as
# top-level `/properties` entries is a MAJOR contract change (a client enumerating the catalog
# no longer sees the alias key). The new additive `alternate_keys` field rides along (MINOR on
# its own, subsumed by the MAJOR). Jason signed off the works curated merge list 2026-06-11
# (oxjobs #446); the version-class (MAJOR) was pre-approved in principle 2026-06-11 (#428 session).
# 2.1.0 (#428): added nullable `bool_true`/`bool_false` to every property — the curated boolean
# sentence phrasings ("it's open access" / "it doesn't have a DOI") that OQL renders/parses,
# single-sourced from query_translation/oql_lang.py and copied onto boolean properties at the
# catalog render layer so no-code clients (the GUI builder) can show the sentence instead of a
# raw true/false toggle. Purely descriptive (no query-behavior effect); null on non-boolean
# properties and on booleans with no curated OQL sentence. Net-new attribute on every property
# → whole snapshot re-renders, but no previously-valid query breaks. Jason-approved 2026-06-12
# (#428 session). = MINOR.
# 3.0.0 (#446 identity realignment, all-entity extension): the SAME demotion as 2.0.0, now applied
# to the other 7 entities that carried duplicate alias spellings (authors/institutions/sources/
# publishers/funders/topics/concepts) PLUS the works leftovers. Demoted to `alternate_keys`:
# OpenAlex-ID spellings (id/openalex/openalex_id → ids.openalex everywhere — aggressive, one
# identity even across the ids.openalex / ids.openalex.lower analyzer split; a bare `id` keeps its
# non-filter `select` role and stays in the catalog, only its filter role folds in), ROR/Wikidata
# short forms (ror→ids.ror, wikidata→ids.wikidata), x_concepts id spellings (concept.id/concepts.id
# → x_concepts.id), works institution short forms (institutions.continent/.is_global_south → the
# authorships.institutions.* canonicals, parallel to the already-done country_code/ror/type), works
# license_id → .license (×3 location scopes), and the works source-lineage spellings
# (host_institution_lineage + publisher_lineage → host_organization_lineage; `repository` stays a
# distinct property — own documented semantics). Same MAJOR rationale as 2.0.0 (alias keys vanish
# from the top-level catalog; still fully accepted by filter API / OQO validator / OQL parse).
# Public catalog drops: works 220→210; ~26 demotions across the other 7 entities. Jason signed off
# the curated merge decisions 2026-06-12 (oxjobs #446: aggressive ID unification; .license canonical;
# merge BOTH lineage spellings). = MAJOR.
# 4.0.0 (#450 capability surfacing): per-property `actions` is now the FULL capability
# contract {filter, search, sort, group_by, column}, derived API-actual and published —
# one registry, every consumer (OQLO charter decision 19):
#   * RENAMED the `select` action -> `column` (MAJOR; no deprecation alias — pre-launch, no
#     users). Naming map: capability = `column`, OQL keyword = `return`, WIRE unchanged
#     (`?select=` / OQO.select).
#   * ADDED `sort` to every filter-capable property. core/sort.py resolves any registry
#     field, but sorting a search column or the `collection` transport 500s in ES
#     (live-probed 2026-06-12) — capability follows the `filter` action, the set that
#     genuinely sorts.
#   * ADDED `group_by` to the filter-capable properties the live single-dim rule accepts,
#     derived from core/validate.py `group_by_rejection` — the SAME function the request
#     path enforces, so catalog and enforcement cannot drift (no dates, no search fields,
#     numerics only via GROUP_BY_RANGE_FIELD_EXCEPTIONS, minus DO_NOT_GROUP_BY /
#     referenced_works).
# The OQO validator tightened to the same sets (pre-launch; the loose membership rule had
# accepted e.g. `group by doi`, which the live API rejects). API-actual parity locked by
# tests/functional/test_capability_parity.py. Jason-approved 2026-06-12 (#450 session,
# clean-MAJOR call). = MAJOR.
# 4.1.0 (#446 thread B, friendly-name audit): curated display_name labels for ~95 filter/search
# properties that previously rendered a raw humanize() path-dump (e.g. authorships.institutions.id
# "authorships institutions id" -> "institution"; the location matrix-scope family; APC / asserted-
# institution / award / name-part families; acronym upper-casing). display_name edits only — no
# query behaviour, no operator/action/alternate_key change; clear auto-names (counts, dates, plain
# has_/is_ booleans, gui-facet labels) intentionally left as-is. No gui sync needed (none of the
# relabeled params are gui facets; #381 label-consistency gate stays green). Jason-approved
# 2026-06-12 (#446 session). = MINOR.
# 5.0.0 (#498, retire the is_xpac filter): the `is_xpac` works property is now `unlisted`
# (Field flag) — it stays LIVE/executable (legacy REST + validator + ?select=is_xpac keep
# working) but is DROPPED from the PUBLIC /properties catalog, superseded by the first-class
# `corpus` selector (#481). A top-level property REMOVAL from the contract = MAJOR. The
# OQO/OQL/oxurl boundary additionally redirects any is_xpac leaf → corpus. Jason-approved
# (clean-MAJOR call, #498 session, 2026-06-20). = MAJOR.
# 6.0.0 (#430 deprecate default.search): `default.search` was a per-entity footgun name — on works
# it duplicated `fulltext.search` (byte-identical: both route through full_search_query on the works
# index); on every non-works entity it was the ONLY handle on the broad name+alternates+description/
# keywords search (measured ≠ display_name.search — broader). Realigned via the #446 mechanism:
#   * works: `default.search`/`default.search.exact` → alternate_of `fulltext.search`/`.exact`.
#   * non-works (23 entities): minted a new HONEST canonical `text.search` (same full_search_query
#     behavior, byte-identical to the old default.search per entity) and demoted `default.search` →
#     alternate_of `text.search`. NOT named `names.search`: the broad search also covers descriptions
#     (concepts/funders/awards) and keywords (topics), so "name" would be dishonest. OQL word: `text`.
# All `default.search` spellings stay fully accepted (filter API / OQO validator / OQL parse) — demoted,
# not removed — so no live query breaks; the public catalog just drops `default.search` and gains
# `text.search`. The bare `?search=` now seeds `fulltext.search` (works) / `text.search` (non-works)
# into the OQO, fixing the #363 finding-#8 OQL render break at the source. Jason signed off option C +
# the `text.search` name 2026-06-14 (oxjobs #430). Same MAJOR rationale as 2.0.0/3.0.0/5.0.0 (a top-
# level catalog entry is removed). = MAJOR.
# 6.1.0 (#363): boolean label refresh — every boolean property's display_name was renamed to the
# short de-verbed noun the new OQL boolean surface uses (`<name> is true|false` replaced the old
# `it's …`/`it has …` special form). E.g. has_doi "has a DOI"->"has DOI", has_pmid "indexed by
# PubMed"->"PubMed", is_xpac "in extended index"->"extended index", primary_location.source.is_in_doaj
# "indexed by DOAJ"->"DOAJ", sources is_oa "fully open access"->"fully OA". Label edits only (no
# property added/removed; the always-null bool_true/bool_false fields are retained) = MINOR.
# Jason approved the rename + bump 2026-06-26 (oxjob #363).
# 6.2.0 (#557): citation-vocabulary unification — referenced_works display_name
# "references"->"cites" (the outgoing citation edge now wears the same word as the GUI
# chip and the oxurl input alias `cites:`; OQL filter leaves render as the row-subject
# verb form `it cites (…)`), with "references" demoted to an accepted input alias.
# display_name tweak + alias addition = MINOR per the versioning table. Word
# unification approved by Jason in the #557 design conversation 2026-07-04;
# MINOR class confirmed by Jason 2026-07-05.
# 7.0.0 (#565 follow-up): the 10 homonym gap columns gained `entity_type` — topics
# domain.id/field.id/subfield.id, domains fields.id, fields subfields.id, awards
# funder.id, sources host_organization, locations publisher/source_id/license. Their values
# were already name-annotated/autocompleted via #565's homonym word-resolution
# fallback; carrying the fact in the registry makes the derivation direct AND closes
# the validator gap (these columns now get the same closed-vocab / ID-shape value
# checks as their typed siblings — previously-accepted garbage values now reject).
# The classifier treats ANY entity_type transition as MAJOR ("breaks existing
# queries"); Jason chose to accept that conservative read over amending the rule
# (None->value = additive was the 1.8.0/#394 precedent). Jason-approved 2026-07-06.
# = MAJOR.
# 7.1.0: added "title/abs" as an input alias on works title_and_abstract.search
# (short form of the canonical "title/abstract"; Scopus's TITLE-ABS shorthand).
# Alias addition only, display_name unchanged. Jason-requested 2026-07-07. = MINOR.
# 7.2.0: added "name" as an input alias on display_name.search for every NON-works
# entity (a global override + the five per-entity overrides that shadow it; works
# keeps 'title' and does NOT accept "name"). Alias addition only, display_names
# unchanged. Jason-requested + approved 2026-07-17 (#611 follow-up). = MINOR.
# 7.3.0 (#396): registered CollectionField on the 12 new #394 entity endpoints
# (+12 <entity>.collection properties; part of the same-type collection: filter
# fix for path-segmented entities). Property additions = MINOR. (Entry backfilled
# by #420 — the #396 ship documented the bump only in its commit message, 97cf418.)
# 7.4.0 (#420): added `supported_by` to every property — which user-facing
# surfaces expose it ("gui" = openalex-gui filter facet, computed from the
# vendored client_registry.json; "oxurl" = documented classic REST, the curated
# works list in core/oxurl_documented.py). Replaces the retired generated
# input_alias_columns.py snapshot (+ regen/check scripts + its gate step); OQL's
# raw-column_id fallback now reads it off the registry. Purely additive key;
# the classifier treats any supported_by transition as MINOR (category-weight —
# descriptive of other surfaces, can't invalidate a /properties query). Public
# serialization + MINOR class approved by Jason 2026-07-20. = MINOR.
#
# 7.5.0 (oxjob #455 Phase B): display_name-only — "publisher" promoted from the
# alias `primary_location.source.publisher_lineage` to its canonical key
# `primary_location.source.host_organization_lineage` (identity-keyed friendly
# names; precedent = the 4.1.0 friendly-name audit). Approved by Jason
# 2026-07-21. = MINOR.
# 8.0.0 (oxjob #672): new `indexes` registry entity (crossref/pubmed/datacite/
# doaj/arxiv) + works `indexed_in` gains entity_type "indexes" (was a bare
# string filter). The entity_type transition on an existing property is what
# makes this MAJOR (the classifier treats ANY entity_type transition as MAJOR);
# the new entity catalog key itself is additive. Approved by Jason 2026-07-23.
# = MAJOR.
# 8.1.0 (oxjob #672 trailing): client_registry.json refreshed with the GUI's new
# indexes entity facets — supported_by [] -> ["gui"] on indexes.works_count and
# indexes.cited_by_count (the globally-injected range facets). Any supported_by
# transition = MINOR (category-weight). Approved by Jason 2026-07-23. = MINOR.
# 8.2.0 (oxjob #672 follow-up): works.indexed_in added to
# OXURL_DOCUMENTED_WORKS_COLUMNS — it is a documented classic REST filter, so
# its supported_by gains "oxurl" (["gui"] -> ["gui","oxurl"]). supported_by
# transition = MINOR. Approved by Jason 2026-07-23. = MINOR.
# 8.3.0 (oxjob #571): sources gain `apc_usd_by_year` — per-year APC list prices
# (Butler et al. dataset; observed years only), rendered as a column-selectable
# list of {year, price} structs (counts_by_year convention). Purely additive:
# one new property, no operators, nothing existing changed. Data has flowed
# registry -> mirror -> sources_api -> ES since 2026-07-28; this declaration is
# the final exposure step. Handling delegated in the 2026-07-27 meeting; bump
# run by Rohan 2026-07-28. = MINOR.
# 9.0.0 (oxjob #915): locations loses `raw_source_name` — it was a duplicate
# alias of `source_name` (same ES field, same value; the API served identical
# strings under both names). Removal of a property = MAJOR per the bump rule.
# Rides the locations-v2 index cutover; same change adds locations
# `endpoint_id` (term) and `updated_date` + `from_updated_date` +
# `to_updated_date` (date; v2 maps updated_date as a real date) — the additive
# side would be MINOR, the removal dominates. Casey-directed 2026-08-28. = MAJOR.
# 9.1.0 (oxjob #915 follow-up): locations gains `ingested_at` — acquisition
# timestamp carried from the ingest pipeline (#911 lineage), keyword-typed in
# locations-v2 (uniform timestamp strings, so term filter + sort behave
# chronologically). Purely additive. Casey-directed 2026-08-28. = MINOR.
# 10.0.0 (oxjob #915 follow-up): locations loses `updated_date` +
# `from_updated_date` + `to_updated_date`, added earlier the same day (9.0.0)
# and never announced — Casey cut it from the surface (ingested_at is the
# useful acquisition signal; updated_date stays in the ES doc for a cheap
# re-add). Removal = MAJOR by rule. Casey-directed 2026-08-28. = MAJOR.
# 11.3.0 (oxjob #1205): `listed_in` — external journal lists a source appears on
# (doyens / cwts-core / doaj) — added on sources and on the works dehydrated source
# (primary_location / locations / best_oa_location). Four purely additive properties,
# born supported_by ["gui"] (facets shipped in openalex-gui f7de1ef5). The fields
# went live in dfe6013 (2026-09-16) without this regen, which left the gate red;
# this catches the snapshot up. Approved by Jason 2026-09-17. = MINOR.
# 12.0.0 (oxjob #1205): new `source-lists` registry entity (cwts-core/doaj/doyens;
# the vocabulary behind sources.listed_in, fed from the registry's source_list
# table) + the four `listed_in` properties (sources; works primary/any/best-OA
# location source) gain entity_type "source-lists" (were bare enum filters). The
# entity_type transition on existing properties is what makes this MAJOR
# (precedent 8.0.0 / indexes); the new entity catalog key is additive.
# Approved by Jason 2026-09-18. = MAJOR.
# 12.1.0 (oxjob #1299, 2026-09-21): works gains `pubmed_publication_types` — PubMed's
# full PublicationTypeList as raw strings on the ~41M PMID works (empty otherwise),
# filter/group_by/column, born supported_by ["gui","oxurl"] (facet in openalex-gui
# 0cae9319, documented on the works attributes help page). The same regen catches
# up authors.observed_orcids (#1267, shipped 7d06976 without a snapshot regen).
# Two purely additive properties. Bump authorised by Jason's 2026-09-21 brief for
# #1299 ("PROPERTIES_VERSION bump with a dated comment"). = MINOR.
# 12.2.0 (oxjob #1300, 2026-09-22): works gains `x_sdgs.id` — the shadow SDG field from the
# Jev-trained head on Qwen3 vectors, served beside the unchanged Aurora field while under
# evaluation (Jason, 2026-09-21: "ship as shadow in x_sdgs; switch the main field after
# Kyle"). filter/group_by, entity sdgs, category aboutness, born supported_by ["gui"] like its
# sibling sustainable_development_goals.id (facet "Experimental SDGs" in openalex-gui;
# documented on the SDGs help page). One purely
# additive property. Bump authorised by Jason's 2026-09-22 brief for #1300. = MINOR.
# 13.0.0 (oxjob #1299 withdrawn / #1312, 2026-09-22): works loses `pubmed_publication_types`
# (added in 12.1.0 the day before; data never reached ES, the walden branch was never merged,
# so no live query can have depended on it). Jason, 2026-09-22: a raw 85-value PubMed facet
# beside `type` and the coming `study_design` is a second type taxonomy; the study-design
# half ships under #1312 instead. GUI facet reverted in openalex-gui 76fa86f6; help section
# removed. The removal of a property is a MAJOR bump by the table above. Bump authorised by
# Jason's 2026-09-22 "get rid of the raw field entirely". = MAJOR.
# 14.0.0 (oxjob #1340, 2026-09-23): authors loses the `observed_orcids` FILTER (added 12.1.0,
# three days old, never in the OQL corpus; the response field, the ID lookup and the GUI
# column all stay). In its place the existing ORCID filters gain list semantics: works
# `authorships.author.orcid` / `author.orcid` and authors `orcid` match the primary OR any
# ORCID observed on the author's profile (same shape as sources `issn` vs `issn_l`). Jason,
# 2026-09-23, final after three reversals: "no new filters", remap the existing ones. The
# removal of a property's filter action is a MAJOR bump by the table above; bump approved
# by Jason 2026-09-23 in the #1340 brief. = MAJOR.
# 14.1.0 (oxjob #1312, 2026-09-25; approved by Jason 2026-09-25): new `study-designs` registry
# entity (seven PubMed-backed values: randomized-controlled-trial, clinical-trial,
# observational-study, case-report, systematic-review, meta-analysis, study-protocol; ES
# study-designs-v1 built by walden) + works `study_designs` (select) and `study_designs.id`
# (filter/group_by, entity study-designs, category aboutness beside SDG, OQL "study design",
# born supported_by ["gui"]). Purely additive: classify_properties_diff.py says MINOR.
# 14.2.0 (oxjob #1463, 2026-10-01; approved by Jason 2026-10-01): keywords gains `description`
# (one-sentence description) and `ids` ({openalex, wikidata}), both select-only columns. They
# shipped in 00117ec without a snapshot regen, which turned the drift gate red; this catches
# the snapshot up. Purely additive: classify_properties_diff.py says MINOR.
# 14.3.0 (sub-awards, 2026-10-01; version set by Rohan): awards gains `parent_awards`, `sub_awards` (first 100) and
# `sub_awards_count` (select), plus filters `parent_awards.id`, `sub_awards.id`, `parent_awards.funder.id`, `sub_awards.funder.id`,
# `parent_awards.relationship`, `sub_awards.relationship` (component | sub_award), `has_parent_award` (exists on the parent list)
# and `sub_awards_count` (range). Data: walden Nightly Grants award_relations (71789f19). Purely additive:
# classify_properties_diff.py says MINOR.
# 14.4.0 (oxjob #1464, 2026-10-02; Jason's ship yes 2026-10-02 05:00 CT): keywords
# `display_name_alternatives` (select-only, label "alternate names"). Purely additive:
# classify_properties_diff.py says MINOR.
# 14.5.0 (oxjob #1521, 2026-10-03; Jason's ship yes for the whole title-abstract-keywords package,
# 2026-10-03 05:31 CT): works gains the filters `title_abstract_keywords.search` and `.search.exact`
# (title/abstract text OR the keywords a query phrase names; OQL "title/abstract/keywords") and the
# select column `rerank_score` (Jev's p(relevant) under rerank=true). Purely additive:
# classify_properties_diff.py says MINOR.
# 14.6.0 (oxjob #1524, 2026-10-03; Jason's yes to locations as a collection type, 2026-10-03
# 07:32 CT): locations gains the same-type `collection` filter (`/locations?filter=collection:col_x`),
# matching the namespaced location ids a locations collection holds. Purely additive:
# classify_properties_diff.py says MINOR.
# 14.7.0 (oxjob #1526, 2026-10-03; Jason's ship yes 2026-10-03 08:33 CT): new filters
# authors `topics.subfield.id`, `topics.field.id`, `topics.domain.id`; sources `topics.subfield.id`;
# institutions `topics.subfield.id`, `topics.field.id`, `topics.domain.id`, `geo.region`, `geo.city`
# (OQL "subfield", "field", "domain", "region", "city"; GUI facets in openalex-gui). Purely additive:
# classify_properties_diff.py says MINOR.
# 14.8.0 (oxjob #1526, 2026-10-03; Jason's "Yes, build it!" 2026-10-03 09:30 CT): query-time join
# filters (core/join_resolver.py; class JoinField, filter only: no sort, no group_by). Works:
# `primary_location.source.country_code`, `.is_global_south`, `.is_ojs`, `.is_high_oa_rate`,
# `.is_preprint_repository`, `.summary_stats.h_index`, `.summary_stats.2yr_mean_citedness`,
# `primary_location.source.host_organization.country_code`, `funders.country_code`,
# `authorships.institutions.geo.region`, `.geo.city`; sources `host_organization.country_code`;
# authors `last_known_institutions.geo.region`, `.geo.city`; awards `funder.country_code`.
# GUI facets in openalex-gui. Purely additive: classify_properties_diff.py says MINOR.
# 14.9.0 (oxjobs #1521 + #1512, 2026-10-03; Jason's yes 2026-10-03 10:51 CT): works
# `title_and_abstract.search` display_name "title/abstract" -> "title-abstract" and
# `title_abstract_keywords.search` "title/abstract/keywords" -> "title-abstract-keywords"
# (slashes separate namespaces and ids in OpenAlex ids: fields/27, doi:10.1038/...). The
# slash forms become aliases, so every query valid yesterday still parses; param names unchanged.
# Display-name tweak + alias additions = MINOR.
# 15.0.0 (oxjob #1300, prepared 2026-10-02 on branch oxjob1300-sdg-replace; ships with the
# works-v36 index swap; changes approved by Jason 2026-10-02 05:02 CT, Decision 9; 15.0.0 approved in advance
# 2026-10-03 13:23 CT, Decision 10; shipped 2026-10-04 after the 2026-10-03 works-v36 swap): works loses
# `x_sdgs.id` (filter/group_by, OQL "experimental SDGs") and the `x_sdgs` column, the shadow
# added in 12.2.0. No shadow: the Jev-trained classifier now fills
# `sustainable_development_goals` itself (same shape, same ids). Works gains the column
# `sustainable_development_goals_aurora` (output/select only, label "deprecated Aurora SDGs"):
# Aurora's tags frozen in October 2026, removed in November 2026. The removal dominates:
# classify_properties_diff.py says MAJOR. If another bump lands on master first, rebase and
# take the next MAJOR.
# 15.1.0 (oxjob #1307, 2026-10-05; Jason's "Yes" 15:46 CT to "That releases API version 15.1.0"): keywords gain
# `primary_topic` and `topics` (related topics, a work's topic object shape; score = share of the keyword's works in
# the topic) with filters `primary_topic.id` ("primary topic") and `topics.id` ("related topics"); topics gain
# `legacy_keywords` (the old CWTS strings) while `keywords` becomes characteristic keyword objects, label
# "characteristic keywords" (old words stay aliases). Additive: classify_properties_diff.py says MINOR.
# 15.2.0 (oxjob #1555, 2026-10-08; Jason's yes 2026-10-08 10:58 CT: "Do it and
# bump the register. Approved."): OQL input aliases from Haiku's cow paths, `id` for
# `ids.openalex` on every entity and `institution continent` for works
# `authorships.institutions.continent`. Alias additions = MINOR. (Built as 15.1.0 on the branch; master
# reached 15.1.0 first with #1307, so this is 15.2.0.)
# 15.3.0 (oxjob #1555, 2026-10-09; Jason's "Yes" 18:14 CT to adding "last known institution country" and
# "country" as words on author queries, which bumps the properties version): authors
# `last_known_institutions.country_code` gains the OQL input aliases `last known institution country`, `last known
# country` and `country` (#1494's log: 8 refusals). Alias additions = MINOR.
# 16.0.0 (oxjob #1555, 2026-10-09; Jason's "Yes" 18:35 CT to taking back the `country` word on author queries,
# a MAJOR bump): authors `last_known_institutions.country_code` drops the aliases `country` and `last known country`
# added in 15.3.0 about 20 minutes earlier (no outside use). Last known institution is our guess from the
# publication record and isn't foregrounded; "Brazilian researchers" read from the record
# (`get authors in [Brazil](BR) who published works where ...`). `last known institution country` stays.
# 17.0.0 (oxjob #1554, 2026-10-10; Jason's "Go" 07:24 CT to "This makes it API version 17.0.0, a major version"):
# works gain `volume` {id, display_name}, the work this work is part of (a chapter's book), with the filter/group_by/
# sort `volume.id` (OQL "volume", a work id). The citation's volume number `biblio.volume` leaves the catalog
# (Jason, 07:05 CT: "volume number just drops support completely"): no OQL word, no GUI facet, not documented; it
# stays in the work record and the REST filter is unlisted (#498), still executing for legacy callers. A property
# removed = MAJOR per classify_properties_diff.py.
# 17.2.0 (oxjob #1570, rebased 2026-10-14 over 17.1.0 on branch af1570-ff-fix4; ships with the walden Nightly Grants funding-flows
# release, not before): awards gain `amount_usd` + `amount_usd_basis` (the amount at the start-date exchange rate; `amount` and
# `currency` unchanged), `recipient_countries` [{country_code, share, amount_usd, basis}] and `recipient_regions`
# [{code, vocabulary, display_name, share}] (where the money lands), and `research_scope` {is_research, basis, tier}; filters
# `amount_usd` (range, so `sort=amount_usd.sum` works in group_by), `amount_usd_basis`, `recipient_countries.country_code`,
# `recipient_countries.continent`, `recipient_countries.basis`, `recipient_regions.code`, `has_recipient_country`,
# `research_scope.is_research`, `research_scope.basis`. Purely additive = MINOR. Needs the awards-v4 mapping patch
# (walden PatchAwardsV4FundingFlows) first. If another bump lands on master first, rebase and take the next MINOR.
# 17.3.0 (oxjob #1570, 2026-10-16, branch af1570-recipient-filters): awards gain filters `recipients.id` (OpenAlex institution
# id, short or full form) and `recipients.ror` (bare or https://ror.org/ form) on the existing `recipients` field, against
# the `recipients_full` keyword sibling already in the awards-v4 mapping (walden PatchAwardsV4FundingFlows). Purely
# additive = MINOR. Ships after 17.2.0; if another bump lands on master first, rebase and take the next MINOR.
# 17.4.0 (oxjob #1823, 2026-10-26): institutions gain range filters/sorts `works_count_with_children` (works linked to
# the institution or its child institutions, all levels) and `works_count_with_children_and_predecessors` (also the
# institutions it replaced: what the lineage filter returns). Purely additive = MINOR.
# 17.5.0 (oxjob #1513, 2026-10-27): works `referenced_works` gains group_by (its alias `cites` always grouped; the 2022
# "times out" refusal is gone now that cited-work groups use execution_hint map). Purely additive = MINOR. Under Jason's
# standing authority (as 17.4.0 was).
# 18.0.0 (oxjob #1900, 2026-10-28): `sort` leaves 22 filters that hold no value to sort by (works cited_by, related_to,
# mag_only, topics_count, the has_oa_*_version and continent filters; authors scopus; sources is_in_jstage*; concepts
# summary_stats.*; institutions x_concepts.id; awards lead_investigator.* and continents). Every one of those sorts
# answered HTTP 500, so no working query changes; they now answer a JSON 400 (core.sort.sort_refusal). Removing an
# action is MAJOR per classify_properties_diff.py. Under Jason's standing authority.
# 19.0.0 (oxjob #1901, 2026-10-28): 8 filters on values no record stores leave the catalog and answer a JSON 400
# (Field filter_refusal): authors scopus; concepts summary_stats.2yr_mean_citedness / h_index / i10_index;
# institutions x_concepts.id (with its concept.id / concepts.id keys); sources is_in_jstage, is_in_jstage_since_year;
# works topics_count. Each answered a silent 0 for every value (the field isn't in the index), so no query that
# found anything changes. Removing a property is MAJOR per classify_properties_diff.py. Under Jason's standing authority.
# 19.1.0 (oxjob #1917, 2026-10-29): sync filters on every entity, as help.openalex.org (api/filtering, access/sync)
# promises: awards gain from_created_date / to_created_date / from_updated_date / to_updated_date (it had none: HTTP 400
# though 119,624 awards changed on 29 Oct); the 21 entities that had only from_* gain to_created_date / to_updated_date
# (works, authors, sources had them). 46 properties, purely additive = MINOR. The proxy's paid-plan gate
# (src/syncGate.ts) already covers every from_/to_ created/updated field. Under Jason's standing authority.
# 20.0.0 (oxjob #1300, 2026-11-02): works lose the deprecated column `sustainable_development_goals_aurora` (Aurora's
# SDG tags frozen in October 2026), removed in November 2026 as announced in 15.0.0 and on help.openalex.org
# (api/deprecations). `select=` naming it answers a 400 that says it was removed and names
# `sustainable_development_goals` (core.utils.REMOVED_SELECT_FIELDS). A column removed = MAJOR per
# classify_properties_diff.py. Under Jason's standing authority.
# 21.0.0 (oxjob #400, 2026-11-03): works `raw_affiliation_strings.search` becomes an alias (alternate_of) of
# `raw_affiliation_strings.search.exact`. The field was never stemmed (standard analyzer), so `.search` named a mode it
# didn't have; both names run the same engine query and stay accepted everywhere (no URL breaks). The catalog lists only
# `.search.exact`, which gains the aliases `affiliation` / `raw affiliation string`, the alternate key, category `other`
# and the GUI. A top-level property removed = MAJOR per classify_properties_diff.py (as 6.0.0 did for default.search).
# Direction set with Jason 2026-06-14; shipped under his standing authority.
# 22.0.0 (oxjob #1836, 2026-11-03): works `type_crossref` leaves the catalog and answers a JSON 400 (Field
# filter_refusal), as #1901 did for 8 others: no work carries the field (`type_crossref:!null` = 0, with xpac too), so
# every value answered a silent 0. The message points to `primary_location.raw_type:` (the source's own label, e.g.
# journal-article on 124M works) and `type:`. A property removed = MAJOR per classify_properties_diff.py. Under Jason's
# standing authority.
# 22.1.0 (oxjob #594, 2026-11-04): authors' "institution" is the last known institution with its child organizations
# (`last_known_institutions.lineage`, display_name "institution", now GUI-faceted), as works' "institution" is; the id
# alone is "exact institution" (was "institution"). No filter key changes: `last_known_institutions.id:` URLs keep
# their exact meaning. The OQL word `last known institution` now means lineage (`exact last known institution` = the
# id), which the OQL gate covers, not this version. Labels + supported_by = MINOR per classify_properties_diff.py.
# Ticket 22523 (Universite de Lorraine). Under Jason's standing authority.
# 22.2.0 (oxjob #2064, 2026-11-06): works gain `is_traditional` (filter, group_by, column): true = the work's type is
# one of the 14 traditional types (core/work_type_classes.py), false = any other type; the filter expands to a terms
# query on `type` (no reindex) and each work object computes the value from its type. Work types gain the response
# column `is_traditional` (openalex.common.work_types, synced to work-types-v1). Decided by Jason + Kyle (5-6 Nov,
# charter plans/worktype.md § 2). Two properties added = MINOR per classify_properties_diff.py. Under Jason's standing
# authority.
# 23.0.0 (2026-11-09): awards columns gain the entity_type their works siblings have. awards/fields.py never called
# annotate_entity_types, and institution_awarded.id / .lineage and recipients.id were not in ENTITY_ID_PARAM_TYPES, so
# the GUI's Advanced search value picker had no entity to search ("awarded institution is university of helsinki" said
# No matches, though the filter finds 1,123 awards). 13 properties: institution_awarded.id / .lineage and recipients.id
# -> institutions (every live value is an I-id); institution_awarded.country_code -> countries, .continent ->
# continents; primary_topic.* and topics.* id / domain / field / subfield -> topics / domains / fields / subfields.
# institution_awarded.type stays untyped (one value is outside the institution-types vocab). An entity_type transition
# = MAJOR per classify_properties_diff.py (precedent 7.0.0). Requested and approved by Kyle 2026-11-09.
# 23.1.0 (oxjob #1847, grants on author and institution profiles, 2026-11-09): awards gain the filters
# `lead_investigator.author.id` and `investigators.author.id` (an OpenAlex author id, short or full; a merged-away id also matches
# its winner) on the keyword `lead_investigator.author.id` / `investigators_full.author.id`, and each investigator carries its
# author {id, display_name, orcid} and institutions[] (works' dehydrated institution; [] until filled) as works' authorships do
# (Rohan + Casey 11-09); authors and institutions gain the range filter and
# sort `awards_count` and the column `awards_api_url`. Purely additive = MINOR per classify_properties_diff.py. The version line is
# set by Rohan (the human in the loop); Casey and Jason informed.
# 23.2.0 (2026-11-11, oxjob #2168): client_registry.json refreshed for the GUI's award facets (openalex-gui 31a8d069).
# supported_by [] -> ["gui"] on awards.investigators.author.id, awards.lead_investigator.author.id, authors.awards_count
# and institutions.awards_count (so OQL accepts ?filter=investigators.author.id:A..., which fell out as "invalid");
# awards.funder.ror ["gui"] -> [] (the GUI stopped offering it: the index has no funder.ror values). The two author-id
# filters get display names "investigator profile" / "lead investigator profile" ("investigator" is the name column).
# supported_by and display_name transitions = MINOR per classify_properties_diff.py. Version set on Kyle's explicit
# approval in chat 2026-11-11 (precedent 23.0.0); Jason and Casey informed.
# 23.3.0 (oxjob #1847 item 9, investigators' institutions; Rohan 11-10): awards gain the filters
# `lead_investigator.institutions.id` and `investigators.institutions.id` (works' authorships.institutions.id: an institution id,
# short or full, entity type institutions) on the keyword `lead_investigator.institutions.id` / `investigators_full.institutions.id`,
# which Nightly Grants fills from #9's institutions[] on each person. Purely additive = MINOR per classify_properties_diff.py. The
# version line is set by Rohan.
# 23.4.0 (oxjob #2125, topics, keywords and SDGs on grants): awards gain the filters `keywords.id` and
# `sustainable_development_goals.id` (works' params and values; awards-v4 maps both as the works index does) and the columns
# `keywords` and `sustainable_development_goals` [{id, display_name, score}]. Purely additive = MINOR per
# classify_properties_diff.py. The version line is set by Rohan.
# 23.5.0 (Casey's awards API review, 2026-11-12): funders gain the columns `works_api_url` and `awards_api_url` (the queries
# that list what works_count and awards_count count, as authors and institutions have them; built from the id, not stored).
# Two properties added = MINOR per classify_properties_diff.py. The same change serves DOIs as https://doi.org/... on awards
# (`doi`, `funder.doi`) and funders (`ids.doi`), whose filters now take that form too, and `summary_stats.2yr_mean_citedness`
# to 2 decimals on funders and sources: output values only, no property changes. The version line is set by Rohan.
# 24.0.0 (oxjob #2065, 2026-11-13): parent and child works. Works gain the columns `parent_works` [{id, display_name,
# relationship}], `lineage` (the work, then its ancestors nearest first) and `child_works_count`, with the filters
# `parent_works.id` (group_by too), `parent_works.relationship` (group_by too; entity relationships), `has_parent_work`
# (group_by too), `lineage` (filter only: `lineage:W1` is W1 and every work under it) and `child_works_count` (range,
# sort; a work with no stored value counts as 0). New entity `relationships` (volume, component, data-series, part;
# ES work-relationships-v1, built by walden). Works `volume` and `volume.id` (17.0.0, oxjob #1554) are RETIRED: the
# column leaves the record and the filter, group_by, sort and select answer a JSON 400 naming `parent_works.id` /
# `parent_works` (Field filter_refusal; core.utils.REMOVED_SELECT_FIELDS). Two properties removed = MAJOR per
# classify_properties_diff.py. Jason approved retiring `volume` on 13 Nov 2026: "let's make our users bite the bullet
# on this one so that we can move faster."
# 24.1.0 (oxjob #1490, Jason 15 Nov 2026): relationships gain the column `standard_terms` [{vocabulary, term, url}]: the same
# link in standard vocabularies (Dublin Core and schema.org isPartOf, DataCite IsPartOf, Crossref isPartOf, DCAT inSeries),
# so RDF users get their predicate while relationship values stay nouns that name the link. One property added = MINOR per
# classify_properties_diff.py. Jason approved the field in session '1490: work-to-work links'.
# 24.2.0 (oxjob #2264, Jason 15 Nov 2026, oxjobs plans/retractions.md § 5 decisions 1-2): works gain the column and filter
# `is_pulled` (group_by, sort; OQL "pulled"): the publisher, host or authors retracted, withdrew or removed the work; true on
# every is_retracted work. A doc walden hasn't re-stamped since the field shipped reads false, and `false` is NOT true. One
# property added = MINOR per classify_properties_diff.py. Jason named the field (decision 2) and kept the design on 16 Nov.
# 24.3.0 (oxjob #2075, shape approved 2026-11-18): new `contributor-roles` registry entity (the 14 CRediT roles,
# conceptualization ... writing-review-editing; ES contributor-roles-v1, built by walden) and, on works, each authorship
# gains `contributor_roles` [{id, display_name}] ([] when none). No works filter or group_by for roles: a role is a fact
# about one person's place on a work, so OQL asks it that way (`get works with [A](A1) in the role [Software](software)`,
# query_translation/same_authorship.py, oxjob #2537), with no URL filter. Purely additive: classify_properties_diff.py
# says MINOR (entity added).
# 24.4.0 (oxjob #2238, 2026-11-21): client_registry.json refreshed after the website gained filter facets for
# institutions and sources `is_global_south` and awards `keywords.id` and `sustainable_development_goals.id`
# (openalex-gui dec21120), so their supported_by goes [] -> ["gui"]. supported_by only = MINOR per
# classify_properties_diff.py. Clears the curated-core parity step, red since 6 Nov (e45990e).
# 24.5.0 (oxjob #2481, 2026-11-21): reviewed_by_count, link_type, /link-types (additive). Works gain
# `reviewed_by_count` (range filter, sort; a work with no stored value counts as 0; OQL "reviewed by count") and
# `parent_works.link_type` (filter, group_by; entity link-types; the new name of parent_works.relationship, read from
# the same index field; OQL "link type to parent work"). New registry entity `link-types` (citation, review, volume,
# component, data-series, part; ES link-types-v1, built by walden) beside `relationships`, which gains `review`.
# Nothing removed or renamed: classify_properties_diff.py says MINOR.
# 24.6.0 (oxjob #2075 D11 round one, shape approved 2026-11-22): /contributor-roles records gain `standard_terms`
# [{vocabulary, term, url}] (the role in other vocabularies; the /link-types shape), and the vocabulary gains `editor`
# (ids.credit null). One property added = MINOR per classify_properties_diff.py.
# 24.7.0 (oxjob #2177, ruling D35, shape approved 2026-11-21): arXiv ids, first class like PMIDs. Works list
# `ids.arxiv` (was unlisted; https://arxiv.org/abs/<id>, OQL "arXiv ID", a GUI filter and column) and gain `has_arxiv`
# (OQL "has arXiv ID"); `arxiv` is the short name of `ids.arxiv`, as pmid is of ids.pmid. Additive: MINOR per
# classify_properties_diff.py.
# 24.8.0 (oxjob #2264, shipped 2026-11-23; the shape was approved 22 Nov 2026, oxjob #2264): pull notices (additive). Works
# gain the column `pull_notice_works` [{id, display_name, link_type}] (the notices that retracted, withdrew or removed
# the work, oldest first; [] when none) and the filters `pull_notice_works.id` (group_by too; OQL "pull notice") and
# `pull_notice_works.link_type` (group_by too; entity link-types; OQL "pull notice link type"). Both bring pulled works
# back, as is_pulled does. link-types and relationships gain retraction, withdrawal and removal; their records'
# standard_terms gain `match` (SKOS level). Nothing removed or renamed: classify_properties_diff.py says MINOR.
# 24.9.0 (oxjob #2437, shipped 2026-11-23; the shape was approved 21 Nov 2026): what kind of agent an author is
# (additive). New `author-types` registry entity (human, organization, software-agent; ES author-types-v1, built by
# walden; shaped like link-types: standard_terms, works_count, works_api_url). Authors gain the column and filter `type`
# (group_by, sort; entity author-types); works gain `authorships.author.type` (filter, group_by; entity author-types;
# OQL "author type"), and each authorship's `author` object gains `type` (null when not stated). Nothing removed or
# renamed: classify_properties_diff.py says MINOR.
# 24.10.0 (oxjob #2398, name approved 23 Nov 2026, policy-decisions RULINGS.md D29): sources gain the search filter
# `host_organization_name.search` (OQL "host organization name"; a GUI filter): words in the name of the source's
# host, a publisher or the institution behind a repository, on the analyzed host_organization_name.autocomplete
# subfield (no index change). One property added = MINOR per classify_properties_diff.py.
# 24.11.0 (oxjob #2680, shape approved 29 Nov 2026): authors gain `is_claimed`, a boolean column and filter (group_by;
# OQL "claimed"): the profile has an approved claim, its owner signed in and was verified. A yes/no only, never who
# or when. A doc without the field counts as false (walden writes it as profiles re-stamp). One property added =
# MINOR per classify_properties_diff.py.
# 24.12.0 (oxjob #1709, policy ruling D19, 30 Nov 2026 (publication_date_precision)): works gain
# `publication_date_precision`, a column and filter (group_by; OQL "publication date precision"; a GUI filter): how
# much of publication_date the work's record states, day, month or year, null when we can't tell. publication_date
# itself is unchanged. One property added = MINOR per classify_properties_diff.py.
# 24.13.0 (oxjob #2600, shape approved 4 Dec 2026, rulings D37 and sold-vs-stolen): sources gain `is_suspected_hijacked`
# (OQL "suspected hijacked"; a GUI filter): the source is the copy of a stolen journal title, minted as "<Journal>
# (suspected hijacked)". Works gain it in the location source object, with filters primary_location.source.is_suspected_hijacked
# and locations.source.is_suspected_hijacked. false = not flagged, never checked clean; a doc without the field counts
# as false (walden writes it on works only when true). Three properties added = MINOR per classify_properties_diff.py.
# 24.14.0 (oxjob #2326 decision 6, Rohan Mantena 2026-12-04 11:08 PT, cos-1203 session (Rohan: 'jst do the NIH summarise and NIH by year'; 11:2x 'why cant 1-3 go in now')): awards gain `amounts_by_year`, returned only (no filter, sort or
# group_by): an NIH project's funded years [{year, amount, currency, funder_award_id}], adding up to `amount` when it
# shows one; [] for every other award. `amount` stays a number. One property added = MINOR per classify_properties_diff.py.
# 24.15.0 (oxjob #2326, IAMHRF ask 3, Rohan Mantena 2026-12-04 11:2x PT, cos-1203 session (Rohan: 'why cant 1-3 go in now', items 1-3 = NIH per-year, summaries, old NIH numbers)): awards gain `alternate_funder_award_ids`, returned only (the
# funder_award_id filter reads it): an NIH project's old year-specific numbers; [] for every other award. One property
# added = MINOR per classify_properties_diff.py.
# 25.0.0 (oxjob #3042, 2026-12-07): 11 works filters on values no work stores leave the catalog and answer a JSON 400
# (Field filter_refusal), as 19.0.0 did (oxjob #1901): concepts_count, fulltext_origin, apc_list.provenance,
# apc_paid.provenance, datasets, has_embeddings and the five institution_assertions.* filters. No work stores them
# (default and xpac corpora), so every positive value answered a silent 0; their null and negated forms matched every
# work, and none was sent in a 7-day sample of API traffic. Removing a property is MAJOR per classify_properties_diff.py.
# 25.1.0 (oxjob #3090, 2026-12-08): works gain `ids.isbn`, a book's ISBNs as ISBN-13 (a list; only books carry it,
# as sources carry ids.issn), with filters ids.isbn and isbn (OQL "ISBN"; a GUI filter and column). Any ISBN form is
# read: ISBN-10 or ISBN-13, with or without hyphens. One property added = MINOR per classify_properties_diff.py.
# 25.3.0 (oxjob #2853, Casey 2026-12-10 16:49 CT, "Go on both", relayed by the Chief of staff): sources gain `ids.nlm`
# (a filter, eq/or/null): the journal's NLM IDs, the id PubMed and NLM's catalog use, a list (a renamed journal holds
# one per title). One property added = MINOR per classify_properties_diff.py.
# 26.0.0 (oxjob #3353, Casey 2026-12-12 "We don't need to ask Jason. If it makes sense we can update it"): domains'
# `fields.id` and fields' `subfields.id` filters become id terms (number -> string, no `range`): as numeric ranges over
# URL ids they matched nothing (/domains?filter=fields.id:27 -> 0), so no working query breaks. Type and operator
# changes = MAJOR per classify_properties_diff.py.
# 26.1.0 (oxjob #2788, Jason 2026-12-12, RULINGS section 3): works gain `has_ai_disclosure` (a filter, group_by, sort; OQL "has AI
# disclosure"; a GUI filter): the work itself says AI was used to make it; and the column `ai_disclosure`: that statement, word
# for word, first 100 words. A doc without the fields reads false and null: no statement found, not "no AI used". Two
# properties added = MINOR per classify_properties_diff.py.
# 26.2.0 and 26.3.0 (oxjob #3396, 2026-12-13): supported_by follows the website's field pickers: works `raw_author_name.search`
# (OQL "byline") and awards `has_proposal` gain "gui". 26.2.0 also took "gui" off works `parent_works.relationship`, an
# alias the curated-core check still expects; 26.3.0 put it back. No property added or removed = MINOR per classify_properties_diff.py.
# 26.5.0 (oxjob #3262, Launch A; 26.4.0 was never public): the clinical-trials entity joins the catalog, with its two lists (trial-statuses,
# intervention-types). Contributor roles gain the column `clinical_trials_count`. Entity and property added = MINOR per
# classify_properties_diff.py.
# Trials are public by default since 30 Dec 2026, so the number for the catalog without them (26.5.0 at the end) is gone:
# CLINICAL_TRIALS_PUBLIC=0, the way to hide them again, leaves the trials out and the version as it is.
# 26.6.0 (oxjob #3262, Launch B, with CLINICAL_TRIALS_WORKS_PUBLIC): works gain `clinical_trials` (id, reports_results,
# registration_numbers), has_clinical_trials, cited_by_clinical_trial and cited_by_clinical_trial_count. Properties added
# = MINOR.
# 26.4.0 / 26.6.0 / 26.7.0 (oxjob #2437, shape approved by Jason 19 Dec 2026): authors gain ids.ror and the ids.ror / ror
# filters (an organization author's ROR ID). Properties added = MINOR, each branch one step, as 5a0d1aee did. 26.4.0 named
# only the never-served trials catalog of d32f0d59; production served 26.3.0 until this change.
# 27.0.0 / 27.1.0 (oxjob #3255, 21 Dec 2026, before Launch A; as 26.0.0, Casey 2026-12-12: "If it makes sense we can
# update it", and Jason's standing authority of 2026-10-25): the clinical-trials filters on fields no trial holds
# (primary_topic.*, topics.*, keywords.id, sustainable_development_goals.id, has_content.markdown) and on the 23
# registries OpenAlex holds no records from (ids.eudract, ids.ctis, ...) refuse with why and what to use
# (clinical_trials.fields.EMPTY_FIELD_REFUSALS, SERVED_REGISTRIES): each answered only 0. Properties removed = MAJOR,
# on the trials branches only; the catalog production serves until launch (26.4.0) has no trials and is unchanged, and
# no public query breaks, since the entity was never public.
# 26.5.0 / 27.1.0 / 27.2.0 (oxjob #2726, Jason and Kyle 27 Dec 2026, RULINGS section 3): authors' nine
# last_known_institutions.* filters are named "last known institution ..." (were "institution", "exact institution",
# "institution country" ..., "last institution ROR" ...): they come from the author's papers, not from where the author
# works now. Every old name stays an input alias. Labels and aliases = MINOR, each branch one step. 26.5.0 and 27.1.0
# named only never-served trials catalogs; production served 26.4.0 until this change.
# 27.3.0 / 27.4.0 (oxjob #4249, 29 Dec 2026): once "classifiers" joins CLINICAL_TRIALS_FILLED_STEPS, clinical trials gain
# the columns primary_topic, topics, keywords and sustainable_development_goals (in the trials schema from the start, held
# until filled) and reopen the ten filters on them that 27.0.0 closed (group_by too). Fourteen properties added = MINOR.
# Without the step the catalogs are 27.1.0 and, with CLINICAL_TRIALS_WORKS_PUBLIC, 27.2.0. Production served 27.3.0 from
# 30 Dec 2026.
# 27.4.0 / 27.5.0 (oxjob #4249, 30 Dec 2026): client_registry.json refreshed for the website's seven topic, keyword and SDG
# filters on clinical trials, so those properties' supported_by gains "gui" = MINOR. 27.5.0 is
# CLINICAL_TRIALS_WORKS_PUBLIC's; 27.4.0 had named only that never-served catalog.
# 27.2.0 / 27.3.0 / 27.5.0 / 27.6.0 (oxjob #4071, field agreed by Jason and Kyle 27 to 31 Dec 2026): authors gain
# `current_institutions` (the shape of last_known_institutions, [] when nobody has set it), with filters and group_by on
# .lineage (OQL "current institution"), .id ("exact current institution") and .ror: where the author works now, set by them
# or a curator, never read off papers. Properties added = MINOR, each branch one step.
_TRIALS_CLASSIFIED = "classifiers" in settings.CLINICAL_TRIALS_FILLED_STEPS
PROPERTIES_VERSION = (("27.6.0" if _TRIALS_CLASSIFIED else "27.3.0") if settings.CLINICAL_TRIALS_WORKS_PUBLIC else
                      ("27.5.0" if _TRIALS_CLASSIFIED else "27.2.0"))

# ┌─ AGENT/HUMAN: keep in lockstep with query_translation/views.py:_resolve_entity ─┐
# │ OQO entity support lives in TWO places (#334): this dict (auto-introspected →   │
# │ the validator accepts the entity) AND `_resolve_entity` (hand-maintained → the  │
# │ executor runs it). Adding an entity here WITHOUT a `_resolve_entity` branch     │
# │ makes a query validate but 400 `invalid_entity` at execution. Wire BOTH.        │
# └─────────────────────────────────────────────────────────────────────────────────┘
# OQO entity type (== oqo.get_rows / validator.VALID_ENTITIES) -> fields module.
# Hyphenated OQO types map to underscored package names.
ENTITY_FIELDS_MODULES = {
    "works": "works.fields",
    "authors": "authors.fields",
    "institutions": "institutions.fields",
    "sources": "sources.fields",
    "publishers": "publishers.fields",
    "funders": "funders.fields",
    "topics": "topics.fields",
    "keywords": "keywords.fields",
    "concepts": "concepts.fields",
    "domains": "domains.fields",
    "fields": "fields.fields",
    "subfields": "subfields.fields",
    "countries": "countries.fields",
    "continents": "continents.fields",
    "languages": "languages.fields",
    "licenses": "licenses.fields",
    "indexes": "indexes.fields",
    "oa-statuses": "oa_statuses.fields",
    "sdgs": "sdgs.fields",
    "source-lists": "source_lists.fields",
    "source-types": "source_types.fields",
    "study-designs": "study_designs.fields",
    "contributor-roles": "contributor_roles.fields",
    "author-types": "author_types.fields",
    "relationships": "relationships.fields",
    "link-types": "link_types.fields",
    "institution-types": "institution_types.fields",
    "work-types": "work_types.fields",
    "awards": "awards.fields",
    "locations": "locations.fields",
}

# Entities that answer only callers who may see them until their launch (oxjob #3262: clinical trials, hidden by
# core.release_gate until settings.CLINICAL_TRIALS_PUBLIC). Looked up by name they resolve for such a caller, so the
# OQO and the /query paths run them; iterated they are absent, so /properties, the generated docs and the snapshot
# never list them before launch.
HIDDEN_ENTITY_FIELDS_MODULES = {"clinical-trials": "clinical_trials.fields"}


def _trials_visible():
    from core.release_gate import trials_visible   # read per call, so a stub of the gate is seen
    return trials_visible()


class GatedEntities(GatedDict):
    """The public entities, plus hidden ones that a lookup by name finds for a caller who may see trials
    (release_gate.trials_visible); once trials are public they sit in the public dict and this is a plain dict in
    effect."""

    def __init__(self, public, hidden):
        super().__init__(public, hidden, _trials_visible)


def _hidden_from_caller(entity_type):
    """A hidden entity this caller may not see: per-entity caches answer it as unknown, whoever warmed them."""
    return entity_type in ENTITY_FIELDS_MODULES.hidden and entity_type not in ENTITY_FIELDS_MODULES


def _gated_modules():
    import settings

    public = dict(ENTITY_FIELDS_MODULES)
    if settings.CLINICAL_TRIALS_PUBLIC:
        public.update(HIDDEN_ENTITY_FIELDS_MODULES)
    return GatedEntities(public, HIDDEN_ENTITY_FIELDS_MODULES)


ENTITY_FIELDS_MODULES = _gated_modules()


# --- supported_by inputs (#420) --------------------------------------------
# The `gui` half of each property's `supported_by`: which params the openalex-gui
# facet picker filter-facets, read from the vendored client registry (the same
# committed artifact the properties-gate subset/label checks ride; refresh with
# scripts/extract_client_registry.mjs against a local GUI checkout). Computed
# here at catalog build — this replaced the generated
# query_translation/input_alias_columns.py snapshot (+ its regen/check scripts),
# so there is no frozen middle layer left to drift. Fail-loud: a missing or
# unparsable registry file is a packaging bug, not a degradable condition —
# silently returning {} would strip `gui` from every property and OQL would
# quietly stop parsing every uncurated GUI-faceted column (the silent-count-0
# failure class).
_CLIENT_REGISTRY_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "scripts", "client_registry.json",
)
# client-registry entity spelling -> catalog key, where they differ (the GUI
# says "types"; the catalog says "work-types").
_CLIENT_ENTITY_ALIAS = {"types": "work-types"}


def _load_gui_filter_columns():
    """{catalog entity_type -> frozenset of GUI filter-faceted params}."""
    with open(_CLIENT_REGISTRY_PATH, encoding="utf-8") as f:
        registry = json.load(f)
    out = {}
    for client_entity, entries in registry.items():
        entity_type = _CLIENT_ENTITY_ALIAS.get(client_entity, client_entity)
        out[entity_type] = frozenset(
            param for param, cfg in (entries or {}).items()
            if "filter" in ((cfg or {}).get("actions") or [])
        )
    return out


_GUI_FILTER_COLUMNS = _load_gui_filter_columns()


def _resolve_supported_by(entity_type, param):
    """The `supported_by` surface set for one (entity, param): `gui` iff the GUI
    filter-facets it, `oxurl` iff the documented classic REST API surfaces it
    (works-only curated list). Callers only annotate params that exist in the
    live catalog, so membership is implicitly intersected with the registry
    (matching the retired regen script's `∩ catalog` rule)."""
    supported = set()
    if param in _GUI_FILTER_COLUMNS.get(entity_type, ()):
        supported.add("gui")
    if entity_type == "works" and param in OXURL_DOCUMENTED_WORKS_COLUMNS:
        supported.add("oxurl")
    return frozenset(supported)


def _build_entity_properties(entity_type, module_name):
    """Introspect one entity's live fields into {property_name: Property}.

    Each `Property` is also annotated (#381) with its canonical `display_name` +
    input `aliases`, resolved from `core.display_names` here — this is the layer
    that knows the owning `entity_type` (the same `param` can carry a different
    label per entity), which the entity-agnostic `Field.to_property()` cannot.
    The nullable `category` (#441) — a best-effort organizational grouping mirroring
    the GUI's facetConfigs categories — is resolved the same way (entity-aware,
    builder-layered, off the engine `Field`).
    """
    mod = importlib.import_module(module_name)
    fields_dict = getattr(mod, "fields_dict", None)
    if fields_dict is None:
        fields_dict = {f.param: f for f in getattr(mod, "fields", [])}
    out = {}
    for param, field in fields_dict.items():
        if isinstance(field, SearchField):
            field.entity = entity_type   # its validate() refuses by entity (oxjob #2606)
        display_name, aliases = resolve_display_name(entity_type, param)
        category = resolve_category(entity_type, param)
        out[param] = replace(
            field.to_property(),
            actions=_derive_actions(field),
            display_name=display_name,
            aliases=aliases,
            category=category,
            supported_by=_resolve_supported_by(entity_type, param),
        )
    return _fold_alternate_keys(out, entity_type)


def _derive_actions(field):
    """One field's full action set: the Field's declared affordances
    (filter / search; [] = synthetic transport) plus the DERIVED `sort` and
    `group_by` capabilities (#450), each taken from the real engine rule so the
    catalog can't drift from what the server executes:

      * sort — every filter-capable column. API-actual: `core/sort.py` resolves
        any registry field, but a sort on a search column or the `collection`
        transport 500s in ES (live-probed 2026-06-12) — so capability follows
        the `filter` action, the set that genuinely sorts.
      * group_by — filter-capable columns the live single-dim rule accepts
        (`core.validate.group_by_rejection`: no dates, no search fields,
        numerics only via GROUP_BY_RANGE_FIELD_EXCEPTIONS, minus
        DO_NOT_GROUP_BY / referenced_works).

    The `column` capability is NOT derived here — it comes from the result
    schema (`get_selectable_fields`) and is unioned in by `_merged_properties`
    / `get_entity_capabilities`, since column-only result fields have no engine
    `Field` at all."""
    actions = list(field.actions)
    if CAP_FILTER in actions:
        if getattr(field, "sortable", True):  # JoinField (#1526): filter only
            actions.append(CAP_SORT)
        if group_by_rejection(field) is None:
            actions.append(CAP_GROUP_BY)
    return actions


def _fold_alternate_keys(out, entity_type):
    """Identity realignment (#446): invert each alias's `alternate_of` so the
    CANONICAL property carries the alias `param`s under `alternate_keys`.

    Aliases are LEFT IN `out` (and so in `ENTITY_PROPERTIES`) on purpose — the
    filter API, OQO validator, OQL technical-column parse, and `get_property` all
    resolve a column by membership in this dict, so demoting an alias here would
    stop it resolving (it must keep working — it's demoted, not deprecated). The
    PUBLIC `/properties` render (`_merged_properties`) is where alias entries are
    finally dropped from the top-level catalog. This pass only annotates the
    canonical side; it changes nothing about how aliases resolve.

    A misconfigured `alternate_of` (canonical `param` absent from this entity) is
    left as-is and logged — fail loud rather than silently swallow the alias.

    An alias that is ALSO `unlisted` (#593) still resolves + canonicalizes like
    any alias, but is NOT folded into the canonical's public `alternate_keys` —
    unlisted means "accept, never advertise", and that trumps the advertisement
    this fold exists to produce. Used for the never-valid authors key
    `last_known_authorships.institutions.lineage`, manufactured by a GUI
    URL-rewrite bug (2026-01 → 2026-07) and living on in users' bookmarks.
    """
    alt_map = {}  # canonical param -> [alias params]
    for param, prop in out.items():
        if prop.alternate_of and not prop.unlisted:
            alt_map.setdefault(prop.alternate_of, []).append(param)
    for canonical, alias_params in alt_map.items():
        target = out.get(canonical)
        if target is None:
            print(
                f"WARNING [properties]: {entity_type}: alternate_of points at "
                f"'{canonical}', not a property of this entity "
                f"(aliases: {sorted(alias_params)}); leaving aliases as-is."
            )
            continue
        out[canonical] = replace(
            target,
            alternate_keys=sorted(set(target.alternate_keys) | set(alias_params)),
        )
    return out


def build_properties():
    """Build the full {entity_type: {property_name: Property}} catalog from live fields (hidden entities answer
    lookups by name only: GatedEntities)."""
    public = {e: _build_entity_properties(e, m) for e, m in ENTITY_FIELDS_MODULES.items()}
    hidden = {e: _build_entity_properties(e, m) for e, m in ENTITY_FIELDS_MODULES.hidden.items()}
    return GatedEntities(public, hidden)


# Built once at import (boot). Import is cheap — it only walks already-constructed
# Field objects; it does not touch Elasticsearch.
ENTITY_PROPERTIES = build_properties()

# OQO entity spellings whose PROPERTY-CATALOG key differs. The one case: OQL/OQO
# say `types` (the parser + VALID_ENTITY_TYPES spelling) while the catalog is
# keyed `work-types`. Was private to the validator (`ENTITY_ALIASES`), which
# left every OTHER registry consumer entity-blind for `types` — oql_lang's
# fallback parse/render resolved no fields there at all (#611 follow-up fix,
# 2026-07-17). Now the getters below resolve it, so callers can pass either
# spelling.
ENTITY_KEY_ALIASES = {"types": "work-types"}


def resolve_entity_key(entity_type):
    """The ENTITY_PROPERTIES key for an OQO get_rows spelling (identity for all
    but the aliased spellings, e.g. "types" → "work-types"). Does NOT guarantee
    the result is a known entity — unknown strings pass through unchanged."""
    if entity_type in ENTITY_PROPERTIES:
        return entity_type
    return ENTITY_KEY_ALIASES.get(entity_type, entity_type)


def get_entity_properties(entity_type):
    """Return {property_name: Property} for an entity type, or None if unknown.
    Accepts OQO spellings ("types") as well as catalog keys ("work-types")."""
    return ENTITY_PROPERTIES.get(resolve_entity_key(entity_type))


def get_property(entity_type, property_name):
    """Return the `Property` for one column, or None if entity/property unknown."""
    return ENTITY_PROPERTIES.get(resolve_entity_key(entity_type), {}).get(property_name)


def canonicalize_column_id(column_id, entity_type):
    """Map an alias spelling of a property to its single CANONICAL column_id (#455).

    A property has one identity but many spellings (`is_oa` == `open_access.is_oa`;
    `institution.id` == `authorships.institutions.id`; `cites` == `referenced_works`;
    `journal` == `primary_location.source.id`). #446 made the catalog identity-aware by
    storing each alias's canonical under `Property.alternate_of`; this helper reads that
    datum so every query-translation surface can collapse a spelling to the one identity
    at the boundary, leaving downstream consumers (validator, canonicalizer, render, ES
    translation) canonical-only.

    Aliases stay accepted on INPUT (demoted, not deprecated) — this only rewrites them
    to canonical, never rejects. Returns `column_id` unchanged when:
      * it is already canonical (no `alternate_of`), or
      * the entity/property is unknown (let the validator surface `invalid_column`).
    Pure (reads the already-built ENTITY_PROPERTIES); safe to call per-clause.
    """
    if not column_id:
        return column_id
    prop = ENTITY_PROPERTIES.get(resolve_entity_key(entity_type), {}).get(column_id)
    if prop is not None and prop.alternate_of:
        return prop.alternate_of
    return column_id


def stemless_search_columns():
    """The `.search.exact` columns whose field has no stemmed mode: the entity's `.search`
    spelling is only an alias of them (`alternate_of`). Raw affiliation is the one today
    (oxjob #400; its ES field was never stemmed).

    Query translation keeps a search on such a column as ONE value with the user's quotes,
    as its `.search` spelling always ran, never the per-word split the other exact columns
    get: the engine runs raw affiliation through query_string, where quotes on a one-word
    `Paris-Saclay` make a phrase (162,495 works live vs 184,312 bare, 2026-11-03).

    shortcut: entity-blind (a set of column ids); fine while each such column exists on
    one entity only."""
    return _STEMLESS_SEARCH_COLUMNS


_STEMLESS_SEARCH_COLUMNS = frozenset(
    prop.alternate_of
    for props in ENTITY_PROPERTIES.values()
    for param, prop in props.items()
    if param.endswith(".search") and prop.alternate_of == param + ".exact"
)


# The entities whose search text is indexed without stemming: the lowercase or accent-
# folding analyzers on every field their `.search` columns read (live mappings checked
# 2026-12-06, oxjob #2606: sources-v4, institutions-v9, funders-v3, publishers-v6,
# awards-v4, authors-v22 (authors-v23 the same, #3166), locations-v5). A wildcard there runs on the literal text, so it
# is honest with no `.search.exact` sibling: OQL takes it and the echo keeps it. Every
# other non-works entity indexes kstem text, where the stem can lose the typed prefix
# (`studies*` never meets the indexed `study`), so both doors refuse a wildcard there.
# A rebuild that adds stemming to one of these indexes must take it out of this set.
UNSTEMMED_SEARCH_ENTITIES = frozenset({
    "authors", "awards", "funders", "institutions", "locations", "publishers", "sources",
})


def search_is_unstemmed(entity_type, column_id) -> bool:
    """True for a `.search` column of an entity whose search text has no stemming
    (UNSTEMMED_SEARCH_ENTITIES), where a wildcard runs as typed."""
    if not isinstance(column_id, str) or not column_id.endswith(".search"):
        return False
    key = resolve_entity_key(entity_type)
    return key in UNSTEMMED_SEARCH_ENTITIES and column_id in ENTITY_PROPERTIES.get(key, {})


# The one index named apart from its entity (settings.WORK_RELATIONSHIPS_INDEX).
_INDEX_ENTITY_NAMES = {"work-relationships": "relationships"}


def stemmed_search_entity(entity_or_index):
    """The entity, given its name or its index's (`topics-v5`), when its search text is
    stemmed with no exact (no-stem) variant, so a wildcard can't run honestly on it
    (oxjob #2606); else None. Works has its own `.search.exact` routing (#364); a name
    that isn't a registry entity is left alone."""
    if not entity_or_index:
        return None
    name = re.sub(r"-v\d+$", "", entity_or_index.lower())
    entity = resolve_entity_key(_INDEX_ENTITY_NAMES.get(name, name))
    if entity == "works" or entity in UNSTEMMED_SEARCH_ENTITIES or entity not in ENTITY_PROPERTIES:
        return None
    return entity


# ---------------------------------------------------------------------------
# Unified per-property capabilities (#450)
#
# ONE catalog answering "which clauses may target property X on entity Y?" across
# all four affordances: filter / sort / group_by / column. Before #450 these were
# gated against THREE different sources — filter via ENTITY_PROPERTIES, sort and
# group_by as loose membership rules coded in the validator, and `column`/`select`
# against a SEPARATE namespace (the marshmallow MessageSchema result-schema,
# `get_selectable_fields`). Now `sort`/`group_by` are BAKED onto each Property at
# boot (`_derive_actions`, from the real engine rules) and `column` is unioned in
# from the result schema — the validator, OQL, and the public /properties contract
# all gate off the SAME per-property action set. API-actual parity is locked by
# tests/functional/test_capability_parity.py.
# Column-only result fields (open_access, authorships, id, …) are column-capable but
# carry NO filter/sort/group_by — they are not ENTITY_PROPERTIES columns. Conversely
# filter-only predicates (has_doi, *.search) can be sortable/groupable but not
# column-capable (not returnable result fields).
# ---------------------------------------------------------------------------


# Boot-static per-entity caches (ENTITY_PROPERTIES is immutable after boot):
# get_entity_capabilities runs on every OQO validation.
_CAPABILITIES_CACHE = {}


def get_entity_capabilities(entity_type):
    """{property_name: frozenset(capabilities)} for an entity, or None if the entity
    is unknown (no filter registry AND no result schema). The single source of truth
    the OQO validator gates filter/sort/group_by/column on (#450). Reads each
    Property's baked actions (`_derive_actions`) — including alias columns (#446),
    which keep the same capabilities as their canonical so a raw-URL-accepted alias
    sort/group key never rejects — and unions the `column` capability from the
    result schema."""
    entity_type = resolve_entity_key(entity_type)
    if _hidden_from_caller(entity_type):
        return None
    if entity_type in _CAPABILITIES_CACHE:
        return _CAPABILITIES_CACHE[entity_type]
    base = ENTITY_PROPERTIES.get(entity_type)
    selectable = get_selectable_fields(entity_type)
    if base is None and selectable is None:
        result = None
    else:
        caps = {name: set(prop.actions) for name, prop in (base or {}).items()}
        for name in (selectable or set()):
            caps.setdefault(name, set()).add(CAP_COLUMN)
        result = {name: frozenset(affordances) for name, affordances in caps.items()}
    _CAPABILITIES_CACHE[entity_type] = result
    return result


def get_entity_columns(entity_type):
    """The column-capable (returnable / `?select=`-able) property names for an entity
    — what an OQL `return` clause may name. `None` when the column set can't be
    determined (no result schema), so callers skip column validation rather than
    reject everything — preserving the pre-#450 `get_selectable_fields is None` skip."""
    selectable = get_selectable_fields(entity_type)
    return None if selectable is None else set(selectable)


def get_entity_column_catalog(entity_type):
    """{column_name: Property} for the entity's column-capable properties, with
    the display_name/aliases the public catalog carries — the friendly-name
    source the OQL `return` clause resolves and renders against (#450). Empty
    dict when the column set can't be determined."""
    columns = get_entity_columns(entity_type)
    if not columns:
        return {}
    merged = _merged_properties(entity_type)
    return {name: merged[name] for name in columns if name in merged}


# ---------------------------------------------------------------------------
# Canonical render + content fingerprint (#331 Phase 2)
#
# The catalog is the runtime source of truth; the rendered payload below is its
# deterministic, fingerprintable wire form. EVERYTHING is sorted — entities,
# property names, and (via `Property.serialize()`) each property's operators and
# actions — so `json.dumps(..., sort_keys=True)` over it is byte-identical across
# fresh boots. The fingerprint is a sha256 of those canonical bytes; it is stable
# by construction and never flaps on dict/set iteration order. The committed
# `docs/properties-snapshot.json` is the pretty-printed mirror of this output and
# the CI drift baseline.
# ---------------------------------------------------------------------------


def _merged_properties(entity_type):
    """One entity's PUBLIC property set: filter-columns ∪ selectable result-fields
    (#318, Decision D), keyed by name, `actions` unioned. Returns {name: Property}.

    Two source namespaces are reconciled here:
      * filter columns — keyed by `param` (e.g. `open_access.is_oa`,
        `publication_year`), each already a `Property` in `ENTITY_PROPERTIES`
        carrying its baked actions (filter/search + derived sort/group_by, #450);
      * selectable fields — keyed by result-schema field name (e.g.
        `open_access`, `publication_year`, `abstract_inverted_index`), the exact
        set `?select=` validates against (`get_selectable_fields`).
    A property exists if it is filterable OR selectable. When a name is BOTH
    (e.g. `publication_year`), `"column"` is unioned into the existing actions.
    A column-only field (e.g. `open_access`, `abstract_inverted_index`) becomes a
    new `Property` with `actions=["column"]` and no filter `type`/`operators` —
    it is returnable but not filterable, and the `actions` discriminator keeps the
    two never conflated. (The action was published as `"select"` until v3.0.0 —
    renamed to `column` to match the capability vocabulary; the WIRE param stays
    `?select=`.)

    The validator's capability catalog (`get_entity_capabilities`) performs this
    same union, so the public catalog and what the server accepts can't drift.
    """
    # Identity realignment (#446): drop alias columns (`alternate_of` set) from the
    # PUBLIC catalog — they survive only as `alternate_keys` on their canonical
    # property. They REMAIN in `ENTITY_PROPERTIES` (so filter/validator/OQL parse
    # keep resolving them); the demotion is render-surface only.
    # Also drop `unlisted` columns (#498): soft-deprecated fields that stay live
    # and resolvable in ENTITY_PROPERTIES (filter/validator/OQL parse keep working)
    # but are retired from the PUBLIC catalog because a different mechanism now
    # covers them (e.g. `is_xpac` → the `corpus` selector). See Property.unlisted.
    all_props = ENTITY_PROPERTIES.get(entity_type, {})
    merged = {
        name: prop
        for name, prop in all_props.items()
        if not prop.alternate_of and not prop.unlisted
    }
    # An `unlisted` column that is ALSO a selectable result field (e.g. `is_xpac`,
    # which is in WorksSchema) must not sneak back in via the column union below —
    # otherwise it'd reappear as a `column`-only property. Drop it there too so the
    # retirement is total in the public catalog. (It stays serialized in entity
    # output + `?select=is_xpac` still resolves — unlisted is a catalog hide, not a
    # functional removal.)
    _unlisted = {name for name, prop in all_props.items() if prop.unlisted}
    for name in get_selectable_fields(entity_type) or set():
        if name in _unlisted:
            continue
        existing = merged.get(name)
        if existing is None:
            display_name, aliases = resolve_display_name(entity_type, name)
            merged[name] = Property(
                name=name, type=None, operators=[], actions=[CAP_COLUMN],
                display_name=display_name, aliases=aliases,
                category=resolve_category(entity_type, name),
            )
        elif CAP_COLUMN not in existing.actions:
            merged[name] = replace(existing, actions=existing.actions + [CAP_COLUMN])
    # Boolean sentence phrasings (#428) were REMOVED in #363: booleans are now plain
    # `<name> is true|false` clauses, so there is no `bool_true`/`bool_false` sentence
    # to copy. The nullable Property fields remain (always None) to keep the
    # /properties schema stable — dropping them is a MAJOR change for a later pass.
    return merged


# Built once per process (the catalog is boot-static); /properties serves it on
# every request. Treat the cached object as immutable.
_CANONICAL_CATALOG_CACHE = None


def _canonical_catalog():
    """The full {entity: {property_name: serialized}} catalog, fully sorted.

    Each entity's properties are the filter-columns ∪ selectable result-fields
    union (`_merged_properties`). Entities and property names sorted here;
    operators/actions sorted inside `Property.serialize()`. This is the exact
    object the fingerprint hashes."""
    global _CANONICAL_CATALOG_CACHE
    if _CANONICAL_CATALOG_CACHE is None:
        _CANONICAL_CATALOG_CACHE = {
            entity: {
                name: merged[name].serialize() for name in sorted(merged)
            }
            for entity in sorted(ENTITY_PROPERTIES)
            for merged in (_merged_properties(entity),)
        }
    return _CANONICAL_CATALOG_CACHE


def canonical_bytes(catalog):
    """The canonical UTF-8 bytes the fingerprint is taken over. Compact +
    sort_keys so the encoding is total-order deterministic, independent of how
    the dict was built."""
    return json.dumps(catalog, sort_keys=True, separators=(",", ":")).encode("utf-8")


_FINGERPRINT_CACHE = None


def properties_fingerprint(catalog=None):
    """sha256 hex of the canonical catalog bytes. Hashes ONLY the properties
    (not `meta`) so the fingerprint moves iff the contract content moves —
    `PROPERTIES_VERSION` is independent (human-curated). The default (whole
    canonical catalog) is boot-static, so its hash is computed once."""
    global _FINGERPRINT_CACHE
    if catalog is None or catalog is _CANONICAL_CATALOG_CACHE:
        if _FINGERPRINT_CACHE is None:
            _FINGERPRINT_CACHE = hashlib.sha256(
                canonical_bytes(_canonical_catalog())).hexdigest()
        return _FINGERPRINT_CACHE
    return hashlib.sha256(canonical_bytes(catalog)).hexdigest()


def render_properties(entity=None):
    """Render the canonical `/properties` payload: `{meta, properties}`.

    `meta` carries the human `version`, the content `fingerprint`, and counts —
    all describing the FULL catalog (the contract identity), even when `entity`
    slices the `properties` block to a single entity type. Callers must validate
    `entity` (404 on unknown) before slicing; an unknown entity yields `{}` here.
    """
    catalog = _canonical_catalog()
    fingerprint = properties_fingerprint(catalog)
    properties = catalog if entity is None else {entity: catalog.get(entity, {})}
    meta = {
        "version": PROPERTIES_VERSION,
        "fingerprint": fingerprint,
        "entity_count": len(catalog),
        "property_count": sum(len(props) for props in catalog.values()),
    }
    if entity is not None:
        meta["entity"] = entity
    return {"meta": meta, "properties": properties}


# ---------------------------------------------------------------------------
# Selectable result-fields (#318) — the `select` projection source.
#
# `select` fields are the entity's *result-schema* fields (what each returned
# row serializes), a DIFFERENT set from the filter-column properties above:
# e.g. `abstract` is selectable but not filterable; the filter column
# `open_access.is_oa` corresponds to the selectable parent field `open_access`.
# So we source selectable fields from each entity's MessageSchema (its `results`
# nested schema's declared fields) — the exact same set
# `core.utils.process_only_fields` validates the URL `?select=` against, so OQO
# `select` and URL `select` accept identical field sets. Lazily built + cached:
# importing every MessageSchema at boot is unnecessary work for a rarely-used
# validation path.
# ---------------------------------------------------------------------------

_SELECTABLE_CACHE = {}


def get_selectable_fields(entity_type):
    """Return the set of selectable result-field names for an entity type, or
    None if the entity is unknown / has no resolvable MessageSchema.

    `entity_type` is an OQO `get_rows` property-catalog key (e.g. "works", "work-types").
    """
    entity_type = resolve_entity_key(entity_type)
    if _hidden_from_caller(entity_type):
        return None
    if entity_type in _SELECTABLE_CACHE:
        return _SELECTABLE_CACHE[entity_type]
    module_name = ENTITY_FIELDS_MODULES.get(entity_type)
    if module_name is None:
        return None
    # "works.fields" -> "works"; import its sibling "<pkg>.schemas.MessageSchema".
    pkg = module_name.rsplit(".", 1)[0]
    try:
        schemas_mod = importlib.import_module(f"{pkg}.schemas")
    except ImportError:
        return None
    message_schema = getattr(schemas_mod, "MessageSchema", None)
    if message_schema is None:
        return None
    results_field = message_schema._declared_fields.get("results")
    nested = getattr(results_field, "nested", None)  # the entity result Schema
    declared = getattr(nested, "_declared_fields", None)
    if declared is None:
        return None
    # select_names leave out result fields hidden until their launch (works' clinical trials, oxjob #3262)
    fields = set(getattr(nested, "select_names", declared))
    _SELECTABLE_CACHE[entity_type] = fields
    return fields
