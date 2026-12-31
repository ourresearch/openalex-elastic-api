"""Canonical human display names + input aliases for properties (#381).

Single source of truth for the *word* a property is shown/typed as. Today that
word is hand-maintained across ≥4 drifting surfaces (GUI `facetConfigs.js`
`displayName`, OQL parse `oql_lang._FIELDS`, OQL render `COLUMN_DISPLAY_NAMES`,
docs) and the registry carried no human label at all. #381 makes the registry
the source of truth and projects it everywhere.

Two pieces of metadata per property:

  * ``display_name`` — the short canonical label/word (the chip word: "year",
    "full text"). NOT a sentence — that's ``Field.docstring`` (a separate, longer
    description already on the field).
  * ``aliases`` — alternate *input spellings of the column name itself* that a
    parser (OQL) should accept for this property, e.g. ``default`` ⇄ "anywhere",
    "any field". This is the OQL-parse alias list.

NOT the same as ``core.alternate_names.ALTERNATE_NAMES``. That table is a bag of
fuzzy *search tokens* for the filter-discovery search box (e.g. ``is_global_south``
→ ["asia", "africa", "india", …], with "full"/"text" as separate tokens). Those
are not parseable column-name spellings, so #381 keeps them as a distinct concept
— ``aliases`` here is the canonical column-spelling list, ``alternate_names`` stays
the search-token bag. (Verified 2026-06-06; the EXPLORE assumption that they were
one list was wrong.)

Resolution order for a (entity_type, param) pair:
  1. an explicit entry in ``DISPLAY_NAME_OVERRIDES[entity_type][param]``
     (the curated, intentional labels — Phase 2 seeds these by reconciling the
     existing GUI + OQL words), else
  2. ``(humanize(param), [])`` — a mechanical default so every one of the ~824
     properties has a sane label day one and the long tail needs no hand work.

This module is pure data + pure functions: no Flask, no ES, no DB imports, so it
stays unit-testable in a minimal venv and importable from the boot-time
properties builder without side effects.
"""

from typing import Dict, List, Tuple

# Suffixes on a search field's `param` that are mechanical, not part of the human
# label: `title_and_abstract.search` → label derived from `title_and_abstract`,
# and the `.exact` variant shares the base field's label. Stripped before
# humanizing so the default for a search field reads naturally.
_SEARCH_SUFFIXES = (".search.exact", ".search.no_stem", ".search")


def humanize(param: str) -> str:
    """Mechanical fallback label for a property `param`.

    Strips search-field suffixes, then turns dotted/underscored segments into a
    plain spaced phrase: ``publication_year`` → "publication year",
    ``title_and_abstract.search`` → "title and abstract". Intentional labels are
    set in ``DISPLAY_NAME_OVERRIDES`` instead; this only needs to be non-empty and
    not embarrassing for the long tail.
    """
    base = param
    for suffix in _SEARCH_SUFFIXES:
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    return base.replace(".", " ").replace("_", " ").strip()


