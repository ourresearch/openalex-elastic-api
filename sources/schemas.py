from marshmallow import INCLUDE, Schema, fields, post_dump

from core.schemas import (
    APCByYearSchema,
    CountsByYearSchema,
    FalseWhenMissing,
    GroupBySchema,
    GroupBysSchema,
    MetaSchema,
    RoundedSummaryStatsSchema,
    TopicSchema,
    XConceptsSchema,
    hide_relevance,
    relevance_score,
)


class APCSchema(Schema):
    price = fields.Int()
    currency = fields.Str()

    class Meta:
        ordered = True


class IDsSchema(Schema):
    openalex = fields.Str()
    issn_l = fields.Str()
    issn = fields.List(fields.Str())
    crossref = fields.Str()
    mag = fields.Str()
    wikidata = fields.Str()
    nlm = fields.List(fields.Str())  # oxjob #2853: NLM journal ids, a renamed journal can hold more than one
    fatcat = fields.Str()
    datacite = fields.List(fields.Str())

    class Meta:
        ordered = True
        unknown = INCLUDE


class SocietiesSchema(Schema):
    url = fields.Str()
    organization = fields.Str()

    class Meta:
        ordered = True


class SourcesSchema(Schema):
    id = fields.Str()
    issn_l = fields.Str()
    issn = fields.List(fields.Str())
    display_name = fields.Str()
    host_organization = fields.Str()
    host_organization_name = fields.Str()
    host_organization_lineage = fields.List(fields.Str())
    relevance_score = fields.Method("get_relevance_score")
    works_count = fields.Int()
    oa_works_count = fields.Int()
    cited_by_count = fields.Int()
    summary_stats = fields.Nested(RoundedSummaryStatsSchema, dump_default=None)
    is_oa = fields.Bool()
    is_in_doaj = fields.Bool()
    is_in_doaj_since_year = fields.Int()
    is_high_oa_rate = fields.Bool()
    is_high_oa_rate_since_year = fields.Int()
    is_in_jstage = fields.Bool()
    is_in_jstage_since_year = fields.Int()
    is_in_scielo = fields.Bool()
    is_ojs = fields.Bool()
    is_preprint_repository = fields.Bool()
    is_indexed_in_scopus = fields.Bool()
    is_core = fields.Bool()
    is_suspected_hijacked = FalseWhenMissing()  # oxjob #2600
    listed_in = fields.List(fields.Str())
    oa_flip_year = fields.Int()
    first_publication_year = fields.Int()
    last_publication_year = fields.Int()
    ids = fields.Nested(IDsSchema)
    homepage_url = fields.Str()
    apc_prices = fields.List(fields.Nested(APCSchema))
    apc_usd = fields.Integer()
    apc_usd_by_year = fields.List(fields.Nested(APCByYearSchema))
    country = fields.Str()
    country_code = fields.Str()
    societies = fields.List(fields.Nested(SocietiesSchema))
    alternate_titles = fields.List(fields.Str())
    abbreviated_title = fields.Str()
    type = fields.Str()
    topics = fields.List(fields.Nested(TopicSchema))
    topic_share = fields.List(fields.Nested(TopicSchema))
    x_concepts = fields.List(fields.Nested(XConceptsSchema))
    counts_by_year = fields.List(fields.Nested(CountsByYearSchema))
    works_api_url = fields.Str()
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
    results = fields.Nested(SourcesSchema, many=True)
    group_by = fields.Nested(GroupBySchema, many=True)
    group_bys = fields.Nested(GroupBysSchema, many=True)

    class Meta:
        ordered = True
