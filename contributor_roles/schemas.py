from marshmallow import Schema, fields, post_dump
from marshmallow.utils import get_value

import settings
from clinical_trials.vocabularies import trials_count
from core.schemas import (
    GroupBySchema,
    GroupBysSchema,
    MetaSchema,
    hide_relevance,
    relevance_score,
)
from relationships.schemas import StandardTermSchema


class IdsSchema(Schema):
    openalex = fields.Str()
    credit = fields.Str()

    class Meta:
        ordered = True


class RoleStandardTermSchema(StandardTermSchema):
    """A role's standard term. `match` (clinical trials contract v3, oxjob #3262): the SKOS mapping level, as on a link
    type's. Left out, not null, until walden fills it on every role (oxjob #3261, with the investigator roles)."""

    match = fields.Str()


class ContributorRolesSchema(Schema):
    """One of the 21 contributor roles (oxjob #2075, #2512; the five investigator roles of clinical trials, #3262): CRediT's 14, plus `editor` (Crossref's: the person
    edited the work; not CRediT's writing-review-editing, which is commenting on a draft) and `translator` (the
    person translated the work). `ids.credit` is the CRediT identity, null for editor and translator.
    `standard_terms` gives the same role in other vocabularies (Crossref, DataCite, JATS, MARC, CSL,
    schema.org...), shaped as on /link-types. `clinical_trials_count` = trials
    with at least one investigator in the role. `works_count` = works where at least one person carries the role. No works_api_url: there is no works filter on a role alone."""

    id = fields.Str()
    display_name = fields.Str()
    description = fields.Str()
    standard_terms = fields.List(fields.Nested(
        RoleStandardTermSchema if settings.CLINICAL_TRIALS_PUBLIC else StandardTermSchema))
    ids = fields.Nested(IdsSchema)
    relevance_score = fields.Method("get_relevance_score")
    works_count = fields.Int()
    if settings.CLINICAL_TRIALS_PUBLIC:   # hidden, roles answer as before trials and never ask their index
        clinical_trials_count = fields.Function(lambda role: trials_count("contributor-roles", get_value(role, "id", None)))
    cited_by_count = fields.Int()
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
    results = fields.Nested(ContributorRolesSchema, many=True)
    group_by = fields.Nested(GroupBySchema, many=True)
    group_bys = fields.Nested(GroupBysSchema, many=True)

    class Meta:
        ordered = True