# Curated overrides — Phase 2 reconciles the existing 261 GUI `displayName`s and
# ~35 OQL words into ONE canonical label + alias list per property. Keyed by
# entity_type (the OQO get_rows / ENTITY_FIELDS_MODULES key) → param. The same
# `param` legitimately differs per entity (e.g. works `display_name` → "title" vs
# authors `display_name` → "name"), so this MUST be entity-aware.
#
# Shape: DISPLAY_NAME_OVERRIDES[entity_type][param] = {
#     "display_name": "<short canonical label>",
#     "aliases": ["<alt column spelling>", ...],   # optional; OQL-parse aliases
# }
# Seeded 2026-06-06 by work_381_gen_overrides.py from the live registry × GUI
# facetConfigs.js × OQL _FIELDS join (evidence/RECONCILIATION.md). Policy: GUI
# label wins (else OQL word), lowercased with GUI acronym casing preserved,
# trailing parentheticals stripped. Hand-editable going forward — this is now
# the curated source of truth, not regenerated automatically. The works
# free-text trio (default/fulltext/title_and_abstract .search) is intentionally
# absent — owned by #374.
DISPLAY_NAME_OVERRIDES: Dict[str, Dict[str, dict]] = {
    'authors': {
        'affiliations.institution.id': {"display_name": 'past institutions'},
        'affiliations.institution.type': {"display_name": 'past institutions type'},
        'default.search': {"display_name": 'name'},
        'display_name': {"display_name": 'name'},
        'display_name_alternatives': {"display_name": 'observed names'},
        'has_orcid': {"display_name": 'has ORCID'},
        'ids.openalex': {"display_name": 'OpenAlex ID', "aliases": ['id']},
        # oxjob #2726 (Jason and Kyle, 27 Dec 2026): what we read off an author's papers is always called the "last known
        # institution", never plain "institution", which reads as where they work now. The old words stay aliases.
        'last_known_institutions.country_code': {"display_name": 'last known institution country',
                                                 "aliases": ['last known institution country', 'institution country']},
        # oxjob #594: "last known institution" is the lineage filter (the institution and its child
        # organizations), as works' "institution" is; the id alone is "exact last known institution".
        'last_known_institutions.id': {"display_name": 'exact last known institution', "aliases": ['exact institution']},
        # oxjob #4071: set by the author or a curator. lineage and id as last_known_institutions' above
        'current_institutions.lineage': {"display_name": 'current institution'},
        'current_institutions.id': {"display_name": 'exact current institution'},
        'current_institutions.ror': {"display_name": 'current institution ROR'},
        'last_known_institutions.type': {"display_name": 'last known institution type',
                                         "aliases": ['institution type']},
        'observed_orcids': {"display_name": 'Observed ORCIDs'},
        'is_claimed': {"display_name": 'claimed'},  # oxjob #2680: the profile has an approved claim
        'type': {"display_name": 'author type'},  # oxjob #2437, as institutions' `type` is 'institution type'  # column-only since #1340; the ORCID filter covers the list
        'orcid': {"display_name": 'ORCID'},
        'summary_stats.2yr_mean_citedness': {"display_name": '2-year mean citedness'},
        'summary_stats.h_index': {"display_name": 'h-index'},
        'summary_stats.i10_index': {"display_name": 'i10-index'},
    },
    'awards': {
        'amount': {"display_name": 'amount'},
        'currency': {"display_name": 'currency'},
        'description': {"display_name": 'description'},
        'display_name': {"display_name": 'title'},
        'doi': {"display_name": 'DOI'},
        'end_date': {"display_name": 'end date'},
        'end_year': {"display_name": 'end year'},
        'funded_outputs_count': {"display_name": 'funded outputs count'},
        'funder.doi': {"display_name": 'funder DOI'},
        'funder.id': {"display_name": 'funder'},
        'funder.ror': {"display_name": 'funder ROR'},
        'funder_award_id': {"display_name": 'funder award ID'},
        'funder_scheme': {"display_name": 'funder scheme'},
        'funding_type': {"display_name": 'funding type'},
        'id': {"display_name": 'OpenAlex ID'},
        'institution_awarded.country_code': {"display_name": 'awarded country'},
        'institution_awarded.lineage': {"display_name": 'awarded institution'},
        'investigators': {"display_name": 'investigator'},
        'investigators.affiliation': {"display_name": 'institution'},
        # Author-profile filters (oxjob #1847); 'investigator' is the name column above.
        'investigators.author.id': {"display_name": 'investigator profile'},
        'lead_investigator.author.id': {"display_name": 'lead investigator profile'},
        'keywords.id': {"display_name": 'keyword'},
        'landing_page_url': {"display_name": 'landing page'},
        'lead_investigator.affiliation.country': {"display_name": 'investigator country'},
        'lead_investigator.affiliation.name': {"display_name": 'investigator affiliation'},
        'primary_topic.domain.id': {"display_name": 'domain'},
        'primary_topic.field.id': {"display_name": 'field'},
        'primary_topic.id': {"display_name": 'topic'},
        'primary_topic.subfield.id': {"display_name": 'subfield'},
        'provenance': {"display_name": 'provenance'},
        'start_date': {"display_name": 'start date'},
        'start_year': {"display_name": 'start year'},
        'sustainable_development_goals.id': {"display_name": 'SDG', "aliases": ['sustainable development goal', 'sustainable development goals']},
        # matches the GUI facet label + sibling entities (label-consistency gate;
        # surfaced by the #455 client_registry refresh)
        'topics.id': {"display_name": 'topic'},
    },
    'concepts': {
        'description': {"display_name": 'description'},
        'display_name': {"display_name": 'name'},
        'display_name.search': {"display_name": 'name search', "aliases": ['name']},
        'ids.openalex': {"display_name": 'OpenAlex ID', "aliases": ['id']},
        'level': {"display_name": 'level'},
    },
    'continents': {
        'countries': {"display_name": 'countries'},
        'display_name': {"display_name": 'name'},
    },
    'countries': {
        'continent': {"display_name": 'continent'},
        'description': {"display_name": 'description'},
        'display_name': {"display_name": 'name'},
        'display_name_alternatives': {"display_name": 'alternate names'},
        'is_global_south': {"display_name": 'global south'},
    },
    'domains': {
        'description': {"display_name": 'description'},
        'display_name': {"display_name": 'name'},
        'display_name_alternatives': {"display_name": 'alternate names'},
        'fields': {"display_name": 'child fields'},
        'siblings': {"display_name": 'sibling domains'},
    },
    'fields': {
        'description': {"display_name": 'description'},
        'display_name': {"display_name": 'name'},
        'display_name_alternatives': {"display_name": 'alternate names'},
        'domain.id': {"display_name": 'parent domain'},
        'siblings': {"display_name": 'sibling fields'},
        'subfields': {"display_name": 'child subfields'},
    },
    'funders': {
        'alternate_titles': {"display_name": 'alternate names'},
        'awards_count': {"display_name": 'awards count'},
        'country_code': {"display_name": 'country'},
        'default.search': {"display_name": 'name'},
        'description': {"display_name": 'description'},
        'display_name': {"display_name": 'name'},
        'display_name.search': {"display_name": 'name search', "aliases": ['name']},
        'homepage_url': {"display_name": 'homepage URL'},
        'ids.crossref': {"display_name": 'CrossRef ID'},
        'ids.doi': {"display_name": 'DOI'},
        'ids.openalex': {"display_name": 'OpenAlex ID', "aliases": ['id']},
        'ids.ror': {"display_name": 'ROR'},
        'ids.wikidata': {"display_name": 'wikidata ID'},
        'is_global_south': {"display_name": 'global south'},
        'summary_stats.2yr_mean_citedness': {"display_name": '2-year mean citedness'},
        'summary_stats.h_index': {"display_name": 'h-index'},
        'summary_stats.i10_index': {"display_name": 'i10-index'},
        'works_count': {"display_name": 'works count'},
    },
    'institution-types': {
        'description': {"display_name": 'description'},
        'display_name': {"display_name": 'name'},
    },
    'institutions': {
        'child_institutions': {"display_name": 'child institutions'},
        'country_code': {"display_name": 'country'},
        'default.search': {"display_name": 'name'},
        'display_name': {"display_name": 'name'},
        'display_name.search': {"display_name": 'name search', "aliases": ['name']},
        'display_name_acronyms': {"display_name": 'acronyms'},
        'display_name_alternatives': {"display_name": 'alternate names'},
        'geo.city': {"display_name": 'city'},
        'geo.region': {"display_name": 'region'},
        'homepage_url': {"display_name": 'homepage'},
        'ids.openalex': {"display_name": 'OpenAlex ID', "aliases": ['id']},
        'lineage': {"display_name": 'lineage'},
        'parent_institutions': {"display_name": 'parent institutions'},
        'related_institutions': {"display_name": 'related institutions'},
        'ror': {"display_name": 'ROR'},
        'summary_stats.2yr_mean_citedness': {"display_name": '2-year mean citedness'},
        'summary_stats.h_index': {"display_name": 'h-index'},
        'summary_stats.i10_index': {"display_name": 'i10-index'},
        'type': {"display_name": 'institution type'},
        'works_count_with_children': {"display_name": 'works count with child institutions'},
        'works_count_with_children_and_predecessors': {"display_name": 'works count with child and predecessor institutions'},
        'x_concepts.id': {"display_name": 'concepts'},
    },
    'keywords': {
        'display_name': {"display_name": 'name'},
        'display_name_alternatives': {"display_name": 'alternate names'},
        # oxjob #1307 (Jason 2026-10-05): keywords sit beside the topic hierarchy, weighted and many-to-many, so
        # "related topics" (each with the share of the keyword's works) and "primary topic", never "parent"
        'primary_topic.id': {"display_name": 'primary topic', "aliases": ['topic']},
        'topics.id': {"display_name": 'related topics', "aliases": ['topics']},
        'topics': {"display_name": 'related topics'},
    },
    'languages': {
        'display_name': {"display_name": 'name'},
    },
    'licenses': {
        'description': {"display_name": 'description'},
        'display_name': {"display_name": 'name'},
    },
    'locations': {
        'doi': {"display_name": 'DOI'},
        'id': {"display_name": 'location ID'},
        'is_oa': {"display_name": 'is open access'},
        'landing_page_url': {"display_name": 'landing page URL'},
        'language': {"display_name": 'language'},
        'license': {"display_name": 'license'},
        'native_id': {"display_name": 'native ID'},
        'native_id_namespace': {"display_name": 'native ID namespace'},
        'pdf_url': {"display_name": 'PDF URL'},
        'provenance': {"display_name": 'provenance'},
        'publisher': {"display_name": 'publisher'},
        'source_id': {"display_name": 'source'},
        'source_name': {"display_name": 'source name'},
        'title': {"display_name": 'title'},
        'type': {"display_name": 'type'},
        'version': {"display_name": 'version'},
        'work_id': {"display_name": 'work'},
    },
    'indexes': {
        'display_name': {"display_name": 'name'},
    },
    # oa-statuses was the ONE entity without the sibling-standard 'name' label on
    # its display_name (it fell to humanize → "display name") — added with the
    # #611 `name` alias work (2026-07-17) so the canonical OQL word is uniform.
    'oa-statuses': {
        'display_name': {"display_name": 'name'},
    },
    'publishers': {
        'alternate_titles': {"display_name": 'alternate names'},
        'country_codes': {"display_name": 'countries'},
        'display_name': {"display_name": 'name'},
        'display_name.search': {"display_name": 'name search', "aliases": ['name']},
        'hierarchy_level': {"display_name": 'hierarchy level'},
        'homepage_url': {"display_name": 'homepage'},
        'ids.openalex': {"display_name": 'OpenAlex ID', "aliases": ['id']},
        'ids.ror': {"display_name": 'ROR'},
        'ids.wikidata': {"display_name": 'wikidata ID'},
        'parent_publisher': {"display_name": 'parent publisher'},
        'summary_stats.2yr_mean_citedness': {"display_name": '2-year mean citedness'},
        'summary_stats.h_index': {"display_name": 'h-index'},
        'summary_stats.i10_index': {"display_name": 'i10-index'},
    },
    'sdgs': {
        'description': {"display_name": 'description'},
        'display_name': {"display_name": 'name'},
    },
    'study-designs': {
        'description': {"display_name": 'description'},
        'display_name': {"display_name": 'name'},
    },
    'contributor-roles': {  # oxjob #2075
        'description': {"display_name": 'description'},
        'display_name': {"display_name": 'name'},
    },
    'link-types': {  # oxjob #2481: the new name of relationships
        'description': {"display_name": 'description'},
        'display_name': {"display_name": 'name'},
    },
    'author-types': {  # oxjob #2437
        'description': {"display_name": 'description'},
        'display_name': {"display_name": 'name'},
    },
    'relationships': {  # oxjob #2065
        'description': {"display_name": 'description'},
        'display_name': {"display_name": 'name'},
    },
    'source-lists': {
        'display_name': {"display_name": 'name'},
        'sources_count': {"display_name": 'sources'},
        'list_version': {"display_name": 'edition'},
    },
    'source-types': {
        'description': {"display_name": 'description'},
        'display_name': {"display_name": 'name'},
    },
    'sources': {
        'alternate_titles': {"display_name": 'alternate names'},
        'apc_usd': {"display_name": 'article processing charge'},
        'country_code': {"display_name": 'country'},
        'default.search': {"display_name": 'name'},
        'display_name': {"display_name": 'name'},
        'display_name.search': {"display_name": 'title search', "aliases": ['name']},
        'first_publication_year': {"display_name": 'first publication year'},
        'homepage_url': {"display_name": 'homepage'},
        'host_organization': {"display_name": 'publisher'},
        'ids.openalex': {"display_name": 'OpenAlex ID', "aliases": ['id']},
        'is_core': {"display_name": 'CWTS core'},
        'is_suspected_hijacked': {"display_name": 'suspected hijacked'},  # oxjob #2600
        'listed_in': {"display_name": 'listed in'},
        'is_in_doaj': {"display_name": 'DOAJ'},
        'is_oa': {"display_name": 'fully OA'},
        'issn': {"display_name": 'ISSN'},
        'issn_l': {"display_name": 'ISSN-L'},
        'ids.nlm': {"display_name": 'NLM ID'},  # oxjob #2853
        'summary_stats.2yr_mean_citedness': {"display_name": '2yr mean citedness'},
        'summary_stats.h_index': {"display_name": 'h-index'},
        'summary_stats.i10_index': {"display_name": 'i10-index'},
        'topics.id': {"display_name": 'topic'},
        'topics.domain.id': {"display_name": 'domain'},
        'topics.field.id': {"display_name": 'field'},
        'topics.subfield.id': {"display_name": 'subfield'},  # oxjob #1526
        'type': {"display_name": 'source type'},
    },
    'subfields': {
        'description': {"display_name": 'description'},
        'display_name': {"display_name": 'name'},
        'display_name_alternatives': {"display_name": 'alternate names'},
        'domain.id': {"display_name": 'domain'},
        'field.id': {"display_name": 'parent field'},
        'siblings': {"display_name": 'sibling subfields'},
        'topics': {"display_name": 'child topics'},
    },
    'topics': {
        'description': {"display_name": 'description'},
        'display_name': {"display_name": 'name'},
        'domain.id': {"display_name": 'domain'},
        'field.id': {"display_name": 'field'},
        'ids.openalex': {"display_name": 'OpenAlex ID', "aliases": ['id']},
        # oxjob #1307: the topic's characteristic keywords (>= 20% of each keyword's works in this topic)
        'keywords': {"display_name": 'characteristic keywords', "aliases": ['keywords']},
        'siblings': {"display_name": 'sibling topics'},
        'subfield.id': {"display_name": 'parent subfield', "aliases": ['subfield']},
    },
    'work-types': {
        'crossref_types': {"display_name": 'CrossRef types'},
        'description': {"display_name": 'description'},
        'display_name': {"display_name": 'name'},
        'is_traditional': {"display_name": 'traditional scholarly work'},  # oxjob #2064
    },
    'works': {
        'abstract': {"display_name": 'abstract'},
        'abstract.search': {"display_name": 'abstract'},
        'apc_paid.value_usd': {"display_name": 'estimated APC paid'},
        'apc_sum': {"display_name": 'APC sum'},
        'authors_count': {"display_name": 'authors count'},
        'authorships.author.id': {"display_name": 'author'},
        # oxjob #2437: human, organization or software-agent (an AI agent or other bot). GUI facet displayName matches.
        'authorships.author.type': {"display_name": 'author type', "aliases": ['author types', 'kind of author']},
        'authorships.author.orcid': {"display_name": 'ORCID', "aliases": ['author orcid']},
        'authorships.countries': {"display_name": 'country'},
        'authorships.institutions.continent': {"display_name": 'continent', "aliases": ['institution continent']},
        'authorships.institutions.lineage': {"display_name": 'institution'},
        'authorships.institutions.ror': {"display_name": 'ROR ID'},
        'authorships.institutions.type': {"display_name": 'institution type'},
        'awards.id': {"display_name": 'awards'},
        'best_oa_location.is_accepted': {"display_name": 'OA accepted'},
        'best_oa_location.is_published': {"display_name": 'OA published'},
        'best_oa_location.license': {"display_name": 'best OA license'},
        'best_oa_location.source.id': {"display_name": 'best OA source'},
        'best_oa_location.source.issn': {"display_name": 'best OA source ISSN'},
        'best_oa_location.source.type': {"display_name": 'best OA source type'},
        'biblio.first_page': {"display_name": 'first page'},
        'biblio.issue': {"display_name": 'issue'},
        'biblio.last_page': {"display_name": 'last page'},
        'citation_normalized_percentile.value': {"display_name": 'citation percentile by subfield'},
        'cited_by': {"display_name": 'cited by'},
        'cited_by_count_sum': {"display_name": 'citations sum'},
        'cited_by_percentile_year.min': {"display_name": 'citation percentile by year'},
        'cites': {"display_name": 'cites'},
        'concepts.id': {"display_name": 'concept'},
        'corresponding_author_ids': {"display_name": 'corresponding author'},
        'corresponding_institution_ids': {"display_name": 'corresponding institution'},
        'countries_distinct_count': {"display_name": 'countries count'},
        'country_code': {"display_name": 'country code'},
        'display_name': {"display_name": 'title'},
        'display_name.search': {"display_name": 'title', "aliases": ['display_name']},
        'doi': {"display_name": 'DOI'},
        'doi_starts_with': {"display_name": 'DOI prefix'},
        'domain.id': {"display_name": 'domain'},
        'from_created_date': {"display_name": 'created since date'},
        'from_updated_date': {"display_name": 'updated since date'},
        'fulltext.search': {"display_name": 'full text', "aliases": ['any field', 'anywhere', 'default', 'default.search', 'full text', 'fulltext']},
        'funders.id': {"display_name": 'funder', "aliases": ['grants.funder']},
        'fwci': {"display_name": 'FWCI'},
        'has_abstract': {"display_name": 'has abstract'},
        'has_content.pdf': {"display_name": 'PDF-linked'},
        'has_doi': {"display_name": 'has DOI'},
        'has_orcid': {"display_name": 'has ORCID'},
        'has_pmid': {"display_name": 'PubMed'},
        'ids.mag': {"display_name": 'MAG ID'},
        'ids.openalex': {"display_name": 'OpenAlex ID', "aliases": ['id']},
        'ids.pmcid': {"display_name": 'PMCID'},
        'ids.isbn': {"display_name": 'ISBN'},  # oxjob #3090
        'ids.arxiv': {"display_name": 'arXiv ID'},
        'ids.pmid': {"display_name": 'PMID'},
        'indexed_in': {"display_name": 'indexed in'},
        'institutions.display_name.search': {"display_name": 'institution name'},
        'institutions.is_global_south': {"display_name": 'global south'},
        'institutions_distinct_count': {"display_name": 'institutions count'},
        'is_retracted': {"display_name": 'retracted'},
        'is_pulled': {"display_name": 'pulled'},  # oxjob #2264: retracted, withdrawn or removed
        'has_ai_disclosure': {"display_name": 'has AI disclosure'},  # oxjob #2788
        'ai_disclosure': {"display_name": 'AI disclosure'},
        # oxjob #2064: the GUI facet's displayName must match (label-consistency gate)
        'is_traditional': {"display_name": 'traditional scholarly work', "aliases": ['traditional']},
        # DEPRECATED filter (#498): `is_xpac` is `unlisted` (dropped from public
        # /properties) — use the `corpus` selector instead (#481). This label is
        # kept only so the still-live column stays consistent with the GUI's
        # surviving facet (keeps the label-consistency gate green). Don't advertise
        # is_xpac as a filter. See works/fields.py for the full deprecation banner.
        'is_xpac': {"display_name": 'extended index'},
        'keywords.id': {"display_name": 'keyword'},
        'language': {"display_name": 'language'},
        'last_known_institutions.country_code': {"display_name": 'author country'},
        'last_known_institutions.id': {"display_name": 'last known institution'},
        'locations.license': {"display_name": 'any location license'},
        'locations.source.id': {"display_name": 'any location source'},
        'locations.source.issn': {"display_name": 'any location source ISSN'},
        'locations.source.type': {"display_name": 'any location source type'},
        'locations.version': {"display_name": 'any location version'},
        'mag_only': {"display_name": 'MAG-only'},
        'open_access.any_repository_has_fulltext': {"display_name": 'has repository fulltext'},
        'open_access.is_oa': {"display_name": 'open access'},
        'open_access.oa_status': {"display_name": 'open access status', "aliases": ['OA status']},
        'primary_location.license': {"display_name": 'license'},
        'primary_location.version': {"display_name": 'primary version'},
        'primary_location.source.id': {"display_name": 'source'},
        'primary_location.source.is_core': {"display_name": 'CWTS core'},
        'primary_location.source.is_suspected_hijacked': {"display_name": 'suspected hijacked'},  # oxjob #2600
        'primary_location.source.listed_in': {"display_name": 'source listed in'},
        'primary_location.source.is_in_doaj': {"display_name": 'DOAJ'},
        'primary_location.source.is_oa': {"display_name": 'OA source'},
        'primary_location.source.issn': {"display_name": 'ISSN'},
        'primary_location.source.publisher_lineage': {"display_name": 'publisher'},
        'primary_location.source.type': {"display_name": 'source type'},
        'primary_topic.domain.id': {"display_name": 'domain'},
        'primary_topic.field.id': {"display_name": 'field'},
        'primary_topic.id': {"display_name": 'topic'},
        'primary_topic.subfield.id': {"display_name": 'subfield'},
        'publication_date': {"display_name": 'date'},
        # oxjob #1709 (ruling D19): day, month or year; the GUI facet's displayName must match
        'publication_date_precision': {"display_name": 'publication date precision'},
        'publication_year': {"display_name": 'year'},
        'raw_affiliation_strings': {"display_name": 'exact raw affiliation'},
        # .search is the old name of .search.exact (oxjob #400): the field was never
        # stemmed. The public catalog lists the exact name, so it carries the aliases.
        'raw_affiliation_strings.search': {"display_name": 'raw affiliation'},
        'raw_affiliation_strings.search.exact': {"display_name": 'raw affiliation', "aliases": ['affiliation', 'raw affiliation string']},
        'raw_author_name.search': {"display_name": 'byline', "aliases": ['raw author name']},
        'related_to': {"display_name": 'related to'},
        'sustainable_development_goals.id': {"display_name": 'SDG', "aliases": ['sustainable development goal', 'sustainable development goals']},
        # oxjob #1312: how the research was done (RCT, systematic review, ...); `type` says
        # what kind of document it is.
        'study_designs.id': {"display_name": 'study design', "aliases": ['study designs', 'study_designs', 'study_designs.id']},
        'title.search': {"display_name": 'title'},
        # oxjob #2065: parent and child works (`volume.id`, oxjob #1554, is retired into
        # parent_works.id). The GUI facets' displayNames must match (label-consistency gate).
        # "work lineage", not "lineage": the institution and publisher lineage columns keep theirs.
        'parent_works.id': {"display_name": 'parent work', "aliases": ['parent works', 'parent_works', 'part of']},
        'parent_works.relationship': {"display_name": 'relationship to parent work', "aliases": ['parent work relationship', 'relationship']},
        # oxjob #2481: the new name of parent_works.relationship (the old name reads the same until 1 March 2027)
        'parent_works.link_type': {"display_name": 'link type to parent work', "aliases": ['parent work link type', 'link type']},
        'has_parent_work': {"display_name": 'has parent work'},
        'lineage': {"display_name": 'work lineage'},
        'child_works_count': {"display_name": 'child works count', "aliases": ['child works', 'parts count']},
        # oxjob #2481: the works that review this one (parallel to cited_by_count)
        'reviewed_by_count': {"display_name": 'reviewed by count', "aliases": ['reviews count', 'review count', 'number of reviews']},
        # oxjob #2264: the notices that retracted, withdrew or removed the work, and their kind
        'pull_notice_works.id': {"display_name": 'pull notice', "aliases": ['pull notices', 'pull_notice_works']},
        'pull_notice_works.link_type': {"display_name": 'pull notice link type', "aliases": ['pull notice type', 'link type of pull notice']},
        # oxjob #3262: the clinical trials a work cites, one entry per trial (served from Launch B). The GUI facets'
        # displayNames must match (label-consistency gate).
        'clinical_trials.id': {"display_name": 'clinical trial', "aliases": ['clinical_trials']},
        'clinical_trials.reports_results': {"display_name": "reports a trial's results", "aliases": ['reports trial results', 'reports clinical trial results']},
        'clinical_trials.registration_numbers': {"display_name": 'clinical trial registration number', "aliases": ['trial registration number']},
        'cited_by_clinical_trial_count': {"display_name": 'cited by clinical trials count'},
        'title_and_abstract.search': {"display_name": 'title-abstract', "aliases": ['title/abstract', 'title/abs', 'title & abstract', 'title and abstract', 'title&abstract', 'title_and_abstract']},
        # oxjob #1521: title + abstract text OR the keywords a query phrase names.
        # Hyphenated labels since 2026-10-03 (#1512): slashes belong to ids; the slash forms stay aliases.
        'title_abstract_keywords.search': {"display_name": 'title-abstract-keywords', "aliases": ['title/abstract/keywords', 'title abstract keywords', 'title_abstract_keywords', 'title/abs/keywords']},
        'topics.id': {"display_name": 'topics'},
        'type': {"display_name": 'type'},
    },
}


