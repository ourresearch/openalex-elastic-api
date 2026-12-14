from core.fields import (
    BooleanField,
    DateField,
    DateTimeField,
    CollectionField,
    OpenAlexIDField,
    PhraseField,
    RangeField,
    SearchField,
    TermField,
    annotate_entity_types,
    JoinField,
)
from core.alternate_names import ALTERNATE_NAMES

# shared docstrings for when multiple fields share the same docstring (such as aliases)
DOCSTRINGS = {
    "openalex": "The OpenAlex ID for the source",
    "concept": "Concepts that the source's works tend to be about",
    "type": "The source type, such as journal or repository",
}

# shared documentation_links for when multiple fields share the same link (such as aliases)
DOCUMENTATION_LINKS = {
    "openalex": "https://developers.openalex.org/guides/get",
    "concept": "https://developers.openalex.org/api-reference/concepts",
    "type": "https://developers.openalex.org/api-reference/sources",
}

# OpenAlex holds no J-STAGE membership for sources; these filters answered a silent 0 (oxjob #1901).
JSTAGE_REFUSAL = ("OpenAlex doesn't record which sources are in J-STAGE. The source lists it does hold are in "
                  "listed_in (group_by=listed_in shows them).")

fields = [
    BooleanField(param="has_issn", custom_es_field="ids.issn_l"),
    BooleanField(
        param="is_in_doaj",
        docstring="The journal is on the journal list of DOAJ, the Directory of Open Access Journals. Journal level: whether DOAJ's article index holds a record of a single work is a different filter on works, indexed_in:doaj",
        documentation_link="https://developers.openalex.org/api-reference/sources",
        alternate_names=ALTERNATE_NAMES.get("source.is_in_doaj", None),
    ),
    BooleanField(
        param="is_oa",
        docstring="The source is currently Open Access",
        documentation_link="https://developers.openalex.org/api-reference/sources",
        alternate_names=ALTERNATE_NAMES.get("is_oa", None),
    ),
    BooleanField(
        param="is_core",
    ),
    # oxjob #2600: absent counts as false (a doc indexed before the field existed is not flagged)
    BooleanField(
        param="is_suspected_hijacked",
        absent_means_false=True,
        docstring="The source is the copy of a stolen journal title, recorded as its own source '<Journal> (suspected hijacked)'. false means not flagged, never checked and clean",
        documentation_link="https://help.openalex.org/data/sources/attributes/#is_suspected_hijacked",
    ),
    TermField(
        param="listed_in",
        # Mapped as a bare `keyword` with no `.lower` subfield (list ids are
        # lowercase by construction), so query the field itself. oxjob #1205
        custom_es_field="listed_in",
        docstring="External source lists the source appears on, by list id (e.g. cwts-core, doaj, doyens). Membership only, non-normative",
        documentation_link="https://help.openalex.org/data/sources/attributes/#listed_in",
    ),
    BooleanField(
        param="is_ojs",
    ),
    BooleanField(
        param=f"is_global_south",
        custom_es_field="country_code",
    ),
    BooleanField(
        param="is_high_oa_rate",
        docstring="The source has a high Open Access rate",
    ),
    BooleanField(
        param="is_in_jstage",
        docstring="The source is in J-STAGE, the Japan Science and Technology Information Aggregation Service",
        filter_refusal=JSTAGE_REFUSAL,
    ),
    DateField(
        param="from_created_date",
        custom_es_field="created_date",
    ),
    DateField(
        param="to_created_date",
        custom_es_field="created_date",
    ),
    DateTimeField(
        param="from_updated_date",
        custom_es_field="updated_date",
    ),
    DateTimeField(
        param="to_updated_date",
        custom_es_field="updated_date",
    ),
    OpenAlexIDField(
        param="concept.id",
        custom_es_field="x_concepts.id",
        docstring=DOCSTRINGS["concept"],
        documentation_link=DOCUMENTATION_LINKS["concept"],
        alternate_names=ALTERNATE_NAMES.get("concept", None),
        alternate_of="x_concepts.id",
    ),
    OpenAlexIDField(
        param="concepts.id",
        custom_es_field="x_concepts.id",
        docstring=DOCSTRINGS["concept"],
        documentation_link=DOCUMENTATION_LINKS["concept"],
        alternate_names=ALTERNATE_NAMES.get("concept", None),
        alternate_of="x_concepts.id",
    ),
    OpenAlexIDField(param="host_organization", entity_type="publishers"),
    OpenAlexIDField(
        param="host_organization.id", custom_es_field="host_organization.lower"
    ),
    OpenAlexIDField(param="host_organization_lineage"),
    OpenAlexIDField(
        param="ids.openalex",
        docstring=DOCSTRINGS["openalex"],
        documentation_link=DOCUMENTATION_LINKS["openalex"],
        alternate_names=ALTERNATE_NAMES.get("openalex", None),
    ),
    OpenAlexIDField(
        param="openalex",
        custom_es_field="ids.openalex.lower",
        docstring=DOCSTRINGS["openalex"],
        documentation_link=DOCUMENTATION_LINKS["openalex"],
        alternate_names=ALTERNATE_NAMES.get("openalex", None),
        alternate_of="ids.openalex",
    ),
    OpenAlexIDField(
        param="openalex_id",
        alias="ids.openalex",
        docstring=DOCSTRINGS["openalex"],
        documentation_link=DOCUMENTATION_LINKS["openalex"],
        alternate_names=ALTERNATE_NAMES.get("openalex", None),
        alternate_of="ids.openalex",
        sort_field="ids.openalex",
    ),
    OpenAlexIDField(
        param="x_concepts.id",
        docstring=DOCSTRINGS["concept"],
        documentation_link=DOCUMENTATION_LINKS["concept"],
        alternate_names=ALTERNATE_NAMES.get("concept", None),
    ),
    RangeField(param="apc_usd"),
    RangeField(param="apc_prices.price"),
    RangeField(param="cited_by_count"),
    RangeField(param="is_in_doaj_since_year"),
    RangeField(param="is_high_oa_rate_since_year"),
    RangeField(param="is_in_jstage_since_year", filter_refusal=JSTAGE_REFUSAL),
    RangeField(param="last_publication_year"),
    RangeField(param="first_publication_year"),
    RangeField(param="oa_flip_year"),
    RangeField(param="summary_stats.2yr_mean_citedness"),
    RangeField(param="summary_stats.h_index"),
    RangeField(param="summary_stats.i10_index"),
    RangeField(param="works_count"),
    SearchField(param="text.search", index="sources"),
    SearchField(param="default.search", index="sources", alternate_of="text.search"),
    SearchField(
        param="display_name.search",
        index="sources",
        docstring="Free text search among sources' names",
        documentation_link="https://developers.openalex.org/guides/searching",
    ),
    # oxjob #2398: select sources by who runs them ("every source hosted by a university").
    # The host is a publisher or, for a repository, an institution; host_organization_name
    # holds either, so one field covers both. Its `.autocomplete` subfield is the analyzed
    # (search_as_you_type) copy; the bare field is a whole-string keyword.
    SearchField(
        param="host_organization_name.search",
        custom_es_field="host_organization_name.autocomplete",
        docstring="Free text search among the names of sources' host organizations: "
        "the publisher, or the institution behind a repository",
        documentation_link="https://developers.openalex.org/guides/searching",
    ),
    TermField(
        param="apc_prices.currency",
    ),
    TermField(
        param=f"continent",
        custom_es_field="country_code",
    ),
    TermField(param="country_code"),
    TermField(param="display_name", custom_es_field="display_name.keyword"),
    TermField(param="ids.mag", custom_es_field="ids.mag"),
    TermField(
        param="ids.nlm",
        custom_es_field="ids.nlm",  # oxjob #2853
        docstring="The journal's NLM ID, the id PubMed and NLM's catalog give it (The Lancet: 2985213R). A journal that changed its title can carry more than one",
        documentation_link="https://help.openalex.org/data/sources/attributes/#ids",
    ),
    BooleanField(param="is_preprint_repository"),
    TermField(param="issn"),
    TermField(param="issn_l", custom_es_field="issn_l"),
    TermField(param="topics.id"),
    TermField(param="topics.domain.id", custom_es_field="topics.domain.id"),
    TermField(param="topics.field.id", custom_es_field="topics.field.id"),
    TermField(param="topics.subfield.id", custom_es_field="topics.subfield.id"),  # oxjob #1526
    TermField(param="topic_share.id", custom_es_field="topic_share.id.keyword"),
    TermField(
        param="type",
        # #394: collectible as a `source-types` collection. Bare `type` is
        # polysemous across endpoints, so entity_type is set directly here
        # rather than via the global ENTITY_ID_PARAM_TYPES dict.
        entity_type="source-types",
        docstring=DOCSTRINGS["type"],
        documentation_link=DOCUMENTATION_LINKS["type"],
        alternate_names=ALTERNATE_NAMES.get("source.type", None),
    ),
    CollectionField(entity_type="sources"),
    # oxjob #1526: the publisher's country, looked up in the publishers index (filter only).
    JoinField(param="host_organization.country_code", target_entity="publishers", target_param="country_codes",
              local_field="host_organization_lineage", like=TermField, entity_type="countries",
              docstring="The country of the source's publisher (including parent publishers)"),
]

# Cross-type collection filter (#266): annotate fields with unambiguous entity-ID
# semantics. The canonical id-shaped params on /sources resolve to sources.
annotate_entity_types(fields)
for f in fields:
    if f.param in ("id", "ids.openalex", "openalex", "openalex_id") and f.entity_type is None:
        f.entity_type = "sources"

fields_dict = {f.param: f for f in fields}
