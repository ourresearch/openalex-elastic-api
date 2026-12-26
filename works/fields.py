from core.fields import (
    BestOpenVersionField,
    BooleanField,
    DateField,
    DateTimeField,
    CollectionField,
    OpenAlexIDField,
    OpenAlexURLTermField,
    RangeField,
    WorkLineageField,
    ZeroWhenMissingRangeField,
    SearchField,
    TermField,
    annotate_entity_types,
    OrcidField,
    JoinField,
)
from elasticsearch_dsl import Q

from clinical_trials.contract import WORKS_NESTED_LISTS
from clinical_trials.id_fields import CitedByTrialField, TrialIdField
from core.alternate_names import ALTERNATE_NAMES
from core.exceptions import APIQueryParamsError
from core.release_gate import GatedDict, works_trials_visible
from core.same_entry import mark_nested_lists
from settings import CLINICAL_TRIALS_WORKS_PUBLIC, MAX_JOIN_IDS
from core.work_type_classes import TRADITIONAL_TYPES

PARENT_WORKS_DOCS = "https://help.openalex.org/data/relationships/"
LINK_TYPES_DOCS = "https://help.openalex.org/data/link-types/"  # oxjob #2481
PULL_NOTICE_WORKS_DOCS = "https://help.openalex.org/data/works/attributes/#pull_notice_works"  # oxjob #2264
# oxjob #2065: said by every `volume.id` filter, group_by and sort
VOLUME_RETIRED = ("volume was retired on 14 November 2026: a work's book is now one of its parent_works. "
                  "Use parent_works.id (the same work id), e.g. filter=parent_works.id:W123")

# Filters on data no work stores: each answered 0 for every value, so they answer a 400 that says so (oxjob #3042).
APC_PROVENANCE_REFUSAL = ("works don't record where an APC figure came from (the field is empty on every work). "
                          "apc_list and apc_paid hold value, currency and value_usd.")
INSTITUTION_ASSERTIONS_REFUSAL = ("works don't carry institution assertions (the field is empty on every work). For "
                                  "a work's institutions use authorships.institutions.id, .ror, .country_code, "
                                  ".type or .lineage.")

class WorkAwardNumberField(TermField):
    """awards.funder_award_id on works (oxjob #2326, IAMHRF ask 3): a work's award carries only the number the award
    shows, so a paper cited under an NIH year number (5R01DE022069-03) answered 0, while
    /awards?filter=funder_award_id:5R01DE022069-03 finds the project (R01DE022069) by its old numbers. A value now also
    matches the works of every award that lists it among its old numbers (alternate_funder_award_ids, read on the awards
    index at query time like a JoinField, and cached), so works need no new field and no re-index. The shown number, null /
    !null, group_by and sort are as before."""

    def _old_number_awards(self, numbers):
        from awards.schemas import ALTERNATE_AWARD_IDS
        from core.join_resolver import resolve_query_ids
        numbers = sorted({n.lower() for n in numbers})
        if not numbers:
            return []
        q = Q("terms", **{ALTERNATE_AWARD_IDS + ".lower": numbers})
        ids = resolve_query_ids("awards", q, "old_award_numbers|" + "|".join(numbers), MAX_JOIN_IDS)
        if ids is None:  # the join cap every query-time join has (core.join_resolver.resolve_ids)
            raise APIQueryParamsError(
                f"{self.param}:{'|'.join(numbers)[:80]} is an old number of more than {MAX_JOIN_IDS:,} awards, "
                f"more than this filter can look up at once. Filter by awards.id instead.")
        return ids

    def _or_old_numbers(self, shown, numbers):
        from core.join_resolver import terms_query
        ids = self._old_number_awards(numbers)
        return Q("bool", should=[shown, terms_query("awards.id", ids)], minimum_should_match=1) if ids else shown

    def build_query(self):
        if self.value in ("null", "!null"):
            return super().build_query()
        negated = self.value.startswith("!")
        number = self.value[1:] if negated else self.value
        self.value = number
        q = self._or_old_numbers(super().build_query(), [number])
        return ~q if negated else q

    def build_terms_query(self, values):
        return self._or_old_numbers(super().build_terms_query(values), [v for v in values if v != "null"])

# shared docstrings for when multiple fields share the same docstring (such as aliases)
DOCSTRINGS = {
    "is_global_south": "The work has an author whose affiliation is in a Global South country (read from authorships.countries). The Global South is a term used to identify regions within Latin America, Asia, Africa, and Oceania.",
    "corresponding_authors": "The work's corresponding author(s)",
    "is_corresponding": "The work has corresponding author information available",
    "is_oa": "The work is Open Access, meaning that you can read the full text without needing to pay money or log in",
    "source.is_oa": "The work is in a source that is Open Access. This is different than whether the work itself is Open Access, because the OA status of a source can change",
    "source.is_in_doaj": "The work is published in a journal that is on the journal list of DOAJ, the Directory of Open Access Journals. Journal level: whether DOAJ's article index holds a record of the work itself is a different filter, indexed_in:doaj",
    "is_accepted": "The work has {location_type} that has been accepted for publication",
    "is_published": "The work has {location_type} that has been published",
    "has_abstract": "The work has an abstract (abstract_inverted_index is not null)",
    "has_doi": "The work has a DOI (Digital Object Identifier). Usually, this means that a work has been indexed by Crossref.",
    "has_fulltext": "The work has full text available to search",
    "has_orcid": "The work has at least one author with an ORCID",
    "has_pmid": "The work is in PubMed",
    "has_pmcid": "The work is in PubMed Central",
    "has_arxiv": "The work is on arXiv (it has an arXiv ID, ids.arxiv)",
    "has_references": "The work has references, also known as outgoing citations",
    "is_paratext": 'We have marked the work as "paratext". Paratext means things like front/back cover, table of contents, and issue information.',
    "is_retracted": "The work has been retracted",
    "is_pulled": "The work's publisher, host or authors retracted, withdrew or removed it. Includes every retracted work except a retract-and-replace and a Cochrane review withdrawn as out of date",
    "has_ai_disclosure": "The work itself says AI was used to make it, for anything from language editing to the whole paper (works from 2023 on, found in the abstract, or in the full text where we have it). The statement is in ai_disclosure. false means we found no such statement, not that no AI was used",
    "is_traditional": "The work's type is a traditional scholarly work (article, book, book chapter, dissertation, conference paper, preprint, review, editorial, letter, erratum, retraction, book review, data paper, software paper). false = any other type (dataset, software, report, paratext...). Not the same as peer-reviewed.",
    "source.issn": "The work's journal, by ISSN",
    "source.type": "The type of source for the work. For example, you can filter for only works in journals, or in repositories.",
    "sustainable_development_goals": "The work's relevance to one or more of the United Nations' Sustainable Development Goals",
    "type": 'Most works are type "Article". You can also filter for books, editorials, and more.',
    "any_repository_has_fulltext": "The work’s full text is free in an Open Access repository",
    "publication_date": "The date the work was published",
    "author": "The authors of a work",
    "institution": "The institutional affiliations claimed by the authors of a work",
    "corresponding_institutions": "The institutions to which the corresponding author(s) of a work claim affiliation",
    "source": "Sources are where works are hosted, such as journals, conferences, and repositories",
    "publisher": "Publishers are companies or organizations behind the source where a work is available (such as a journal).",
    "repository": "The repositories that the work is available in",
    "license": "A work or version of a work may have an Open Access license, such as a Creative Commons license, or a publisher-specific license",
    "language": "The primary language the work is written in (as detected from titles and abstracts)",
    "cited_by": "The work's outgoing citations, or references",
    "cites": "The work's incoming citations",
    "country": "The countries represented among the work's authors' affiliations",
    "continent": "The continents of the countries among the work's authors' affiliations (read from authorships.countries)",
}