# Thread B (#446, 2026-06-12): full friendly-name audit — curate the remaining
# `humanize()` path-dump fallbacks on filter/search props (ACC #5). Kept as a
# separate block (merged below) so the audit is reviewable in one place. Only
# genuinely-ugly labels are curated; clear auto-names (counts, dates, plain
# has_<word>/is_<word>, gui-facet labels) are intentionally left to humanize().
# Conventions: location matrix-scope (primary unmarked / "(any location)" /
# "best OA …", per #1.10); acronyms upper-cased; awards.* → "award …" (Jason
# 2026-06-12). A few entries (e.g. authorships.institutions.lineage) intentionally
# REPLACE a prior label (the bare "institution" mis-sat on .lineage; it now names
# the .id, the institution-filter survivor of the #446 dedup).
_THREAD_B_OVERRIDES: Dict[str, Dict[str, dict]] = {
    'works': {
        # APC
        'apc_list.value': {"display_name": 'APC list price'},
        # paren-free (#455 Phase C/D): these labels double as OQL parse words now.
        'apc_list.value_usd': {"display_name": 'APC list price USD'},
        'apc_list.currency': {"display_name": 'APC list currency'},
        'apc_list.provenance': {"display_name": 'APC list provenance'},
        'apc_paid.value': {"display_name": 'APC paid'},
        'apc_paid.currency': {"display_name": 'APC paid currency'},
        'apc_paid.provenance': {"display_name": 'APC paid provenance'},
        # authorships / institution (incl. #446 merge-survivors)
        # The gui's "institution" facet is the lineage filter (institution + parents);
        # keep it. The #446 dedup survivor `.id` is the exact-match filter — label it
        # distinctly instead of leaving the "authorships institutions id" path-dump.
        'authorships.institutions.id': {"display_name": 'exact institution'},
        'authorships.institutions.country_code': {"display_name": 'institution country'},
        # "global south" promoted from the alias `institutions.is_global_south` to this, its
        # canonical key (oxjob #455 Phase B) — matches the OQL word + the GUI facet label.
        'authorships.institutions.is_global_south': {"display_name": 'global south'},
        'authorships.affiliations.institution_ids': {"display_name": 'affiliation institution'},
        'authorships.is_corresponding': {"display_name": 'is corresponding author'},
        'authorships.raw_orcid': {"display_name": 'raw ORCID'},
        # asserted institutions
        'institution_assertions.id': {"display_name": 'asserted institution'},
        'institution_assertions.country_code': {"display_name": 'asserted institution country'},
        'institution_assertions.lineage': {"display_name": 'asserted institution lineage'},
        'institution_assertions.ror': {"display_name": 'asserted institution ROR'},
        'institution_assertions.type': {"display_name": 'asserted institution type'},
        # awards (grants)
        'awards.funder_id': {"display_name": 'award funder'},
        'awards.funder_display_name': {"display_name": 'award funder name'},
        'awards.funder_award_id': {"display_name": 'award ID'},
        'awards.doi': {"display_name": 'award DOI'},
        # location matrix-scope (primary unmarked / "(any location)" / "best OA …")
        'primary_location.is_oa': {"display_name": 'primary OA'},
        'locations.is_oa': {"display_name": 'any location OA'},
        'best_oa_location.is_oa': {"display_name": 'best OA location is open access'},
        'primary_location.is_accepted': {"display_name": 'primary accepted'},
        'locations.is_accepted': {"display_name": 'any location accepted'},
        'primary_location.is_published': {"display_name": 'primary published'},
        'locations.is_published': {"display_name": 'any location published'},
        'primary_location.landing_page_url': {"display_name": 'landing page URL'},
        'locations.landing_page_url': {"display_name": 'landing page URL (any location)'},
        'best_oa_location.landing_page_url': {"display_name": 'best OA landing page URL'},
        'primary_location.raw_type': {"display_name": 'location type (raw)'},
        'locations.raw_type': {"display_name": 'location type, raw (any location)'},
        'best_oa_location.raw_type': {"display_name": 'best OA location type (raw)'},
        'primary_location.source.has_issn': {"display_name": 'has ISSN'},
        'locations.source.has_issn': {"display_name": 'source has ISSN (any location)'},
        'primary_location.source.host_organization': {"display_name": 'host organization'},
        'locations.source.host_organization': {"display_name": 'any location host organization'},
        'best_oa_location.source.host_organization': {"display_name": 'best OA host organization'},
        # "publisher" promoted from the alias `primary_location.source.publisher_lineage` to this,
        # its canonical key (oxjob #455 Phase B; the alias keeps the same dn for the GUI facet).
        'primary_location.source.host_organization_lineage': {"display_name": 'publisher'},
        # lineage = "publisher" family-wide (matches the promoted primary_location label)
        'locations.source.host_organization_lineage': {"display_name": 'any location publisher'},
        'best_oa_location.source.host_organization_lineage': {"display_name": 'best OA publisher'},
        'locations.source.is_in_doaj': {"display_name": 'any location DOAJ'},
        'best_oa_location.source.is_in_doaj': {"display_name": 'best OA source DOAJ'},
        'locations.source.is_oa': {"display_name": 'source is OA (any location)'},
        'best_oa_location.source.is_oa': {"display_name": 'best OA source is OA'},
        'locations.source.is_core': {"display_name": 'any location CWTS core'},
        'locations.source.is_suspected_hijacked': {"display_name": 'any location suspected hijacked'},  # oxjob #2600
        'locations.source.listed_in': {"display_name": 'any location source listed in'},
        'best_oa_location.source.listed_in': {"display_name": 'best OA source listed in'},
        'best_oa_location.version': {"display_name": 'best OA version'},
        # citation / SDG / misc
        'citation_normalized_percentile.is_in_top_1_percent': {"display_name": 'top 1% cited'},
        'citation_normalized_percentile.is_in_top_10_percent': {"display_name": 'top 10% cited'},
        'cited_by_percentile_year.max': {"display_name": 'citation percentile (max)'},
        'sustainable_development_goals.score': {"display_name": 'SDG score'},
        'concepts.wikidata': {"display_name": 'concept Wikidata ID'},
        'topics.domain.id': {"display_name": 'domain'},
        'topics.field.id': {"display_name": 'field'},
        'topics.subfield.id': {"display_name": 'subfield'},
        'type_crossref': {"display_name": 'Crossref type'},
        'has_pmcid': {"display_name": 'has PMCID'},
        'has_arxiv': {"display_name": 'has arXiv ID'},
    },
    'authors': {
        'affiliations.institution.country_code': {"display_name": 'affiliation institution country'},
        'affiliations.institution.lineage': {"display_name": 'affiliation institution lineage'},
        'affiliations.institution.ror': {"display_name": 'affiliation institution ROR'},
        # one word everywhere, "last known institution"; the old names stay aliases (oxjob #2726)
        'last_known_institutions.continent': {"display_name": 'last known institution continent',
                                              "aliases": ['last institution continent']},
        'last_known_institutions.is_global_south': {"display_name": 'last known institution is in Global South',
                                                    "aliases": ['last institution is in Global South']},
        'last_known_institutions.lineage': {"display_name": 'last known institution',
                                            "aliases": ['institution']},  # oxjob #594
        'last_known_institutions.ror': {"display_name": 'last known institution ROR',
                                        "aliases": ['last institution ROR']},
        'parsed_longest_name.first': {"display_name": 'first name'},
        'parsed_longest_name.middle': {"display_name": 'middle name'},
        'parsed_longest_name.last': {"display_name": 'last name'},
        'parsed_longest_name.suffix': {"display_name": 'name suffix'},
        'topic_share.id': {"display_name": 'topic share'},
        'topics.id': {"display_name": 'topic'},
        'topics.subfield.id': {"display_name": 'subfield'},  # oxjob #1526
        'topics.field.id': {"display_name": 'field'},
        'topics.domain.id': {"display_name": 'domain'},
        'x_concepts.id': {"display_name": 'concept (legacy)'},
    },
    'institutions': {
        'repositories.host_organization': {"display_name": 'repository host organization'},
        'repositories.host_organization_lineage': {"display_name": 'repository host organization lineage'},
        'repositories.id': {"display_name": 'repository'},
        'roles.id': {"display_name": 'role'},
        'topic_share.id': {"display_name": 'topic share'},
        'topics.id': {"display_name": 'topic'},
        'topics.subfield.id': {"display_name": 'subfield'},  # oxjob #1526
        'topics.field.id': {"display_name": 'field'},
        'topics.domain.id': {"display_name": 'domain'},
    },
    'sources': {
        'apc_prices.price': {"display_name": 'APC price'},
        'apc_prices.currency': {"display_name": 'APC currency'},
        'host_organization.id': {"display_name": 'host organization'},
        'host_organization_lineage': {"display_name": 'host organization lineage'},
        'ids.mag': {"display_name": 'MAG ID'},
        'topic_share.id': {"display_name": 'topic share'},
        'x_concepts.id': {"display_name": 'concept (legacy)'},
    },
    'concepts': {
        'ancestors.id': {"display_name": 'ancestor concept'},
        'summary_stats.2yr_mean_citedness': {"display_name": '2-year mean citedness'},
        'summary_stats.h_index': {"display_name": 'h-index'},
        'summary_stats.i10_index': {"display_name": 'i10 index'},
        'wikidata_id': {"display_name": 'Wikidata ID'},
    },
    'publishers': {
        'roles.id': {"display_name": 'role'},
    },
    'funders': {
        'roles.id': {"display_name": 'role'},
    },
    'domains': {
        'fields.id': {"display_name": 'field'},
    },
    'fields': {
        'subfields.id': {"display_name": 'subfield'},
    },
    'subfields': {
        'topics.id': {"display_name": 'topic'},
    },
}

