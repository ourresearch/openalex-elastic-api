from marshmallow import INCLUDE, Schema, fields, post_dump

from core.schemas import (
    CountsByYearSchema,
    EmptyWhenMissing,
    FalseWhenMissing,
    GroupBySchema,
    GroupBysSchema,
    MetaSchema,
    SummaryStatsSchema,
    TopicSchema,
    XConceptsSchema,
    hide_relevance,
    relevance_score,
)


class IDsSchema(Schema):
    openalex = fields.Str()
    orcid = fields.Str()
    observed_orcids = fields.List(fields.Str())
    # oxjob #2437: an organization author's ROR ID (Jason, 19 Dec 2026: in ids, never a field on seats); left out when null
    ror = fields.Str()
    mag = fields.Str()
    twitter = fields.Str()
    wikipedia = fields.Str()
    scopus = fields.Str()

    @post_dump
    def drop_null_ror(self, data, many, **kwargs):
        if data.get("ror") is None:
            data.pop("ror", None)
        return data

    class Meta:
        ordered = True
        unknown = INCLUDE


class InstitutionSchema(Schema):
    id = fields.Str()
    ror = fields.Str()
    display_name = fields.Str()
    country_code = fields.Str()
    type = fields.Str()
    lineage = fields.List(fields.Str())

    class Meta:
        ordered = True
        unknown = INCLUDE

class ParsedLongestNameSchema(Schema):
    first =fields.Str()
    middle =fields.Str()
    last = fields.Str()
    suffix = fields.Str()
    nickname = fields.Str()

    class Meta:
        ordered = True
        unknown = INCLUDE



class AffiliationSchema(Schema):
    institution = fields.Nested(InstitutionSchema)
    years = fields.List(fields.Int())

    class Meta:
        ordered = True


class AuthorsSchema(Schema):
    id = fields.Str()
    orcid = fields.Str()
    observed_orcids = fields.List(fields.Str())
    display_name = fields.Str()
    # oxjob #2437: human, organization or software-agent; null when not stated (most authors), and until the
    # authors re-sync brings the field to the doc
    type = fields.Str(dump_default=None)
    # oxjob #2680: the profile has an approved claim; a yes/no only, never who or when. false when the doc has no
    # value (walden writes it as profiles re-stamp; every claimed profile re-stamped the night it shipped)
    is_claimed = FalseWhenMissing()
    raw_author_names = fields.List(fields.Str())
    full_name = fields.Str()
    relevance_score = fields.Method("get_relevance_score")
    works_count = fields.Int()
    cited_by_count = fields.Int()
    summary_stats = fields.Nested(SummaryStatsSchema, dump_default=None)
    ids = fields.Nested(IDsSchema)
    affiliations = fields.List(fields.Nested(AffiliationSchema))
    last_known_institutions = fields.List(fields.Nested(InstitutionSchema))
    # oxjob #4071: where the author works now, set by them or a curator, never inferred. [] when nobody has set it, and when
    # the doc has no key (walden writes it as profiles re-stamp; every profile that has one re-stamps the night it is set)
    current_institutions = EmptyWhenMissing(InstitutionSchema)
    topics = fields.List(fields.Nested(TopicSchema))
    topic_share = fields.List(fields.Nested(TopicSchema))
    x_concepts = fields.List(fields.Nested(XConceptsSchema))
    counts_by_year = fields.List(fields.Nested(CountsByYearSchema))
    display_name_alternatives = fields.List(fields.Str())
    block_key = fields.Str()
    works_api_url = fields.Str()
    # Grants on the profile (oxjob #1847): how many awards name this author on an investigator slot, and the awards query
    # that lists them, the same pattern as works_count / works_api_url.
    awards_count = fields.Int(dump_default=0)
    awards_api_url = fields.Str()
    updated_date = fields.Str()
    created_date = fields.Str(dump_default=None)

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
    results = fields.Nested(AuthorsSchema, many=True)
    group_by = fields.Nested(GroupBySchema, many=True)
    group_bys = fields.Nested(GroupBysSchema, many=True)

    class Meta:
        ordered = True