# shared documentation_links for when multiple fields share the same link (such as aliases)
DOCUMENTATION_LINKS = {
    "is_global_south": "https://developers.openalex.org/api-reference/countries",
    "corresponding_authors": "https://developers.openalex.org/api-reference/works",
    "is_corresponding": "https://developers.openalex.org/api-reference/works",
    "is_oa": "https://developers.openalex.org/api-reference/works",
    "source.is_oa": "https://developers.openalex.org/api-reference/sources",
    "source.is_in_doaj": "https://developers.openalex.org/api-reference/sources",
    "is_accepted": "https://developers.openalex.org/api-reference/works",
    "is_published": "https://developers.openalex.org/api-reference/works",
    "has_abstract": "https://developers.openalex.org/api-reference/works",
    "has_doi": "https://developers.openalex.org/api-reference/works",
    "has_fulltext": "https://developers.openalex.org/api-reference/works",
    "has_orcid": "https://developers.openalex.org/api-reference/authors",
    "has_pmid": "https://developers.openalex.org/api-reference/works",
    "has_pmcid": "https://developers.openalex.org/api-reference/works",
    "has_arxiv": "https://developers.openalex.org/api-reference/works",
    "has_references": "https://developers.openalex.org/api-reference/works",
    "is_paratext": "https://developers.openalex.org/api-reference/works",
    "is_retracted": "https://developers.openalex.org/api-reference/works",
    "is_pulled": "https://developers.openalex.org/api-reference/works",
    "has_ai_disclosure": "https://developers.openalex.org/api-reference/works",
    "is_traditional": "https://help.openalex.org/data/work-types",
    "source.issn": "https://developers.openalex.org/api-reference/sources",
    "source.type": "https://developers.openalex.org/api-reference/sources",
    "sustainable_development_goals": "https://developers.openalex.org/api-reference/works",
    "type": "https://developers.openalex.org/api-reference/works",
    "any_repository_has_fulltext": "https://developers.openalex.org/api-reference/works",
    "publication_date": "https://developers.openalex.org/api-reference/works",
    "author": "https://developers.openalex.org/api-reference/authors",
    "institution": "https://developers.openalex.org/api-reference/institutions",
    "corresponding_institutions": "https://developers.openalex.org/api-reference/works",
    "source": "https://developers.openalex.org/api-reference/sources",
    "publisher": "https://developers.openalex.org/api-reference/publishers",
    "repository": "https://developers.openalex.org/api-reference/works",
    "license": "https://developers.openalex.org/api-reference/works",
    "language": "https://developers.openalex.org/api-reference/works",
    "cited_by": "https://developers.openalex.org/api-reference/works",
    "cites": "https://developers.openalex.org/api-reference/works",
    "country": "https://developers.openalex.org/api-reference/institutions",
    "continent": "https://developers.openalex.org/api-reference/continents",
}