# Merge the audit block in (it WINS over any prior entry — intentional for the few
# relabels like authorships.institutions.lineage).
for _ent, _ov in _THREAD_B_OVERRIDES.items():
    DISPLAY_NAME_OVERRIDES.setdefault(_ent, {}).update(_ov)


# oxjob #1526: query-time join filters (core/join_resolver.py). The label is the OQL word and GUI label.
_JOIN_OVERRIDES: Dict[str, Dict[str, dict]] = {
    'works': {
        'primary_location.source.country_code': {"display_name": 'source country'},
        'primary_location.source.is_global_south': {"display_name": 'source global south'},
        'primary_location.source.is_ojs': {"display_name": 'source OJS'},
        'primary_location.source.is_high_oa_rate': {"display_name": 'source high OA rate'},
        'primary_location.source.is_preprint_repository': {"display_name": 'source preprint repository'},
        'primary_location.source.summary_stats.h_index': {"display_name": 'source h-index'},
        'primary_location.source.summary_stats.2yr_mean_citedness': {"display_name": 'source 2-year mean citedness'},
        'primary_location.source.host_organization.country_code': {"display_name": 'publisher country'},
        'funders.country_code': {"display_name": 'funder country'},
        'authorships.institutions.geo.region': {"display_name": 'institution region'},
        'authorships.institutions.geo.city': {"display_name": 'institution city'},
    },
    'sources': {
        'host_organization.country_code': {"display_name": 'publisher country'},
    },
    'authors': {
        # oxjob #2726: as the other last_known_institutions fields above
        'last_known_institutions.geo.region': {"display_name": 'last known institution region',
                                               "aliases": ['institution region']},
        'last_known_institutions.geo.city': {"display_name": 'last known institution city',
                                             "aliases": ['institution city']},
    },
    'awards': {
        'funder.country_code': {"display_name": 'funder country'},
    },
}
for _ent, _ov in _JOIN_OVERRIDES.items():
    DISPLAY_NAME_OVERRIDES.setdefault(_ent, {}).update(_ov)


