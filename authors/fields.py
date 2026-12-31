from core.fields import (
    BooleanField,
    DateField,
    DateTimeField,
    CollectionField,
    OpenAlexIDField,
    OrcidField,
    RangeField,
    SearchField,
    TermField,
    annotate_entity_types,
    JoinField,
    ZeroWhenMissingRangeField,
)
from core.alternate_names import ALTERNATE_NAMES

# shared docstrings for when multiple fields share the same docstring (such as aliases)
DOCSTRINGS = {
    "openalex": "The OpenAlex ID for the author",
    "concept": "Concepts that the author tends to publish about",
}

# shared documentation_links for when multiple fields share the same link (such as aliases)
DOCUMENTATION_LINKS = {
    "openalex": "https://developers.openalex.org/guides/get",
    "concept": "https://developers.openalex.org/api-reference/concepts",
}

fields = [
    BooleanField(
        param="has_orcid",
        custom_es_field="ids.orcid",
        docstring="The author has an ORCID",
        documentation_link="https://developers.openalex.org/api-reference/authors",
        alternate_names=ALTERNATE_NAMES.get("orcid", None),
    ),
    BooleanField(
        param=f"last_known_institutions.is_global_south",
        custom_es_field="last_known_institutions.country_code",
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
    OpenAlexIDField(param="affiliations.institution.id"),
    OpenAlexIDField(param="affiliations.institution.lineage"),
    OpenAlexIDField(
        param="concept.id",
        custom_es_field="x_concepts.id",
        docstring=DOCSTRINGS["concept"],
        documentation_link=DOCUMENTATION_LINKS["concept"],
        alternate_names=ALTERNATE_NAMES.get("concept", None),
        alternate_of="x_concepts.id",
    ),
    OpenAlexIDField(
        param="id",
        custom_es_field="ids.openalex",
        alternate_of="ids.openalex",
    ),
    OpenAlexIDField(
        param="concepts.id",
        custom_es_field="x_concepts.id",
        docstring=DOCSTRINGS["concept"],
        documentation_link=DOCUMENTATION_LINKS["concept"],
        alternate_names=ALTERNATE_NAMES.get("concept", None),
        alternate_of="x_concepts.id",
    ),
    OpenAlexIDField(
        param="last_known_institutions.id",
        docstring="The institution to which the author most recently claimed affiliation",
        documentation_link="https://developers.openalex.org/api-reference/authors",
    ),
    OpenAlexIDField(
        param="last_known_institutions.lineage",
        custom_es_field="last_known_institutions.lineage",
    ),
    # oxjob #4071: set by the author or a curator, never read off papers (that is last_known_institutions)
    OpenAlexIDField(
        param="current_institutions.id",
        docstring="Where the author works now, as they or a curator set it. Empty on most authors: we never fill it in",
        documentation_link="https://help.openalex.org/data/authors/",
    ),
    OpenAlexIDField(
        param="current_institutions.lineage",
        custom_es_field="current_institutions.lineage",
        docstring="Where the author works now, as they or a curator set it, or an institution above it",
        documentation_link="https://help.openalex.org/data/authors/",
    ),
    OpenAlexIDField(
        # Un-mangle artifact (Zendesk 22523 / oxjob #593): from 2026-01-15 to
        # 2026-07-15 an openalex-gui router rewrite corrupted authors URLs by bare
        # substring replacement, turning the Institution chip's
        # `last_known_institutions.id` into this never-valid key, and users
        # bookmarked/shared/scripted the result. Accept it forever, but never
        # advertise it (`unlisted` drops it from the public /properties catalog,
        # the is_xpac soft-retire mechanism, #498). Since oxjob #594 the Institution
        # chip means the institution with its labs and institutes, which is also
        # what the key says and what ticket 22523 expected, so it is an alias of
        # `last_known_institutions.lineage` (was `.id`, the #593 stopgap).
        param="last_known_authorships.institutions.lineage",
        custom_es_field="last_known_institutions.lineage",
        alias="last_known_institutions.lineage",
        alternate_of="last_known_institutions.lineage",
        unlisted=True,
        sort_field="last_known_institutions.lineage",
    ),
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
    RangeField(param="summary_stats.2yr_mean_citedness"),
    RangeField(param="cited_by_count"),
    RangeField(param="summary_stats.h_index"),
    RangeField(param="summary_stats.i10_index"),
    RangeField(param="works_count"),
    # stored only on authors an award names (23.7M authors served 0 had none, so awards_count:0 missed them; oxjob #3042)
    ZeroWhenMissingRangeField(param="awards_count", docstring="How many awards name the author as an investigator (oxjob #1847)"),
    SearchField(param="text.search", index="authors"),
    SearchField(param="default.search", index="authors", alternate_of="text.search"),
    SearchField(
        param="display_name.search",
        unique_id="author_search",
        docstring="Free text search among authors' names",
        documentation_link="https://developers.openalex.org/guides/searching",
    ),
    TermField(param="affiliations.institution.country_code"),
    TermField(param="affiliations.institution.ror"),
    TermField(param="affiliations.institution.type"),
    TermField(param="block_key"),
    TermField(param="display_name", custom_es_field="display_name.keyword"),
    TermField(
        param="last_known_institutions.country_code",
        docstring="The country of the author's last known institution",
        documentation_link="https://developers.openalex.org/api-reference/authors",
        alternate_names=ALTERNATE_NAMES.get("country", None),
    ),
    TermField(
        param="last_known_institutions.continent",
        custom_es_field="last_known_institutions.country_code",
        docstring="The continent of the author's last known institution",
        documentation_link="https://developers.openalex.org/api-reference/authors",
        alternate_names=ALTERNATE_NAMES.get("continent", None),
    ),
    TermField(param="last_known_institutions.ror"),
    TermField(param="current_institutions.ror"),
    TermField(
        param="last_known_institutions.type",
        docstring="""The type of the author's last known institution. For example, universities are type "Education," and hospitals are type "Healthcare".""",
        documentation_link="https://developers.openalex.org/api-reference/institutions",
        alternate_names=ALTERNATE_NAMES.get("institution.type", None),
    ),
        TermField(
        param="last_known_institutions.type",
        docstring="""The type of the author's last known institution. For example, universities are type "Education," and hospitals are type "Healthcare".""",
        documentation_link="https://developers.openalex.org/api-reference/institutions",
        alternate_names=ALTERNATE_NAMES.get("institution.type", None),
    ),
    TermField(
        # oxjob #2437: bare `type` is polysemous across endpoints, so entity_type is set here (as on
        # institutions and sources), not via core.fields.ENTITY_ID_PARAM_TYPES
        param="type",
        entity_type="author-types",
        docstring="What kind of agent the author is: human, organization or software-agent (an AI agent or "
                  "other bot). Null means not stated, which is most authors",
        documentation_link="https://help.openalex.org/data/author-types/",
        alternate_names=ALTERNATE_NAMES.get("author_type", None),
    ),
    BooleanField(
        # oxjob #2680: the profile has an approved claim (its owner signed in and was verified); a yes/no only.
        # walden writes is_claimed when a profile re-stamps, and claimed profiles all re-stamp the first night,
        # so an author doc without the field is unclaimed: false = NOT true.
        param="is_claimed",
        absent_means_false=True,
        docstring="The profile has been claimed by the person it describes, who signed in to OpenAlex and was "
                  "verified as its owner. Says nothing about who claimed it or when",
        documentation_link="https://help.openalex.org/data/authors/#is_claimed",
    ),
    TermField(param="parsed_longest_name.first"),
    TermField(param="parsed_longest_name.middle"),
    TermField(param="parsed_longest_name.last"),
    TermField(param="parsed_longest_name.suffix"),
    OrcidField(
        param="orcid",
        alias="ids.orcid",
        docstring="The author's ORCID. Matches the primary orcid or any entry of observed_orcids (there is no separate observed_orcids filter; the field stays in the response)",
    ),
    # oxjob #2437: an organization author by its ROR ID (ids.ror, Jason 19 Dec 2026), as funders and publishers have it
    TermField(param="ids.ror", custom_es_field="ids.ror.lower",
              docstring="An organization author's ROR ID, when the source gives one (null on people and most organizations)"),
    TermField(param="ror", custom_es_field="ids.ror.lower", alternate_of="ids.ror"),
    TermField(param="scopus", alias="ids.scopus.keyword",
              filter_refusal="authors carry no Scopus IDs. Find an author by orcid:, by display_name.search:, "
                             "or with search=."),
    TermField(param="topics.id", custom_es_field="topics.id"),
    # oxjob #1526: the author's top topics carry their subfield, field and domain (bare keyword in authors-v19).
    TermField(param="topics.subfield.id", custom_es_field="topics.subfield.id"),
    TermField(param="topics.field.id", custom_es_field="topics.field.id"),
    TermField(param="topics.domain.id", custom_es_field="topics.domain.id"),
    TermField(param="topic_share.id", custom_es_field="topic_share.id", sort_field="topic_share.id"),  # a keyword; no .keyword copy (oxjob #1901)
    CollectionField(entity_type="authors"),
    # oxjob #1526: region and city of the last known institution, looked up in the institutions index (filter only).
    JoinField(param="last_known_institutions.geo.region", target_entity="institutions", target_param="geo.region",
              local_field="last_known_institutions.id", like=TermField,
              docstring="The region (state, province) of the author's last known institution"),
    JoinField(param="last_known_institutions.geo.city", target_entity="institutions", target_param="geo.city",
              local_field="last_known_institutions.id", like=TermField,
              docstring="The city of the author's last known institution"),
]

# Cross-type collection filter (#266): annotate fields with unambiguous entity-ID
# semantics. The canonical id-shaped params on /authors resolve to authors.
annotate_entity_types(fields)
for f in fields:
    if f.param in ("id", "ids.openalex", "openalex", "openalex_id") and f.entity_type is None:
        f.entity_type = "authors"

fields_dict = {f.param: f for f in fields}
