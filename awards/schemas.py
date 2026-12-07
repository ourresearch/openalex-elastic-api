from marshmallow import INCLUDE, Schema, fields, post_dump


from core.schemas import (
    DoiUrl,
    GroupBySchema,
    GroupBysSchema,
    MetaSchema,
    TopicSchema,
    hide_relevance,
    relevance_score,
)
from works.schemas import KeywordsSchema, SDGSchema

class AffiliationIdSchema(Schema):
    id = fields.Str()
    type = fields.Str()
    asserted_by = fields.Str()

    class Meta:
        ordered = True
        unknown = INCLUDE


class AffiliationSchema(Schema):
    name = fields.Str()
    country = fields.Str(default=None)
    ids = fields.List(fields.Nested(AffiliationIdSchema), default=None)

    class Meta:
        ordered = True
        unknown = INCLUDE


class InstitutionAwardedSchema(Schema):
    id = fields.Str()
    display_name = fields.Str()
    ror = fields.Str(default=None)
    country_code = fields.Str(default=None)
    type = fields.Str(default=None)
    lineage = fields.List(fields.Str(), default=None)

    class Meta:
        ordered = True
        unknown = INCLUDE


class InvestigatorAuthorSchema(Schema):
    """works' authorships[].author fields {id, display_name, orcid}, with orcid null when the profile has none, as works serve it
    (the Nightly's to_json drops NULLs, so the default restores the key)."""
    id = fields.Str()
    display_name = fields.Str(default=None)
    orcid = fields.Str(default=None)

    class Meta:
        ordered = True
        unknown = INCLUDE


class InvestigatorSchema(Schema):
    given_name = fields.Str(default=None)
    family_name = fields.Str(default=None)
    orcid = fields.Str(default=None)
    role_start = fields.Str(default=None)
    affiliation = fields.Nested(AffiliationSchema, default=None)
    # The OpenAlex author this person is (oxjob #1847, grants on author profiles), like authorships[].author on works.
    # Set only for links that pass the checks (for now: the grant's ORCID, or the only same-name author on the grant's own
    # papers); null otherwise, and null with the names on grants whose funder hides people after the grant ends.
    author = fields.Nested(InvestigatorAuthorSchema, default=None)
    # The institutions this person's affiliation matched (as authorships[].institutions on works; Casey 11-09). [] until Nightly
    # Grants fills it; `affiliation` stays the raw value, like works' raw_affiliation_strings.
    institutions = fields.Nested(InstitutionAwardedSchema, many=True, default=[])   # institution_awarded's shape and null defaults

    class Meta:
        ordered = True
        unknown = INCLUDE


class FunderSchema(Schema):
    id = fields.Str()
    display_name = fields.Str()
    ror = fields.Str(attribute="ror_id")  # the index stores it as `ror_id` (oxjob #2373)
    doi = DoiUrl()

    class Meta:
        ordered = True
        unknown = INCLUDE


class RelatedAwardFunderSchema(Schema):
    id = fields.Str(allow_none=True)
    display_name = fields.Str(allow_none=True)


class RelatedAwardSchema(Schema):
    id = fields.Str()
    display_name = fields.Str(allow_none=True)
    funder = fields.Nested(RelatedAwardFunderSchema)
    relationship = fields.Str()
    asserted_by = fields.Str()


class RecipientOrganisationSchema(Schema):
    id = fields.Str(allow_none=True)
    display_name = fields.Str()
    ror = fields.Str(allow_none=True)
    country_code = fields.Str(allow_none=True)
    roles = fields.List(fields.Str())
    share = fields.Float(allow_none=True)
    basis = fields.Str()
    asserted_by = fields.Str()

    class Meta:
        ordered = True


class RecipientCountrySchema(Schema):
    country_code = fields.Str()
    share = fields.Float(allow_none=True)
    amount_usd = fields.Float(allow_none=True)
    basis = fields.Str(allow_none=True)

    class Meta:
        ordered = True


class RecipientRegionSchema(Schema):
    code = fields.Str()
    vocabulary = fields.Str(allow_none=True)
    display_name = fields.Str(allow_none=True)
    share = fields.Float(allow_none=True)

    class Meta:
        ordered = True


class ResearchScopeSchema(Schema):
    is_research = fields.Bool(allow_none=True)
    basis = fields.Str(allow_none=True)
    tier = fields.Int(allow_none=True)

    class Meta:
        ordered = True


class AmountByYearSchema(Schema):
    """One funded year of an award (oxjob #2326 decision 6), as works' counts_by_year: the funder's fiscal year, that year's
    amount in `currency` (null where the funder published none) and that year's own award number. Nightly Grants serves
    nulls; the defaults keep every key in a document that predates the field."""
    year = fields.Int(default=None)
    amount = fields.Float(default=None)
    currency = fields.Str(default=None)
    funder_award_id = fields.Str(default=None)

    class Meta:
        ordered = True