# Clinical trials (oxjob #3262). The words are the website's facet labels (label-consistency gate). An institution's plain
# word is its lineage filter, the institution and its parts, as on works and authors; "exact ..." is the ID alone. NIH as a
# sponsor is the case that shows why: 2,993 trials name NIH itself, 43,707 NIH or one of its institutes.
_REGISTRY_NAMES = {
    'anzctr': 'ANZCTR', 'chictr': 'ChiCTR', 'chinadrugtrials': 'China Drug Trials', 'cris': 'CRIS', 'ctis': 'CTIS', 'ctri': 'CTRI',
    'drks': 'DRKS', 'eclaire': 'ECLAIRE', 'eudract': 'EudraCT', 'healthcanada': 'Health Canada', 'humres': 'HumRes', 'irct': 'IRCT',
    'itmctr': 'ITMCTR', 'japic': 'JapicCTI', 'jma': 'JMACCT', 'jrct': 'jRCT', 'lbctr': 'LBCTR', 'nct': 'NCT', 'ntr': 'NTR',
    'omon': 'OMON', 'pactr': 'PACTR', 'rebec': 'ReBEC', 'renis': 'RENIS', 'repec': 'REPEC', 'rpcec': 'RPCEC', 'slctr': 'SLCTR',
    'tctr': 'TCTR', 'tfda': 'Taiwan FDA', 'umin': 'UMIN', 'utn': 'UTN',
}
DISPLAY_NAME_OVERRIDES['clinical-trials'] = {
    **{f'ids.{key}': {"display_name": f'{name} number'} for key, name in _REGISTRY_NAMES.items()},
    'ids.isrctn': {"display_name": 'ISRCTN', "aliases": ['ISRCTN number']},
    'id': {"display_name": 'OpenAlex ID'},
    'ids.openalex': {"display_name": 'OpenAlex ID'},
    'doi': {"display_name": 'DOI'},
    'has_doi': {"display_name": 'has DOI'},
    'display_name': {"display_name": 'title'},
    'display_name.search': {"display_name": 'title', "aliases": ['name', 'display name']},
    'alternate_titles.search': {"display_name": 'other title'},
    'conditions.search': {"aliases": ['condition']},
    'interventions.search': {"aliases": ['intervention']},
    'outcomes.search': {"aliases": ['outcome']},
    'secondary_ids': {"display_name": 'other identifier'},
    'secondary_ids.search': {"display_name": 'other identifier'},
    'registrations.registration_number': {"display_name": 'any registration number'},
    'registrations.doi': {"display_name": 'any registration DOI'},
    'registrations.license': {"display_name": 'registration license'},
    'registrations.source.id': {"display_name": 'registry'},
    # design
    'study_designs.id': {"display_name": 'study design'},
    'phases': {"display_name": 'phase'},
    'is_masked': {"display_name": 'masked'},
    'status.id': {"display_name": 'status'},
    'last_known_status.id': {"display_name": 'last known status'},
    'registrations.status.id': {"display_name": 'status in any registry'},
    'interventions.type.id': {"display_name": 'intervention type'},
    'conditions_mesh.descriptor_ui': {"display_name": 'condition MeSH term'},
    'mesh.descriptor_ui': {"display_name": 'MeSH term'},
    # sponsors, sites, investigators and every institution of the trial
    'sponsors.institution.lineage': {"display_name": 'sponsor'},
    'sponsors.institution.id': {"display_name": 'exact sponsor'},
    'sponsors.institution.ror': {"display_name": 'sponsor ROR'},
    'sponsors.institution.type': {"display_name": 'sponsor type'},
    'sponsors.institution.country_code': {"display_name": 'sponsor country'},
    'sponsors.raw_institution_name.search': {"display_name": 'raw sponsor name'},
    'lead_sponsor.lineage': {"display_name": 'lead sponsor'},
    'lead_sponsor.id': {"display_name": 'exact lead sponsor'},
    'sites.institution.lineage': {"display_name": 'site'},
    'sites.institution.id': {"display_name": 'exact site'},
    'sites.institution.ror': {"display_name": 'site ROR'},
    'sites.institution.type': {"display_name": 'site type'},
    'sites.institution.country_code': {"display_name": 'site institution country'},
    'sites.country_code': {"display_name": 'site country'},
    'sites.raw_institution_name.search': {"display_name": 'raw site name'},
    'author.id': {"display_name": 'investigator'},
    'author.orcid': {"display_name": 'investigator ORCID'},
    'investigators.author.id': {"display_name": 'investigator profile'},
    'investigators.author.orcid': {"display_name": 'investigator profile ORCID'},
    'investigators.raw_author_name.search': {"display_name": 'investigator byline'},
    'investigators.raw_affiliation_strings.search': {"display_name": 'investigator raw affiliation'},
    'investigators.contributor_roles.id': {"display_name": 'investigator role'},
    'investigators.countries': {"display_name": 'investigator country'},
    'investigators.institutions.lineage': {"display_name": 'investigator institution'},
    'investigators.institutions.id': {"display_name": 'exact investigator institution'},
    'investigators.institutions.ror': {"display_name": 'investigator institution ROR'},
    'investigators.institutions.type': {"display_name": 'investigator institution type'},
    'investigators.institutions.country_code': {"display_name": 'investigator institution country'},
    'institutions.lineage': {"display_name": 'institution'},
    'institutions.id': {"display_name": 'exact institution'},
    'institutions.ror': {"display_name": 'institution ROR'},
    'institutions.type': {"display_name": 'institution type'},
    'institutions.country_code': {"display_name": 'institution country'},
    'institutions_distinct_count': {"display_name": 'institutions count'},
    'countries': {"display_name": 'country'},
    'countries_distinct_count': {"display_name": 'countries count'},
    'awards.id': {"display_name": 'grant', "aliases": ['award']},
    'funders.id': {"display_name": 'funder'},
    'funders.ror': {"display_name": 'funder ROR'},
    # who can join
    'eligibility.accepts_female': {"display_name": 'accepts women'},
    'eligibility.accepts_male': {"display_name": 'accepts men'},
    'eligibility.accepts_children': {"display_name": 'accepts children'},
    'eligibility.accepts_adults': {"display_name": 'accepts adults'},
    'eligibility.accepts_older_adults': {"display_name": 'accepts older adults'},
    'eligibility.accepts_healthy_volunteers': {"display_name": 'accepts healthy volunteers'},
    'eligibility.minimum_age_years': {"display_name": 'minimum age'},
    'eligibility.maximum_age_years': {"display_name": 'maximum age'},
    # papers and topics
    'results_works': {"display_name": 'results work'},
    'topics.id': {"display_name": 'topics'},
    'primary_topic.id': {"display_name": 'topic'},
    'primary_topic.subfield.id': {"display_name": 'subfield'},
    'primary_topic.field.id': {"display_name": 'field'},
    'primary_topic.domain.id': {"display_name": 'domain'},
    'topics.subfield.id': {"display_name": 'any topic subfield'},
    'topics.field.id': {"display_name": 'any topic field'},
    'topics.domain.id': {"display_name": 'any topic domain'},
    'keywords.id': {"display_name": 'keyword'},
    'sustainable_development_goals.id': {"display_name": 'SDG'},
}


