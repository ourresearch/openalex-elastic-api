from core.fields import (
    BooleanField,
    DateField,
    DateTimeField,
    CollectionField,
    OpenAlexIDField,
    RangeField,
    SearchField,
    TermField,
    annotate_entity_types,
)
from core.alternate_names import ALTERNATE_NAMES

# shared docstrings for when multiple fields share the same docstring (such as aliases)
DOCSTRINGS = {
    "is_global_south": "The institution is located in the Global South. The Global South is a term used to identify regions within Latin America, Asia, Africa, and Oceania.",
    "openalex": "The OpenAlex ID for the institution",
    "concept": "Concepts that the institution's works tend to be about",
    "type": """The institution's type. For example, universities are type "Education," and hospitals are type "Healthcare".""",
}

# shared documentation_links for when multiple fields share the same link (such as aliases)
DOCUMENTATION_LINKS = {
    "is_global_south": "https://developers.openalex.org/api-reference/countries",
    "openalex": "https://developers.openalex.org/guides/get",
    "concept": "https://developers.openalex.org/api-reference/concepts",
    "type": "https://developers.openalex.org/api-reference/institutions",
}


# The institutions index has no x_concepts; every concept filter answered a silent 0 (oxjob #1901).
CONCEPTS_REFUSAL = ("institutions no longer carry concepts. Concepts are deprecated; filter institutions by "
                    "topics.id (e.g. topics.id:T10017) or topic_share.id.")

fields = [
    BooleanField(
        param=f"is_global_south",
        custom_es_field="country_code",
        docstring=DOCSTRINGS["is_global_south"],
        documentation_link=DOCUMENTATION_LINKS["is_global_south"],
        alternate_names=ALTERNATE_NAMES.get("is_global_south", None),
    ),
    BooleanField(param="is_super_system"),
    BooleanField(param="has_ror", custom_es_field="ids.ror"),
    DateField(
        param="from_created_date",
        custom_es_field="created_date",
    ),
    DateTimeField(
        param="from_updated_date",
        custom_es_field="updated_date",
    ),
    DateField(
        param="to_created_date",
        custom_es_field="created_date",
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
        filter_refusal=CONCEPTS_REFUSAL,
    ),
    OpenAlexIDField(
        param="concepts.id",
        custom_es_field="x_concepts.id",
        docstring=DOCSTRINGS["concept"],
        documentation_link=DOCUMENTATION_LINKS["concept"],
        alternate_names=ALTERNATE_NAMES.get("concept", None),
        alternate_of="x_concepts.id",
        filter_refusal=CONCEPTS_REFUSAL,
    ),
    OpenAlexIDField(
        param="id",
        custom_es_field="ids.openalex",
        alternate_of="ids.openalex",
    ),
    OpenAlexIDField(
        param="ids.openalex",
        custom_es_field="ids.openalex.lower",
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
    OpenAlexIDField(param="roles.id"),
    OpenAlexIDField(param="lineage", custom_es_field="lineage"),
    OpenAlexIDField(
        param="repositories.host_organization",
        custom_es_field="repositories.host_organization",
    ),
    OpenAlexIDField(
        param="repositories.host_organization_lineage",
        alias="repositories.host_organization_lineage",
    ),
    OpenAlexIDField(param="repositories.id", custom_es_field="repositories.id"),
    OpenAlexIDField(
        param="x_concepts.id",
        docstring=DOCSTRINGS["concept"],
        documentation_link=DOCUMENTATION_LINKS["concept"],
        alternate_names=ALTERNATE_NAMES.get("concept", None),
        filter_refusal=CONCEPTS_REFUSAL,
    ),
    RangeField(param="summary_stats.2yr_mean_citedness"),
    RangeField(param="cited_by_count"),
    RangeField(param="summary_stats.h_index"),
    RangeField(param="summary_stats.i10_index"),
    RangeField(param="works_count"),
    RangeField(param="works_count_with_children"),
    RangeField(param="works_count_with_children_and_predecessors"),
    RangeField(param="awards_count", docstring="How many awards name the institution as the institution awarded"),
    SearchField(param="text.search", index="institutions"),
    SearchField(param="default.search", index="institutions", alternate_of="text.search"),
    SearchField(
        param="display_name.search",
        index="institutions",
        docstring="Free text search among institutions' names",
        documentation_link="https://developers.openalex.org/guides/searching",
    ),
    TermField(
        param="country_code",
        docstring="The country where the institution is located",
        documentation_link="https://developers.openalex.org/api-reference/institutions",
        alternate_names=ALTERNATE_NAMES.get("country", None),
    ),
    TermField(
        param=f"continent",
        custom_es_field="country_code",
        docstring="The continent where the institution is located",
        documentation_link="https://developers.openalex.org/api-reference/continents",
        alternate_names=ALTERNATE_NAMES.get("continent", None),
    ),
    TermField(param="display_name", custom_es_field="display_name.keyword"),
    TermField(param="ror", alias="ror"),
    TermField(param="topics.id"),
    # oxjob #1526: subfield, field and domain of the institution's topics, as on sources and authors.
    TermField(param="topics.subfield.id", custom_es_field="topics.subfield.id"),
    TermField(param="topics.field.id", custom_es_field="topics.field.id"),
    TermField(param="topics.domain.id", custom_es_field="topics.domain.id"),
    # oxjob #1526: GeoNames region (state, province) and city; bare keyword in institutions-v8.
    TermField(param="geo.region", custom_es_field="geo.region"),
    TermField(param="geo.city", custom_es_field="geo.city"),
    TermField(param="topic_share.id", custom_es_field="topic_share.id.keyword"),
    TermField(
        param="status",
        custom_es_field="status.keyword",
        docstring="The institution's status: active, inactive, or withdrawn",
        documentation_link="https://developers.openalex.org/api-reference/institutions",
    ),
    TermField(
        param="type",
        # #394: collectible as an `institution-types` collection. Bare `type` is
        # polysemous across endpoints, so entity_type is set directly here
        # rather than via the global ENTITY_ID_PARAM_TYPES dict.
        entity_type="institution-types",
        docstring=DOCSTRINGS["type"],
        documentation_link=DOCUMENTATION_LINKS["type"],
        alternate_names=ALTERNATE_NAMES.get("institution.type", None),
    ),
    CollectionField(entity_type="institutions"),
]

# Cross-type collection filter (#266): annotate fields with unambiguous entity-ID
# semantics. The canonical id-shaped params on /institutions resolve to institutions.
annotate_entity_types(fields)
for f in fields:
    if f.param in ("id", "ids.openalex", "openalex", "openalex_id") and f.entity_type is None:
        f.entity_type = "institutions"

fields_dict = {f.param: f for f in fields}