class ProposalSchema(Schema):
    """Where the proposal that won the award can be read (oxjob #2933): one entry of walden Nightly Grants' reviewed crosswalk.
    url is the document; work_id its OpenAlex work when it has a DOI, else null; source is ogrants, datacite_proposal or curated;
    asserted_by is reviewer or curator."""
    url = fields.Str(default=None)
    work_id = fields.Str(default=None)
    source = fields.Str(default=None)
    asserted_by = fields.Str(default=None)

    class Meta:
        ordered = True


# An NIH project's old year-specific numbers (oxjob #2326, IAMHRF ask 3): walden Nightly Grants' alternate_funder_award_ids. The
# name is this constant only (the schema declares it through the class namespace, and the funder_award_id filter reads it), so a
# rename is this one line plus a re-render of docs/properties-snapshot.json and docs/index-fields.json.
ALTERNATE_AWARD_IDS = "alternate_funder_award_ids"


class AwardsSchema(Schema):
    id = fields.Str()
    display_name = fields.Str(default=None)
    description = fields.Str(default=None)
    funder_award_id = fields.Str(default=None)
    # every other number the award is known by: an NIH project's year numbers (5R01DE022069-03 on R01DE022069), and the numbers
    # of duplicate records merged into a funder's own record (251112 on rcn-foriss-251112); [] for every other award.
    # The funder_award_id filter matches these too.
    alternate_funder_award_ids = fields.List(fields.Str(), dump_default=list)   # = ALTERNATE_AWARD_IDS (a test holds them equal)
    funder = fields.Nested(FunderSchema)
    
    # Funded outputs
    funded_outputs = fields.List(fields.Str(), default=None)
    funded_outputs_count = fields.Int(default=None)
    
    parent_awards = fields.List(fields.Nested(RelatedAwardSchema), dump_default=list)
    sub_awards = fields.List(fields.Nested(RelatedAwardSchema), dump_default=list)
    sub_awards_count = fields.Int(dump_default=0)

    # Funding information (flat structure as per actual document)
    amount = fields.Float(default=None)
    currency = fields.Str(default=None)
    # Funding-flows release (oxjob #1570): USD amount at the start-date rate, where the money lands, research flag.
    amount_usd = fields.Float(default=None)
    amount_usd_basis = fields.Str(default=None)
    # Amounts by year (oxjob #2326 decision 6): an NIH project's funded years, adding up to `amount` when it shows one; [] for every
    # other award, and until Nightly Grants re-sends the award.
    amounts_by_year = fields.List(fields.Nested(AmountByYearSchema), dump_default=list)
    recipients = fields.List(fields.Nested(RecipientOrganisationSchema), dump_default=list)
    recipient_countries = fields.List(fields.Nested(RecipientCountrySchema), dump_default=list)
    recipient_regions = fields.List(fields.Nested(RecipientRegionSchema), dump_default=list)
    research_scope = fields.Nested(ResearchScopeSchema, default=None)
    funding_type = fields.Str(default=None)
    funder_scheme = fields.Str(default=None)
    
    # Dates
    start_date = fields.Str(default=None)
    end_date = fields.Str(default=None)
    start_year = fields.Int(default=None)
    end_year = fields.Int(default=None)
    
    # URLs and identifiers
    landing_page_url = fields.Str(default=None)
    doi = DoiUrl(default=None)
    # Where the funded proposal can be read (oxjob #2933): ~150 awards, from a reviewed crosswalk; [] for every other award, and
    # until Nightly Grants re-sends the award. The has_proposal filter is true when the list is not empty.
    proposals = fields.List(fields.Nested(ProposalSchema), dump_default=list)

    provenance = fields.Str(default=None)
    
    # Investigator information
    lead_investigator = fields.Nested(InvestigatorSchema, default=None)
    co_lead_investigator = fields.Nested(InvestigatorSchema, default=None)
    investigators = fields.List(fields.Nested(InvestigatorSchema), default=None)

    works_api_url = fields.Str(default=None)

    # Topic classification (oxjob #123.1)
    primary_topic = fields.Nested(TopicSchema, default=None)
    topics = fields.Nested(TopicSchema, many=True, default=None)
    # Keywords and SDGs (oxjob #2125), as works have them; [] until Nightly Grants re-sends the award, and when it has none.
    keywords = fields.Nested(KeywordsSchema, many=True, dump_default=list)
    sustainable_development_goals = fields.Nested(SDGSchema, many=True, dump_default=list)

    # Institution(s) that received the award (oxjob #123.2)
    institution_awarded = fields.Nested(InstitutionAwardedSchema, many=True, default=None)

    updated_date = fields.Str(default=None)
    created_date = fields.Str(default=None)

    # Computed fields
    relevance_score = fields.Method("get_relevance_score")

    @post_dump
    def remove_relevance_score(self, data, many, **kwargs):
        return hide_relevance(data, self.context)

    @staticmethod
    def get_relevance_score(obj):
        return relevance_score(obj)

    class Meta:
        ordered = True


class MessageSchema(Schema):
    meta = fields.Nested(MetaSchema)
    results = fields.Nested(AwardsSchema, many=True)
    group_by = fields.Nested(GroupBySchema, many=True)
    group_bys = fields.Nested(GroupBysSchema, many=True)

    class Meta:
        ordered = True