# Global, entity-agnostic overrides keyed by ``param`` only. For properties whose
# canonical label is the SAME across every entity that carries them, this avoids
# repeating the same entry under 20+ entity keys. A per-entity override in
# DISPLAY_NAME_OVERRIDES still wins (more specific), so an entity can opt out.
#
# The citation/reference family is named to match the field consensus and to keep
# every filter's name distinct from its neighbours (#381 research, 2026-06-07):
#   * the COUNT is "citation count" (singular) — what Semantic Scholar
#     (citationCount), iCite (citation_count), Europe PMC (citedByCount) call it;
#   * "cited by" / "cites" stay reserved for the RELATIONSHIP filters (no system
#     reuses one word for both a count and a relationship);
#   * outgoing references use the near-universal word "references", its count
#     "reference count" (cf. Semantic Scholar referenceCount, WoS "Cited Reference
#     Count"). Old spellings are kept as OQL-parse aliases for back-compat.
GLOBAL_DISPLAY_NAME_OVERRIDES: Dict[str, dict] = {
    'cited_by_count': {"display_name": 'citation count', "aliases": ['citations', 'cited by count']},
    # #557 word unification: the outgoing citation edge displays as "cites"
    # everywhere (filter verb, column header, sort) — matching the GUI chips and
    # the oxurl input alias `cites:`. "references" is demoted to an accepted
    # input alias; `reference count` (the count column) keeps its word.
    'referenced_works': {"display_name": 'cites', "aliases": ['referenced works', 'references']},
    'referenced_works_count': {"display_name": 'reference count', "aliases": ['references count']},
    # oxjob #430 — text.search is the honest non-works canonical for the broad
    # per-entity search (name + alternate names + description/keywords). Same label
    # on every non-works entity, so it lives here, not per-entity. NOT "name": on
    # concepts/funders/awards/topics it also searches descriptions/keywords.
    # `default` / `default.search` are the demoted alternate keys/spellings.
    'text.search': {"display_name": 'text', "aliases": ['anywhere', 'any field', 'default', 'default.search', 'text']},
    # #611 follow-up (Jason 2026-07-17): `name` is an accepted input spelling for
    # the name search on every NON-works entity (`authors where name has (einstein)`).
    # Lives here so all current + future entities get it; works is shadowed by its
    # per-entity override ('title'), and the five entities with their own
    # display_name.search override carry the same alias inline (per-entity fully
    # replaces global). Alias, not label — the catalog labels are untouched.
    'display_name.search': {"aliases": ['name']},
}


def resolve_display_name(entity_type: str, param: str) -> Tuple[str, List[str]]:
    """Resolve ``(display_name, aliases)`` for one property.

    Resolution order: per-entity override → global-by-param override →
    ``(humanize(param), [])``. Always returns a non-empty ``display_name`` for any
    non-empty ``param``.
    """
    override = (DISPLAY_NAME_OVERRIDES.get(entity_type, {}).get(param)
                or GLOBAL_DISPLAY_NAME_OVERRIDES.get(param))
    if override:
        display_name = override.get("display_name") or humanize(param)
        aliases = list(override.get("aliases", []))
        return display_name, aliases
    return humanize(param), []