# Continent and Global South roll up the author's country, authorships.countries, whatever "institutions" in their names
# says: since #3125 a country can come from the affiliation's address when no institution matched, and 5.7M works had a
# country and no continent (oxjob #4001). authorships.institutions.country_code is the matched institutions' countries only.
fields = [
    BooleanField(
        param=f"authorships.institutions.is_global_south",
        custom_es_field="authorships_full.countries",
        docstring=DOCSTRINGS["is_global_south"],
        documentation_link=DOCUMENTATION_LINKS["is_global_south"],
        alternate_names=ALTERNATE_NAMES.get("is_global_south", None),
    ),
    BooleanField(
        param="authorships.is_corresponding",
        custom_es_field="authorships_full.is_corresponding",
        docstring=DOCSTRINGS["corresponding_authors"],
        documentation_link=DOCUMENTATION_LINKS["corresponding_authors"],
        alternate_names=ALTERNATE_NAMES.get("corresponding_authors", None),
    ),
    BooleanField(
        param="best_oa_location.is_oa",
        docstring=DOCSTRINGS["is_oa"],
        documentation_link=DOCUMENTATION_LINKS["is_oa"],
        alternate_names=ALTERNATE_NAMES.get("is_oa", None),
    ),
    BooleanField(
        param="best_oa_location.source.is_oa",
        docstring=DOCSTRINGS["source.is_oa"],
        documentation_link=DOCUMENTATION_LINKS["source.is_oa"],
        alternate_names=ALTERNATE_NAMES.get("source.is_oa", None),
    ),
    BooleanField(
        param="best_oa_location.source.is_in_doaj",
        docstring=DOCSTRINGS["source.is_in_doaj"],
        documentation_link=DOCUMENTATION_LINKS["source.is_in_doaj"],
        alternate_names=ALTERNATE_NAMES.get("source.is_in_doaj", None),
    ),
    TermField(
        param="best_oa_location.source.listed_in",
        # Mapped as a bare `keyword` with no `.lower` subfield (list ids are
        # lowercase by construction), so query the field itself. oxjob #1205
        custom_es_field="best_oa_location.source.listed_in",
        docstring="External source lists the source appears on, by list id (e.g. cwts-core, doaj, doyens). Membership only, non-normative (best OA location)",
        documentation_link="https://help.openalex.org/data/sources/attributes/#listed_in",
    ),
    BooleanField(
        param="best_oa_location.is_accepted",
        docstring=DOCSTRINGS["is_accepted"].format(
            location_type="an Open Access version"
        ),
        documentation_link=DOCUMENTATION_LINKS["is_accepted"],
        alternate_names=ALTERNATE_NAMES.get("is_accepted", None),
    ),
    BooleanField(
        param="best_oa_location.is_published",
        docstring=DOCSTRINGS["is_published"].format(
            location_type="an Open Access Version"
        ),
        documentation_link=DOCUMENTATION_LINKS["is_published"],
        alternate_names=ALTERNATE_NAMES.get("is_published", None),
    ),
    BooleanField("citation_normalized_percentile.is_in_top_1_percent"),
    BooleanField("citation_normalized_percentile.is_in_top_10_percent"),
    BooleanField(
        param="has_abstract",
        docstring=DOCSTRINGS["has_abstract"],
        documentation_link=DOCUMENTATION_LINKS["has_abstract"],
        alternate_names=ALTERNATE_NAMES.get("has_abstract", None),
    ),
    BooleanField(
        param="has_content.pdf"
    ),
    BooleanField(
        param="has_content.grobid_xml"
    ),
    BooleanField(
        param="has_doi",
        custom_es_field="ids.doi",
        docstring=DOCSTRINGS["has_doi"],
        documentation_link=DOCUMENTATION_LINKS["has_doi"],
        alternate_names=ALTERNATE_NAMES.get("has_doi", None),
    ),
    BooleanField(
        param="has_embeddings",
        custom_es_field="vector_embedding",
        exists=True,
        sortable=False,
        filter_refusal="no work in this index carries an embedding (the field is empty on every work).",  # oxjob #3042
    ),
    BooleanField(
        param="has_fulltext",
        docstring=DOCSTRINGS["has_fulltext"],
        documentation_link=DOCUMENTATION_LINKS["has_fulltext"],
        alternate_names=ALTERNATE_NAMES.get("has_fulltext", None),
    ),
    BooleanField(
        param="has_orcid",
        custom_es_field="authorships_full.author.orcid",
        docstring=DOCSTRINGS["has_orcid"],
        documentation_link=DOCUMENTATION_LINKS["has_orcid"],
        alternate_names=ALTERNATE_NAMES.get("has_orcid", None),
    ),
    BooleanField(
        param="has_pmid",
        custom_es_field="ids.pmid",
        docstring=DOCSTRINGS["has_pmid"],
        documentation_link=DOCUMENTATION_LINKS["has_pmid"],
        alternate_names=ALTERNATE_NAMES.get("has_pmid", None),
    ),
    BooleanField(
        param="has_pmcid",
        custom_es_field="ids.pmcid",
        docstring=DOCSTRINGS["has_pmcid"],
        documentation_link=DOCUMENTATION_LINKS["has_pmcid"],
        alternate_names=ALTERNATE_NAMES.get("has_pmcid", None),
    ),
    BooleanField(
        param="has_arxiv",
        custom_es_field="ids.arxiv",
        docstring=DOCSTRINGS["has_arxiv"],
        documentation_link=DOCUMENTATION_LINKS["has_arxiv"],
        alternate_names=ALTERNATE_NAMES.get("has_arxiv", None),
    ),
    BooleanField(
        param="has_references",
        custom_es_field="referenced_works",
        exists=True,
        docstring=DOCSTRINGS["has_references"],
        documentation_link=DOCUMENTATION_LINKS["has_references"],
        alternate_names=ALTERNATE_NAMES.get("has_references", None),
    ),
    BooleanField(param="has_oa_accepted_or_published_version", sortable=False),
    BooleanField(param="has_oa_submitted_version", sortable=False),
    BooleanField(
        param="has_old_authors",
        custom_es_field="authorships.author.id",
        sortable=False,
    ),
    BooleanField(param="has_pdf_url", custom_es_field="locations_full.pdf_url", exists=True),
    BooleanField(
        param="has_raw_affiliation_strings",
        custom_es_field="authorships.raw_affiliation_strings",
        exists=True,
        sortable=False,
    ),
    BooleanField(
        param="institutions.is_global_south",
        custom_es_field="authorships_full.countries",
        docstring=DOCSTRINGS["is_global_south"],
        documentation_link=DOCUMENTATION_LINKS["is_global_south"],
        alternate_names=ALTERNATE_NAMES.get("is_global_south", None),
        alternate_of="authorships.institutions.is_global_south",
    ),
    BooleanField(
        param="is_corresponding",
        custom_es_field="authorships_full.is_corresponding",
        alternate_of="authorships.is_corresponding",
        docstring=DOCSTRINGS["is_corresponding"],
        documentation_link=DOCUMENTATION_LINKS["is_corresponding"],
        alternate_names=ALTERNATE_NAMES.get("is_corresponding", None),
    ),
    BooleanField(
        param="is_oa",
        alias="open_access.is_oa",
        alternate_of="open_access.is_oa",
        docstring=DOCSTRINGS["is_oa"],
        documentation_link=DOCUMENTATION_LINKS["is_oa"],
        alternate_names=ALTERNATE_NAMES.get("is_oa", None),
        sort_field="open_access.is_oa",
    ),
    BooleanField(
        param="is_paratext",
        docstring=DOCSTRINGS["is_paratext"],
        documentation_link=DOCUMENTATION_LINKS["is_paratext"],
        alternate_names=ALTERNATE_NAMES.get("is_paratext", None),
    ),
    BooleanField(
        param="is_retracted",
        docstring=DOCSTRINGS["is_retracted"],
        documentation_link=DOCUMENTATION_LINKS["is_retracted"],
        alternate_names=ALTERNATE_NAMES.get("is_retracted", None),
    ),
    # oxjob #2264 (Jason, 15 Nov 2026, oxjobs plans/retractions.md § 5): pulled = retracted, withdrawn or removed
    # by the publisher, host or authors; true on every is_retracted work except a retract-and-replace and a Cochrane
    # review withdrawn as out of date (~750 works, walden retraction_pull_exemptions). Walden writes the index field only when a
    # work re-stamps, so `false` is NOT true: a doc without the field is not pulled.
    BooleanField(
        param="is_pulled",
        absent_means_false=True,
        docstring=DOCSTRINGS["is_pulled"],
        documentation_link=DOCUMENTATION_LINKS["is_pulled"],
        alternate_names=ALTERNATE_NAMES.get("is_pulled", None),
    ),
    # oxjob #2788 (Jason, 12 Dec 2026, RULINGS § 3): the work says AI was used to make it. Walden writes the index field when a
    # work re-stamps, so `false` is NOT true: a doc without the field has no statement we found.
    BooleanField(
        param="has_ai_disclosure",
        absent_means_false=True,
        docstring=DOCSTRINGS["has_ai_disclosure"],
        documentation_link=DOCUMENTATION_LINKS["has_ai_disclosure"],
        alternate_names=ALTERNATE_NAMES.get("has_ai_disclosure", None),
    ),
    # oxjob #2064: true = the work's type is one of the traditional types (core/work_type_classes.py),
    # false = any other type. Read from `type` at query time (no index field, so not sortable).
    BooleanField(
        param="is_traditional",
        true_when_in=("type", TRADITIONAL_TYPES),
        sortable=False,
        docstring=DOCSTRINGS["is_traditional"],
        documentation_link=DOCUMENTATION_LINKS["is_traditional"],
        alternate_names=ALTERNATE_NAMES.get("is_traditional", None),
    ),
    # ┌─ DEPRECATED — DO NOT USE THE `is_xpac` FILTER (#498) ─────────────────────┐
    # │ AGENTS & HUMANS: do NOT reach for `filter=is_xpac:true|false` in new code, │
    # │ queries, tools, or docs. It is RETIRED in favor of the first-class corpus  │
    # │ selector (#481):                                                            │
    # │     is_xpac:true   →  corpus=expansion   (the expansion corpus alone)        │
    # │     is_xpac:false  →  corpus=core         (the curated corpus; the default)  │
    # │     (neither)      →  corpus=all          (core + expansion)                 │
    # │ The filter conflated two different things — *selecting* a corpus vs.         │
    # │ *filtering within* one — and was a silent no-op unless paired with           │
    # │ `include_xpac=true`. That ambiguity is the footgun; `corpus` removes it.     │
    # │                                                                              │
    # │ Why this Field still exists: it is `unlisted=True` — kept LIVE so the        │
    # │ legacy REST path (`/works?filter=is_xpac:`) and any in-flight caller keep     │
    # │ executing (soft-deprecation, no hard break), but DROPPED from the public      │
    # │ `/properties` catalog so it is no longer advertised or discoverable. The      │
    # │ OQO/OQL/oxurl boundary additionally REDIRECTS any `is_xpac` leaf into          │
    # │ `corpus` (query_translation/oqo.py:redirect_is_xpac_to_corpus), so canonical   │
    # │ queries never carry it. Internal corpus→is_xpac ES mapping lives in            │
    # │ query_translation/execution.py + works/views.py (the core default) — that's    │
    # │ the engine plumbing, not a user lever. Don't resurrect this as a filter.       │
    # └────────────────────────────────────────────────────────────────────────────┘
    BooleanField(
        param="is_xpac",
        unlisted=True,
    ),
    # Location filters read `locations_full`, every location; `locations` is capped at 100 for list views (oxjob #1673).
    BooleanField(
        param="locations.is_oa",
        custom_es_field="locations_full.is_oa",
        docstring=DOCSTRINGS["is_oa"],
        documentation_link=DOCUMENTATION_LINKS["is_oa"],
        alternate_names=ALTERNATE_NAMES.get("is_oa", None),
    ),
    BooleanField(
        param="locations.source.is_oa",
        custom_es_field="locations_full.source.is_oa",
        docstring=DOCSTRINGS["source.is_oa"],
        documentation_link=DOCUMENTATION_LINKS["source.is_oa"],
        alternate_names=ALTERNATE_NAMES.get("source.is_oa", None),
    ),
    BooleanField(
        param="locations.source.has_issn", custom_es_field="locations_full.source.issn"
    ),
    BooleanField(
        param="locations.source.is_in_doaj",
        custom_es_field="locations_full.source.is_in_doaj",
        docstring=DOCSTRINGS["source.is_in_doaj"],
        documentation_link=DOCUMENTATION_LINKS["source.is_in_doaj"],
        alternate_names=ALTERNATE_NAMES.get("source.is_in_doaj", None),
    ),
    BooleanField(
        param="locations.source.is_core",
        custom_es_field="locations_full.source.is_core",
    ),
    # oxjob #2600: walden writes the field only when true (works hash unchanged elsewhere), so absent = false
    BooleanField(
        param="locations.source.is_suspected_hijacked",
        custom_es_field="locations_full.source.is_suspected_hijacked",
        absent_means_false=True,
        docstring="Any location's source is the copy of a stolen journal title ('<Journal> (suspected hijacked)'). false means not flagged, never checked and clean",
        documentation_link="https://help.openalex.org/data/sources/attributes/#is_suspected_hijacked",
    ),
    TermField(
        param="locations.source.listed_in",
        # Mapped as a bare `keyword` with no `.lower` subfield (list ids are
        # lowercase by construction), so query the field itself. oxjob #1205
        custom_es_field="locations_full.source.listed_in",
        docstring="External source lists the source appears on, by list id (e.g. cwts-core, doaj, doyens). Membership only, non-normative (any location)",
        documentation_link="https://help.openalex.org/data/sources/attributes/#listed_in",
    ),
    BooleanField(
        param="locations.is_accepted",
        custom_es_field="locations_full.is_accepted",
        docstring=DOCSTRINGS["is_accepted"].format(
            location_type="at least one version"
        ),
        documentation_link=DOCUMENTATION_LINKS["is_accepted"],
        alternate_names=ALTERNATE_NAMES.get("is_accepted", None),
    ),
    BooleanField(
        param="locations.is_published",
        custom_es_field="locations_full.is_published",
        docstring=DOCSTRINGS["is_published"].format(
            location_type="at least one version"
        ),
        documentation_link=DOCUMENTATION_LINKS["is_published"],
        alternate_names=ALTERNATE_NAMES.get("is_published", None),
    ),
    BooleanField(
        param="open_access.is_oa",
        docstring=DOCSTRINGS["is_oa"],
        documentation_link=DOCUMENTATION_LINKS["is_oa"],
        alternate_names=ALTERNATE_NAMES.get("is_oa", None),
    ),
    BooleanField(
        param="open_access.any_repository_has_fulltext",
        docstring=DOCSTRINGS["any_repository_has_fulltext"],
        documentation_link=DOCUMENTATION_LINKS["any_repository_has_fulltext"],
        alternate_names=ALTERNATE_NAMES.get("any_repository_has_fulltext", None),
    ),
    BooleanField(
        param="mag_only",
        sortable=False,
    ),
    BooleanField(
        param="primary_location.is_oa",
        docstring=DOCSTRINGS["is_oa"],
        documentation_link=DOCUMENTATION_LINKS["is_oa"],
        alternate_names=ALTERNATE_NAMES.get("is_oa", None),
    ),
    BooleanField(
        param="primary_location.source.is_oa",
        docstring=DOCSTRINGS["source.is_oa"],
        documentation_link=DOCUMENTATION_LINKS["source.is_oa"],
        alternate_names=ALTERNATE_NAMES.get("source.is_oa", None),
    ),
    BooleanField(
        param="primary_location.source.is_in_doaj",
        docstring=DOCSTRINGS["source.is_in_doaj"],
        documentation_link=DOCUMENTATION_LINKS["source.is_in_doaj"],
        alternate_names=ALTERNATE_NAMES.get("source.is_in_doaj", None),
    ),
    BooleanField(
        param="primary_location.source.is_core",
    ),
    BooleanField(
        param="primary_location.source.is_suspected_hijacked",
        absent_means_false=True,
        false_needs="primary_location.source.id",
        docstring="The primary location's source is the copy of a stolen journal title ('<Journal> (suspected hijacked)'). false means not flagged, never checked and clean",
        documentation_link="https://help.openalex.org/data/sources/attributes/#is_suspected_hijacked",
    ),
    TermField(
        param="primary_location.source.listed_in",
        # Mapped as a bare `keyword` with no `.lower` subfield (list ids are
        # lowercase by construction), so query the field itself. oxjob #1205
        custom_es_field="primary_location.source.listed_in",
        docstring="External source lists the source appears on, by list id (e.g. cwts-core, doaj, doyens). Membership only, non-normative (primary location)",
        documentation_link="https://help.openalex.org/data/sources/attributes/#listed_in",
    ),
    BooleanField(
        param="primary_location.is_accepted",
        docstring=DOCSTRINGS["is_accepted"].format(location_type="a version"),
        documentation_link=DOCUMENTATION_LINKS["is_accepted"],
        alternate_names=ALTERNATE_NAMES.get("is_accepted", None),
    ),
    BooleanField(
        param="primary_location.is_published",
        docstring=DOCSTRINGS["is_published"].format(location_type="a version"),
        documentation_link=DOCUMENTATION_LINKS["is_published"],
        alternate_names=ALTERNATE_NAMES.get("is_published", None),
    ),
    BooleanField(
        param="primary_location.source.has_issn",
        custom_es_field="primary_location.source.issn",
    ),
    DateField(
        param="created_date"
    ),
    DateField(
        param="updated_date"
    ),
    DateField(
        param="from_created_date",
        custom_es_field="created_date",
    ),
    DateField(
        param="to_created_date",
        custom_es_field="created_date",
    ),
    DateField(
        param="from_publication_date",
        custom_es_field="publication_date",
        docstring=DOCSTRINGS["publication_date"],
        documentation_link=DOCUMENTATION_LINKS["publication_date"],
        alternate_names=ALTERNATE_NAMES.get("publication_date", None),
    ),
    DateTimeField(
        param="from_updated_date",
        custom_es_field="updated_date",
    ),
    DateTimeField(
        param="to_updated_date",
        custom_es_field="updated_date",
    ),
    DateField(
        param="publication_date",
        docstring=DOCSTRINGS["publication_date"],
        documentation_link=DOCUMENTATION_LINKS["publication_date"],
        alternate_names=ALTERNATE_NAMES.get("publication_date", None),
    ),
    DateField(
        param="to_publication_date",
        custom_es_field="publication_date",
        docstring=DOCSTRINGS["publication_date"],
        documentation_link=DOCUMENTATION_LINKS["publication_date"],
        alternate_names=ALTERNATE_NAMES.get("publication_date", None),
    ),
    OpenAlexIDField(
        param="author.id",
        alias="authorships_full.author.id",
        alternate_of="authorships.author.id",
        docstring=DOCSTRINGS["author"],
        documentation_link=DOCUMENTATION_LINKS["author"],
        alternate_names=ALTERNATE_NAMES.get("author", None),
        sort_field="authorships_full.author.id",
    ),
    OpenAlexIDField(
        param="authorships.author.id",
        custom_es_field="authorships_full.author.id",
        docstring=DOCSTRINGS["author"],
        documentation_link=DOCUMENTATION_LINKS["author"],
        alternate_names=ALTERNATE_NAMES.get("author", None),
    ),
    OpenAlexIDField(
        param="authorships.institutions.id",
        custom_es_field="authorships_full.institutions.id",
        docstring=DOCSTRINGS["institution"],
        documentation_link=DOCUMENTATION_LINKS["institution"],
        alternate_names=ALTERNATE_NAMES.get("institution", None),
    ),
    OpenAlexIDField(
        param="authorships.institutions.lineage",
        custom_es_field="authorships_full.institutions.lineage",
    ),
    OpenAlexIDField(
        param="awards.id",
        docstring="The OpenAlex IDs of awards associated with this work",
        documentation_link="https://developers.openalex.org/api-reference/works",
    ),
    OpenAlexIDField(
        param="awards.funder_id",
        docstring="The OpenAlex IDs of funders for awards associated with this work",
        documentation_link="https://developers.openalex.org/api-reference/works",
    ),
    OpenAlexIDField(
        param="corresponding_author_ids",
        docstring=DOCSTRINGS["corresponding_authors"],
        documentation_link=DOCUMENTATION_LINKS["corresponding_authors"],
        alternate_names=ALTERNATE_NAMES.get("corresponding_authors", None),
    ),
    OpenAlexIDField(
        param="corresponding_institution_ids",
        docstring=DOCSTRINGS["corresponding_institutions"],
        documentation_link=DOCUMENTATION_LINKS["corresponding_institutions"],
        alternate_names=ALTERNATE_NAMES.get("corresponding_institutions", None),
    ),
    OpenAlexIDField(param="best_oa_location.source.id"),
    OpenAlexIDField(param="best_oa_location.source.host_organization"),
    OpenAlexIDField(param="best_oa_location.source.host_organization_lineage"),
    OpenAlexIDField(
        param="cited_by",
        docstring=DOCSTRINGS["cited_by"],
        documentation_link=DOCUMENTATION_LINKS["cited_by"],
        alternate_names=ALTERNATE_NAMES.get("cited_by", None),
        sortable=False,
    ),
    OpenAlexIDField(
        param="cites",
        alias="referenced_works",
        alternate_of="referenced_works",
        docstring=DOCSTRINGS["cites"],
        documentation_link=DOCUMENTATION_LINKS["cites"],
        alternate_names=ALTERNATE_NAMES.get("cites", None),
        sortable=False,
    ),
    OpenAlexIDField(
        param="concept.id", alias="concepts.id", alternate_of="concepts.id",
        sort_field="concepts.id",
    ),
    OpenAlexIDField(
        param="concepts.id",
        docstring="Concepts are abstract ideas that the work is about",
        documentation_link="https://developers.openalex.org/api-reference/concepts",
    ),
    OpenAlexIDField(param="datasets", filter_refusal="works don't list datasets (the field is empty on every work)."),  # oxjob #3042
    OpenAlexIDField(
        param="funders.id",
        docstring="The funders listed in the work's grants",
    ),
    OpenAlexIDField(
        param="ids.openalex",
        docstring="The OpenAlex ID for a work",
        documentation_link="https://developers.openalex.org/guides/get",
    ),
    OpenAlexIDField(param="institution_assertions.id", filter_refusal=INSTITUTION_ASSERTIONS_REFUSAL),
    OpenAlexIDField(param="institution_assertions.lineage", filter_refusal=INSTITUTION_ASSERTIONS_REFUSAL),
    OpenAlexIDField(
        param="institution.id",
        alias="authorships_full.institutions.id",
        alternate_of="authorships.institutions.id",
        sort_field="authorships_full.institutions.id",
    ),
    OpenAlexIDField(
        param="institutions.id",
        alias="authorships_full.institutions.id",
        alternate_of="authorships.institutions.id",
    ),
    OpenAlexIDField(
        param="journal",
        custom_es_field="primary_location.source.id",
        alternate_of="primary_location.source.id",
    ),
    OpenAlexIDField(
        param="locations.source.id",
        alias="locations_full.source.id",
        docstring=DOCSTRINGS["source"],
        documentation_link=DOCUMENTATION_LINKS["source"],
        alternate_names=ALTERNATE_NAMES.get("source", None),
    ),
    OpenAlexIDField(
        param="locations.source.host_institution_lineage",
        custom_es_field="locations_full.source.host_organization_lineage",
        alternate_of="locations.source.host_organization_lineage",
    ),
    OpenAlexIDField(param="locations.source.host_organization", alias="locations_full.source.host_organization"),
    OpenAlexIDField(
        param="locations.source.host_organization_lineage",
        alias="locations_full.source.host_organization_lineage",
    ),
    OpenAlexIDField(
        param="locations.source.publisher_lineage",
        custom_es_field="locations_full.source.host_organization_lineage",
        alternate_of="locations.source.host_organization_lineage",
    ),
    OpenAlexIDField(
        param="primary_location.source.host_institution_lineage",
        custom_es_field="primary_location.source.host_organization_lineage",
        alternate_of="primary_location.source.host_organization_lineage",
    ),
    OpenAlexIDField(
        param="primary_location.source.id",
        docstring=DOCSTRINGS["source"],
        documentation_link=DOCUMENTATION_LINKS["source"],
        alternate_names=ALTERNATE_NAMES.get("source", None),
    ),
    OpenAlexIDField(param="primary_location.source.host_organization"),
    OpenAlexIDField(param="primary_location.source.host_organization_lineage"),
    OpenAlexIDField(
        param="primary_location.source.publisher_lineage",
        custom_es_field="primary_location.source.host_organization_lineage",
        docstring=DOCSTRINGS["publisher"],
        documentation_link=DOCUMENTATION_LINKS["publisher"],
        alternate_names=ALTERNATE_NAMES.get("publisher", None),
        alternate_of="primary_location.source.host_organization_lineage",
    ),
    OpenAlexIDField(param="primary_topic.id"),
    OpenAlexIDField(
        param="openalex",
        custom_es_field="ids.openalex.lower",
        alternate_of="ids.openalex",
    ),
    OpenAlexIDField(
        param="openalex_id", alias="ids.openalex", alternate_of="ids.openalex",
        sort_field="ids.openalex",
    ),
    OpenAlexIDField(
        param="repository",
        custom_es_field="locations_full.source.id",
        docstring=DOCSTRINGS["repository"],
        documentation_link=DOCUMENTATION_LINKS["repository"],
        alternate_names=ALTERNATE_NAMES.get("repository", None),
    ),
    OpenAlexIDField(
        param="referenced_works",
        docstring=DOCSTRINGS["cites"],
        documentation_link=DOCUMENTATION_LINKS["cites"],
        alternate_names=ALTERNATE_NAMES.get("cites", None),
    ),
    OpenAlexIDField(
        param="related_to",
        docstring="Related works, based on common concepts the works have.",
        documentation_link="https://developers.openalex.org/api-reference/works",
        sortable=False,
    ),
    OpenAlexIDField(param="topics.id"),
    RangeField(
        param="apc_list.value",
        documentation_link="https://developers.openalex.org/api-reference/works",
        alternate_names=ALTERNATE_NAMES.get("apc", None),
    ),
    RangeField(
        param="apc_list.value_usd",
        docstring="The work's APC (article processing charge) <em>list</em> price (in USD). This is the price listed by the journal's publisher, which may be different than the paid price",
        documentation_link="https://developers.openalex.org/api-reference/works",
        alternate_names=ALTERNATE_NAMES.get("apc", None),
    ),
    RangeField(
        param="apc_paid.value",
        documentation_link="https://developers.openalex.org/api-reference/works",
        alternate_names=ALTERNATE_NAMES.get("apc", None),
    ),
    RangeField(
        param="apc_paid.value_usd",
        docstring="The work's APC (article processing charge) <em>paid</em> price (in USD). In some cases, this is different from the journal's list price, and this difference is made public. Otherwise, we assume the paid price is the list price",
        documentation_link="https://developers.openalex.org/api-reference/works",
        alternate_names=ALTERNATE_NAMES.get("apc", None),
    ),
    RangeField(
        param="authors_count",
        docstring="The number of authors for the work",
        documentation_link="https://developers.openalex.org/api-reference/works",
        alternate_names=ALTERNATE_NAMES.get("author", None),
    ),
    RangeField("citation_normalized_percentile.value"),
    RangeField(
        param="cited_by_count",
        docstring="The number of times the work has been cited by another work",
        documentation_link="https://developers.openalex.org/api-reference/works",
        alternate_names=ALTERNATE_NAMES.get("cites", None),
    ),
    ZeroWhenMissingRangeField(
        # oxjob #2481: stored only on works that have a review link (the rest count as 0 in the
        # filter, its negations, an ascending sort, group metric sorts and OQL calculations)
        param="reviewed_by_count",
        docstring="The number of works that review this work: peer reviews, preprint reviews and book reviews "
                  "linked to it; list them at /links?filter=target:<id>,link_type:review",
        documentation_link="https://help.openalex.org/data/works/attributes/#reviewed_by_count",
        alternate_names=ALTERNATE_NAMES.get("reviewed_by_count"),
    ),
    RangeField(
        param="cited_by_percentile_year.min",
        docstring="The minimum percentile rank for this work's citation count, compared to other works published in the same year",
    ),
    RangeField(
        param="cited_by_percentile_year.max",
        docstring="The maximum percentile rank for this work's citation count, compared to other works published in the same year",
    ),
    RangeField(param="concepts_count",  # oxjob #3042: every value answered 0
               filter_refusal="works don't store how many concepts they have. For works with a concept use "
                              "concepts.id:!null; with none, concepts.id:null."),
    RangeField(
        param="countries_distinct_count",
        docstring="The number of distinct countries represented among the work's authors",
        documentation_link="https://developers.openalex.org/api-reference/works",
    ),
    RangeField(param="fwci"),
    RangeField(param="institutions_distinct_count"),
    RangeField(
        param="locations_count",
        docstring="The number of distinct online locations we have found for the work",
        documentation_link="https://developers.openalex.org/api-reference/works",
    ),
    RangeField(
        param="publication_year",
        docstring=DOCSTRINGS["publication_date"],
        documentation_link=DOCUMENTATION_LINKS["publication_date"],
        alternate_names=ALTERNATE_NAMES.get("publication_date", None),
    ),
    RangeField(param="referenced_works_count"),
    RangeField(param="sustainable_development_goals.score"),
    RangeField(param="topics_count",
               filter_refusal="works don't store how many topics they have (at most 3). For works with a topic "
                              "use topics.id:!null; with none, topics.id:null."),
    SearchField(
        param="abstract.search",
        index="works",
        custom_es_field="abstract",
        docstring="Free text search within the work's abstract only",
        documentation_link="https://developers.openalex.org/guides/searching",
    ),
    SearchField(
        param="abstract.search.exact",
        custom_es_field="abstract.no_stem",
        docstring="Free text search within the work's abstract only, without stemming",
        documentation_link="https://developers.openalex.org/guides/searching",
    ),
    SearchField(
        param="default.search",
        index="works",
        alternate_of="fulltext.search",
        docstring="(DEPRECATED — use fulltext.search) Free text search among the work's title, abstract (when available) and full text (when available)",
        documentation_link="https://developers.openalex.org/guides/searching",
    ),
    SearchField(
        param="default.search.exact",
        index="works",
        alternate_of="fulltext.search.exact",
        docstring="(DEPRECATED — use fulltext.search.exact) Free text search among the work's title, abstract and full text, without stemming. The no-stem field wildcards (* and ?) must target.",
        documentation_link="https://developers.openalex.org/guides/searching",
    ),
    SearchField(param="display_name.search", index="works"),
    SearchField(
        param="display_name.search.exact", custom_es_field="display_name.no_stem"
    ),
    SearchField(
        param="fulltext.search",
        index="works",
        docstring="Free text search among the work's title, abstract (when available) and full text (when available)",
        documentation_link="https://developers.openalex.org/guides/searching",
    ),
    SearchField(
        param="fulltext.search.exact",
        index="works",
        docstring="Free text search among the work's title, abstract and full text, without stemming. The no-stem field wildcards (* and ?) must target.",
        documentation_link="https://developers.openalex.org/guides/searching",
    ),
    SearchField(
        param="keyword.search",
        # Case-blind, as the docs say every search is (oxjob #2903).
        custom_es_field="keywords.display_name.lower",
        docstring="Free text search within the work's keywords only",
        documentation_link="https://developers.openalex.org/guides/searching",
    ),
    SearchField(
        # The old name of raw_affiliation_strings.search.exact (oxjob #400): the field
        # was never stemmed, so `.search` named a mode it didn't have. Still accepted
        # everywhere and byte-identical; the public catalog lists only `.search.exact`.
        param="raw_affiliation_strings.search",
        custom_es_field="authorships.raw_affiliation_strings",
        alternate_of="raw_affiliation_strings.search.exact",
        docstring="(DEPRECATED — use raw_affiliation_strings.search.exact) Free text search on raw affiliation strings, without stemming",
    ),
    SearchField(
        # The underlying ES field is indexed WITHOUT stemming (standard analyzer),
        # so raw affiliation search has only this exact mode (#800, #400).
        param="raw_affiliation_strings.search.exact",
        custom_es_field="authorships.raw_affiliation_strings",
        docstring="Free text search on raw affiliation strings, without stemming",
    ),
    TermField(
        param="raw_affiliation_strings",
        custom_es_field="authorships.raw_affiliation_strings.keyword",
        docstring="Exact match on raw affiliation strings",
    ),
    SearchField(
        param="raw_author_name.search",
        custom_es_field="authorships.raw_author_name",
    ),
    TermField(
        param="authorships.raw_orcid",
        alias="authorships_full.raw_orcid",
        docstring="Exact match on the raw ORCID as provided by the source",
    ),
    SearchField(
        param="semantic.search",
        custom_es_field="vector_embedding",
    ),
    SearchField(
        param="title.search",
        index="works",
        custom_es_field="display_name",
        alternate_of="display_name.search",
        docstring="Free text search within the work's title only",
        documentation_link="https://developers.openalex.org/guides/searching",
    ),
    SearchField(
        param="title.search.exact",
        custom_es_field="display_name.no_stem",
        alternate_of="display_name.search.exact",
        docstring="Free text search within the work's title only, without stemming",
        documentation_link="https://developers.openalex.org/guides/searching",
    ),
    SearchField(
        param="title_and_abstract.search",
        index="works",
        docstring="Free text search within the work's title and abstract",
        documentation_link="https://developers.openalex.org/guides/searching",
    ),
    SearchField(
        param="title_and_abstract.search.exact",
        docstring="Free text search within the work's title and abstract, without stemming",
        documentation_link="https://developers.openalex.org/guides/searching",
    ),
    SearchField(
        param="title_abstract_keywords.search",
        index="works",
        docstring="Free text search within the work's title and abstract, plus the keywords a phrase in the query names",
        documentation_link="https://developers.openalex.org/guides/searching",
    ),
    SearchField(
        param="title_abstract_keywords.search.exact",
        index="works",
        docstring="Free text search within the work's title and abstract (without stemming), plus the keywords a phrase in the query names",
        documentation_link="https://developers.openalex.org/guides/searching",
    ),
    TermField(param="apc_list.currency"),
    TermField(param="apc_list.provenance", filter_refusal=APC_PROVENANCE_REFUSAL),
    TermField(param="apc_paid.currency"),
    TermField(
        param="apc_paid.provenance",
        docstring="The source of our information about the work's APC. Works with OpenAPC data might have more accurate prices for APC paid.",
        documentation_link="https://developers.openalex.org/api-reference/works",
        filter_refusal=APC_PROVENANCE_REFUSAL,
    ),
    OpenAlexURLTermField(  # I136199984 = its URL form (oxjob #2140)
        param="authorships.affiliations.institution_ids",
        custom_es_field="authorships_full.affiliations.institution_ids.keyword",
    ),
    OrcidField(
        param="author.orcid",
        alias="authorships_full.author.orcid",
        alternate_of="authorships.author.orcid",
        sort_field="authorships.author.orcid",
    ),
    OrcidField(
        param="authorships.author.orcid",
        alias="authorships_full.author.orcid",
        docstring="The work's authors, by ORCID. Matches any ORCID observed on the author's profile (authorships.author.observed_orcids), not only the primary",
        documentation_link="https://developers.openalex.org/api-reference/authors",
    ),
    TermField(
        param="authorships.countries",
        alias="authorships_full.countries",
        docstring=DOCSTRINGS["country"],
        documentation_link=DOCUMENTATION_LINKS["country"],
        alternate_names=ALTERNATE_NAMES.get("country", None),
    ),
    TermField(
        param="authorships.institutions.country_code",
        alias="authorships_full.institutions.country_code",
        docstring=DOCSTRINGS["country"],
        documentation_link=DOCUMENTATION_LINKS["country"],
        alternate_names=ALTERNATE_NAMES.get("country", None),
    ),
    TermField(
        param=f"authorships.institutions.continent",
        alias="authorships_full.countries",
        docstring=DOCSTRINGS["continent"],
        documentation_link=DOCUMENTATION_LINKS["continent"],
        alternate_names=ALTERNATE_NAMES.get("continent", None),
        sortable=False,
    ),
    TermField(
        param="authorships.institutions.ror",
        alias="authorships_full.institutions.ror",
        docstring="The work's authors' institutional affiliations, using ROR ID",
        documentation_link="https://developers.openalex.org/api-reference/institutions",
    ),
    TermField(
        # oxjob #2437: entity_type author-types (core.fields.ENTITY_ID_PARAM_TYPES). Every authorship, like the
        # other authorships filters; `!software-agent` is a must_not on that array, so it keeps the works where NO
        # authorship is a software agent (untyped authors and works with no authors included).
        param="authorships.author.type",
        alias="authorships_full.author.type",
        docstring="What kind of agent each of the work's authors is: human, organization or software-agent (an AI "
                  "agent or other bot). Null means not stated, which is most authors. "
                  "authorships.author.type:!software-agent keeps the works with no software-agent author",
        documentation_link="https://help.openalex.org/data/author-types/",
        alternate_names=ALTERNATE_NAMES.get("author_type", None),
    ),
    TermField(
        param="authorships.institutions.type",
        alias="authorships_full.institutions.type",
        docstring='The type of institutions affiliated with the work. For example, universities are type "Education," and hospitals are type "Healthcare".',
        documentation_link="https://developers.openalex.org/api-reference/institutions",
    ),
    TermField(
        param="best_oa_location.landing_page_url",
        custom_es_field="best_oa_location.landing_page_url",
    ),
    TermField(
        param="best_oa_location.source.issn",
    ),
    TermField(
        param="best_oa_location.license_id",
        custom_es_field="best_oa_location.license_id.keyword",
        alternate_of="best_oa_location.license",
    ),
    TermField(
        param="best_oa_location.license",
        docstring=DOCSTRINGS["license"],
        documentation_link=DOCUMENTATION_LINKS["license"],
        alternate_names=ALTERNATE_NAMES.get("license", None),
        custom_es_field="best_oa_location.license_id.keyword",
    ),
    TermField(param="best_oa_location.source.type"),
    # raw_type is text + .keyword in the index (no .lower): the default .lower answered 0 (oxjob #1901).
    # .keyword is case-sensitive: the value as the record has it, as group_by shows it.
    TermField(param="best_oa_location.raw_type", custom_es_field="best_oa_location.raw_type.keyword",
              sort_field="best_oa_location.raw_type.keyword"),
    TermField(
        param="best_oa_location.version",
        docstring="The version of the work that is available Open Access",
        documentation_link="https://developers.openalex.org/api-reference/works",
    ),
    # the best open copy's version, as its group_by reads it (oxjob #2140; was every location's)
    BestOpenVersionField(param="best_open_version", custom_es_field="best_oa_location.version"),
    TermField(param="biblio.first_page"),
    TermField(param="biblio.issue"),
    TermField(param="biblio.last_page"),
    # oxjob #1554 (Jason, 2026-10-10): "volume" now means the volume itself (`volume.id`, a
    # chapter's book), and filtering on the citation's volume NUMBER is no longer supported:
    # no OQL word, no GUI facet, not in the `/properties` catalog or the docs. `unlisted`
    # (soft-deprecation, #498, like `is_xpac`) keeps `filter=biblio.volume:` executing for the
    # REST callers that still send it (~8K calls/day in Oct 2026, citation lookups) instead of
    # 400ing them. The value itself stays in the work record (`biblio.volume`).
    TermField(param="biblio.volume", unlisted=True),
    TermField(param="concepts.wikidata"),
    TermField(param="display_name", custom_es_field="display_name.lower"),
    TermField(
        param="doi",
        alias="ids.doi",
        docstring="The DOI (Digital Object Identifier) for a work",
        documentation_link="https://developers.openalex.org/api-reference/works",
    ),
    TermField(param="doi_starts_with", custom_es_field="ids.doi"),
    # The work's arXiv id, https://arxiv.org/abs/<id>, one per work (oxjob #2177). Takes any form /works/arxiv: takes;
    # core.fields TermField._arxiv_query also matches arXiv's DOI record and arXiv pages on a location. The alias is the
    # DOI field that query reads.
    TermField(
        param="ids.arxiv",
        alias="ids.doi",
        sort_field="ids.arxiv",
        docstring="The work's arXiv ID, as https://arxiv.org/abs/<id> or the bare id (2305.18290, hep-th/9901001)",
        documentation_link="https://developers.openalex.org/api-reference/works",
    ),
    TermField(param="fulltext_origin",  # oxjob #3042: every value answered 0
              filter_refusal="works don't record where their full text came from (the field is empty on every "
                             "work). For works with searchable full text use has_fulltext:true."),
    TermField(
        # oxjob #1709 (policy ruling D19, 30 Nov 2026): how much of publication_date the record states. ES holds day,
        # month or year on the house keyword + `.lower` mapping; a doc without it means we can't tell (null), which
        # `publication_date_precision:null` finds and group_by counts as "unknown".
        param="publication_date_precision",
        docstring="How much of publication_date the work's record states: day, month or year; null when we can't "
                  "tell. With month, the day shown is a placeholder (01); with year, the month and day are (01-01).",
        documentation_link=DOCUMENTATION_LINKS["publication_date"],
    ),
    TermField(param="ids.mag", custom_es_field="ids.mag"),
    TermField(param="ids.pmid", custom_es_field="ids.pmid"),
    TermField(param="ids.pmcid", custom_es_field="ids.pmcid"),
    TermField(
        # oxjob #3090: a book's ISBNs, stored as ISBN-13 digits (bare keyword); any form a user types is read as those
        param="ids.isbn",
        custom_es_field="ids.isbn",
        docstring="The book's ISBNs (ISBN-13). Accepts ISBN-10 or ISBN-13, with or without hyphens. Only books carry "
                  "ISBNs; a chapter reaches its book through parent_works.",
        documentation_link="https://developers.openalex.org/api-reference/works",
    ),
    TermField(
        param="indexed_in",
        docstring="The indexes that hold a record of the work (arxiv, crossref, datacite, doaj, pubmed). doaj is article level: DOAJ's article index holds a record of this work. Whether its journal is on DOAJ's journal list is a different filter, primary_location.source.is_in_doaj; a work in a DOAJ journal lacks doaj here when DOAJ holds no record of that article",
    ),
    TermField(param="institution_assertions.country_code", filter_refusal=INSTITUTION_ASSERTIONS_REFUSAL),
    TermField(param="institution_assertions.ror", filter_refusal=INSTITUTION_ASSERTIONS_REFUSAL),
    TermField(param="institution_assertions.type", filter_refusal=INSTITUTION_ASSERTIONS_REFUSAL),
    TermField(
        param="institutions.country_code",
        alias="authorships_full.institutions.country_code",
        alternate_of="authorships.institutions.country_code",
        docstring=DOCSTRINGS["country"],
        documentation_link=DOCUMENTATION_LINKS["country"],
        alternate_names=ALTERNATE_NAMES.get("country", None),
    ),
    TermField(
        param="institutions.continent",
        alias="authorships_full.countries",
        docstring=DOCSTRINGS["continent"],
        documentation_link=DOCUMENTATION_LINKS["continent"],
        alternate_names=ALTERNATE_NAMES.get("continent", None),
        alternate_of="authorships.institutions.continent",
        sortable=False,
    ),
    TermField(
        param="institutions.ror",
        alias="authorships_full.institutions.ror",
        alternate_of="authorships.institutions.ror",
    ),
    TermField(
        param="institutions.type",
        alias="authorships_full.institutions.type",
        alternate_of="authorships.institutions.type",
    ),
    TermField(param="keywords.id", custom_es_field="keywords.id"),
    WorkAwardNumberField(  # the number shown, or an old one of the award (oxjob #2326)
        param="awards.funder_award_id",
        docstring="The funder's award ID for awards associated with this work",
        documentation_link="https://developers.openalex.org/api-reference/works",
    ),
    TermField(
        param="awards.funder_display_name",
        # works-v34 maps this as a bare keyword (no `.lower` subfield), so the default
        # `.lower` filter matched 0 works for every funder while group_by worked. Exact,
        # case-sensitive match on the keyword until a rebuild adds `.lower`.
        custom_es_field="awards.funder_display_name",
        docstring="The display names of funders for awards associated with this work",
        documentation_link="https://developers.openalex.org/api-reference/works",
    ),
    TermField(
        param="awards.doi",
        docstring="The DOIs of awards associated with this work",
        documentation_link="https://developers.openalex.org/api-reference/works",
    ),
    TermField(
        param="language",
        docstring=DOCSTRINGS["language"],
        documentation_link=DOCUMENTATION_LINKS["language"],
        alternate_names=ALTERNATE_NAMES.get("language", None),
    ),
    TermField(
        param="locations.landing_page_url", custom_es_field="locations_full.landing_page_url"
    ),
    TermField(param="locations.source.issn", alias="locations_full.source.issn"),
    TermField(
        param="locations.license",
        docstring=DOCSTRINGS["license"],
        documentation_link=DOCUMENTATION_LINKS["license"],
        alternate_names=ALTERNATE_NAMES.get("license", None),
        custom_es_field="locations_full.license_id.keyword",
    ),
    TermField(
        param="locations.license_id",
        custom_es_field="locations_full.license_id.keyword",
        alternate_of="locations.license",
    ),
    TermField(param="locations.source.type", alias="locations_full.source.type"),
    TermField(param="locations.raw_type", alias="locations_full.raw_type", custom_es_field="locations_full.raw_type.keyword",
              sort_field="locations_full.raw_type.keyword"),  # .keyword, see best_oa_location.raw_type (oxjob #1901)
    TermField(param="locations.version", alias="locations_full.version"),
    TermField(param="mag", custom_es_field="ids.mag", alternate_of="ids.mag"),
    TermField(
        param="oa_status",
        alias="open_access.oa_status",
        alternate_of="open_access.oa_status",
        sort_field="open_access.oa_status",
    ),
    TermField(
        param="open_access.oa_status",
        docstring="""The work's Open Access (OA) status, such as "gold," "green," or "hybrid".""",
        documentation_link="https://developers.openalex.org/api-reference/works",
    ),
    TermField(param="pmid", custom_es_field="ids.pmid", alternate_of="ids.pmid"),
    TermField(param="pmcid", custom_es_field="ids.pmcid", alternate_of="ids.pmcid"),
    TermField(param="isbn", custom_es_field="ids.isbn", alternate_of="ids.isbn"),  # oxjob #3090
    TermField(param="arxiv", alias="ids.doi", sort_field="ids.arxiv", alternate_of="ids.arxiv"),
    TermField(
        param="primary_location.landing_page_url",
        custom_es_field="primary_location.landing_page_url",
    ),
    TermField(
        param="primary_location.license",
        docstring=DOCSTRINGS["license"],
        documentation_link=DOCUMENTATION_LINKS["license"],
        alternate_names=ALTERNATE_NAMES.get("license", None),
        custom_es_field="primary_location.license_id.keyword",
    ),
    TermField(
        param="primary_location.license_id",
        custom_es_field="primary_location.license_id.keyword",
        alternate_of="primary_location.license",
    ),
    TermField(
        param="primary_location.source.issn",
        docstring="The work's journal, by ISSN",
        documentation_link="https://developers.openalex.org/api-reference/sources",
    ),
    TermField(
        param="primary_location.source.type",
        docstring=DOCSTRINGS["source.type"],
        documentation_link=DOCUMENTATION_LINKS["source.type"],
        alternate_names=ALTERNATE_NAMES.get("source.type", None),
    ),
    TermField(param="primary_location.raw_type", custom_es_field="primary_location.raw_type.keyword",
              sort_field="primary_location.raw_type.keyword"),  # .keyword, see best_oa_location.raw_type (oxjob #1901)
    TermField(param="primary_location.version"),
    TermField(
        param="primary_topic.domain.id", custom_es_field="primary_topic.domain.id"
    ),
    TermField(param="primary_topic.field.id", custom_es_field="primary_topic.field.id"),
    TermField(
        param="primary_topic.subfield.id", custom_es_field="primary_topic.subfield.id"
    ),
    TermField(
        param="sustainable_development_goals.id",
        docstring=DOCSTRINGS["sustainable_development_goals"],
        documentation_link=DOCUMENTATION_LINKS["sustainable_development_goals"],
        alternate_names=ALTERNATE_NAMES.get("sustainable_development_goals"),
    ),
    TermField(
        # oxjob #1312: how the research was done — seven PubMed-backed values (RCT,
        # clinical trial, observational study, case report, systematic review,
        # meta-analysis, study protocol), parents included (RCT => clinical trial,
        # meta-analysis => systematic review). ES holds the full id
        # (https://openalex.org/study-designs/<slug>) on the house keyword + `.lower`
        # mapping; the filter accepts the slug, short or full id (core/fields.py).
        param="study_designs.id",
        docstring="How the research reported in the work was done (e.g. randomized controlled trial, systematic review), from PubMed's publication types where a MEDLINE-indexed record has them, otherwise assigned automatically; empty when the work reports no study",
        documentation_link="https://help.openalex.org/data/study-designs/",
    ),
    # oxjob #2065: parent and child works. A work that is part of another names its parents in
    # `parent_works` [{id, display_name, link_type}]. ES holds the full work id on keyword + `.lower`
    # (W123 expands) and the link type key (subwork, component, data-series: oxjob #2724) on keyword +
    # `.lower`.
    OpenAlexIDField(
        param="parent_works.id",
        docstring="A work this work is part of, such as a chapter's book or a figure's article; the filter "
                  "lists the works whose parent is that work (a book's chapters)",
        documentation_link=PARENT_WORKS_DOCS,
        alternate_names=ALTERNATE_NAMES.get("parent_works"),
    ),
    TermField(
        # oxjob #2481: the old name of parent_works.link_type, read the same (the same index field, values and
        # group_by rows) until 1 March 2027. entity_type relationships (core.fields.ENTITY_ID_PARAM_TYPES).
        param="parent_works.relationship",
        alias="parent_works.link_type",
        sort_field="parent_works.link_type",
        docstring="The old name of parent_works.link_type, read the same until 1 March 2027: subwork, component "
                  "or data-series",
        documentation_link=LINK_TYPES_DOCS,
    ),
    TermField(
        # oxjob #2481, #2724: entity link-types; group_by rows are named from config/link-types.yaml. A value of
        # volume reads as subwork and part answers a 400 (core/parent_link_types.py).
        param="parent_works.link_type",
        docstring="How the work relates to a parent work (its link type): subwork (a work in its own right "
                  "published inside a larger work, such as a chapter in an edited book, a paper in a proceedings "
                  "volume, an article in an issue or a signed encyclopedia entry), component (a piece that "
                  "depends on that work for its meaning, such as a figure, table, supplement, data file, page or "
                  "front matter) or data-series (one record of a data series)",
        documentation_link=LINK_TYPES_DOCS,
    ),
    BooleanField(
        param="has_parent_work",
        custom_es_field="parent_works.id",
        exists=True,
        sortable=False,
        docstring="The work is part of another work (true when it lists any parent_works)",
        documentation_link=PARENT_WORKS_DOCS,
        alternate_names=ALTERNATE_NAMES.get("has_parent_work"),
    ),
    WorkLineageField(
        # stored only on works that have a parent or a child: the filter also matches the work itself
        param="lineage",
        docstring="The work itself and every work above it (its parent, its parent's parent...), nearest "
                  "first; lineage:W123 lists W123 and every work under it",
        documentation_link=PARENT_WORKS_DOCS,
        alternate_names=ALTERNATE_NAMES.get("lineage"),
    ),
    ZeroWhenMissingRangeField(
        # stored only on works that have a parent or a child: no stored value counts as 0
        param="child_works_count",
        docstring="The number of works that name this work as a parent (a book's chapters, an article's "
                  "figures and supplements)",
        documentation_link=PARENT_WORKS_DOCS,
        alternate_names=ALTERNATE_NAMES.get("child_works_count"),
    ),
    # oxjob #2264: the notices that retracted, withdrew or removed a work, in `pull_notice_works` [{id, display_name,
    # link_type}]. ES holds the notice's full work id and the link-types key (retraction, withdrawal, removal), each on
    # keyword + `.lower`. Both filters ask about pulled works, so they bring them back (core.default_view
    # PULLED_FIELD_KEYS: a redirect to the same URL plus include_pulled=true).
    OpenAlexIDField(
        param="pull_notice_works.id",
        docstring="A notice that retracted, withdrew or removed this work; the filter lists the works that notice "
                  "pulled (one notice can retract many works)",
        documentation_link=PULL_NOTICE_WORKS_DOCS,
        alternate_names=ALTERNATE_NAMES.get("pull_notice_works"),
    ),
    TermField(
        # entity_type link-types (core.fields.ENTITY_ID_PARAM_TYPES): values check against config/link-types.yaml
        # and group_by rows are named from it
        param="pull_notice_works.link_type",
        docstring="The kind of notice that pulled the work: retraction (it should no longer be relied on), "
                  "withdrawal (withdrawn, usually soon after it appeared, for a publishing reason) or removal "
                  "(its content taken down, usually for legal or safety reasons)",
        documentation_link=PULL_NOTICE_WORKS_DOCS,
        alternate_names=ALTERNATE_NAMES.get("pull_notice_works"),
    ),
    # oxjob #2065 (Jason, 13 Nov 2026): `volume` is retired; a work's book is one of its parent works.
    # The filter, group_by and sort answer a JSON 400 that says so (filter_refusal, oxjob #1901).
    OpenAlexIDField(
        param="volume.id",
        filter_refusal=VOLUME_RETIRED,
    ),
    TermField(param="topics.domain.id", custom_es_field="topics.domain.id"),
    TermField(param="topics.field.id", custom_es_field="topics.field.id"),
    TermField(param="topics.subfield.id", custom_es_field="topics.subfield.id"),
    TermField(
        param="type",
        # #394: collectible as a `work-types` collection. The bare `type` param
        # is polysemous across endpoints (source-type on /sources,
        # institution-type on /institutions), so entity_type is set directly
        # here, not via the global ENTITY_ID_PARAM_TYPES dict.
        entity_type="work-types",
        docstring=DOCSTRINGS["type"],
        documentation_link=DOCUMENTATION_LINKS["type"],
        alternate_names=ALTERNATE_NAMES.get("work.type", None),
    ),
    TermField(param="type_crossref",
              filter_refusal="works no longer carry Crossref's type label (it is empty on every work). For the "
                             "label a source gave, use primary_location.raw_type: (e.g. "
                             "primary_location.raw_type:journal-article); for OpenAlex's own type, use type:."),
    TermField(
        param="version",
        custom_es_field="locations_full.version",
        alternate_of="locations.version",
    ),
    CollectionField(entity_type="works"),
    # oxjob #1526: filters on the related source, publisher, funder and institution, looked up at
    # query time in their own index (core/join_resolver.py). Filter only: no sort, no group_by.
    JoinField(param="primary_location.source.country_code", target_entity="sources", target_param="country_code",
              local_field="primary_location.source.id", like=TermField, entity_type="countries",
              docstring="The country of the work's primary source (journal), looked up in the sources index"),
    JoinField(param="primary_location.source.is_global_south", target_entity="sources", target_param="is_global_south",
              local_field="primary_location.source.id", like=BooleanField,
              docstring="Whether the work's primary source is based in the Global South"),
    JoinField(param="primary_location.source.is_ojs", target_entity="sources", target_param="is_ojs",
              local_field="primary_location.source.id", like=BooleanField,
              docstring="Whether the work's primary source is published on Open Journal Systems"),
    JoinField(param="primary_location.source.is_high_oa_rate", target_entity="sources", target_param="is_high_oa_rate",
              local_field="primary_location.source.id", like=BooleanField,
              docstring="Whether the work's primary source has a high open-access rate"),
    JoinField(param="primary_location.source.is_preprint_repository", target_entity="sources",
              target_param="is_preprint_repository", local_field="primary_location.source.id", like=BooleanField,
              docstring="Whether the work's primary source is a preprint repository"),
    JoinField(param="primary_location.source.summary_stats.h_index", target_entity="sources",
              target_param="summary_stats.h_index", local_field="primary_location.source.id", like=RangeField,
              docstring="The h-index of the work's primary source, as of today"),
    JoinField(param="primary_location.source.summary_stats.2yr_mean_citedness", target_entity="sources",
              target_param="summary_stats.2yr_mean_citedness", local_field="primary_location.source.id", like=RangeField,
              docstring="The 2-year mean citedness of the work's primary source, as of today"),
    JoinField(param="primary_location.source.host_organization.country_code", target_entity="publishers",
              target_param="country_codes", local_field="primary_location.source.host_organization_lineage",
              like=TermField, entity_type="countries",
              docstring="The country of the publisher of the work's primary source (including parent publishers)"),
    JoinField(param="funders.country_code", target_entity="funders", target_param="country_code",
              local_field="funders.id", like=TermField, entity_type="countries",
              docstring="The country of a funder of the work"),
    JoinField(param="authorships.institutions.geo.region", target_entity="institutions", target_param="geo.region",
              local_field="authorships_full.institutions.id", like=TermField,
              docstring="The region (state, province) of an institution an author is affiliated with on the work"),
    JoinField(param="authorships.institutions.geo.city", target_entity="institutions", target_param="geo.city",
              local_field="authorships_full.institutions.id", like=TermField,
              docstring="The city of an institution an author is affiliated with on the work"),
]

# oxjob #3262 (Launch B): the clinical trials a work cites, `clinical_trials` [{id, registration_numbers,
# reports_results}], one entry per trial, and `cited_by_clinical_trial_count` (SCHEMA §§ 5.1, 9). Stored only on works that have them: no list means none, no count
# means 0. ES maps the list as nested with include_in_root, so plain dotted paths read it, each string keyword + `lower`.
# Gated by core.release_gate until CLINICAL_TRIALS_WORKS_PUBLIC: hidden entries of fields_dict, which iteration (and so
# /properties, the OQL and the generated docs) never lists.
TRIALS_DOCS = "https://help.openalex.org/data/clinical-trials/"
clinical_trial_fields = [
    TrialIdField(
        param="clinical_trials.id",
        entity_type="clinical-trials",
        docstring="A clinical trial the work cites, by the trial's OpenAlex ID (R...)",
        sortable=False,
        documentation_link=TRIALS_DOCS,
    ),
    # a work with entries of both kinds is in both groups, and both filters match it; with clinical_trials.id beside it,
    # only that trial's entry counts (core.same_entry). A work that cites no trial is in neither.
    BooleanField(
        param="clinical_trials.reports_results",
        docstring="Whether the work reports results of a clinical trial it cites (true), or cites a trial without "
                  "reporting its results (false)",
        sortable=False,
        documentation_link=TRIALS_DOCS,
    ),
    TermField(
        param="clinical_trials.registration_numbers",
        docstring="A registry number of a clinical trial the work cites, as papers print it (NCT04381936, "
                  "ISRCTN50189673, 2020-001113-21)",
        sortable=False,
        documentation_link=TRIALS_DOCS,
    ),
    BooleanField(
        param="has_clinical_trials",
        custom_es_field="clinical_trials.reports_results",   # on every entry, never null
        exists=True,
        sortable=False,
        docstring="The work cites any clinical trial",
        documentation_link=TRIALS_DOCS,
    ),
    ZeroWhenMissingRangeField(
        param="cited_by_clinical_trial_count",
        docstring="The number of clinical trials whose registry records cite this work",
        documentation_link=TRIALS_DOCS,
    ),
    CitedByTrialField(
        param="cited_by_clinical_trial",
        docstring="The works a clinical trial's registry records cite, by the trial's OpenAlex ID (R...)",
        documentation_link=TRIALS_DOCS,
    ),
]
mark_nested_lists(clinical_trial_fields, WORKS_NESTED_LISTS)   # clinical_trials.id with .reports_results: one entry
if CLINICAL_TRIALS_WORKS_PUBLIC:
    fields += clinical_trial_fields

# Cross-type collection filter (#266): annotate Field.entity_type for fields
# whose param has unambiguous entity-ID semantics. Endpoint-specific ID fields
# (works' canonical id) are also tagged below.
annotate_entity_types(fields + clinical_trial_fields)   # the gated ones too, so they go live as admins saw them
for f in fields:
    if f.param in ("ids.openalex", "openalex", "openalex_id") and f.entity_type is None:
        f.entity_type = "works"

# Every works search field builds with the works citation boost (oxjob #1521), so
# each must know its index; some entries above predate the index argument.
for f in fields + clinical_trial_fields:
    if isinstance(f, SearchField) and not f.index:
        f.index = "works"

fields_dict = GatedDict({f.param: f for f in fields}, {f.param: f for f in clinical_trial_fields}, works_trials_visible)
