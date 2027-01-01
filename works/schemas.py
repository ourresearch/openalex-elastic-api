import json
import logging

from marshmallow import fields, INCLUDE, missing, Schema, post_dump, pre_dump
from marshmallow.utils import get_value

from core import open_fixes, release_gate
from core.schemas import (
    CountsByYearSchema,
    EmptyWhenMissing,
    FalseWhenMissing,
    GroupBySchema,
    GroupBysSchema,
    MetaSchema,
    TopicSchema,
    TopicHierarchySchema,
    hide_relevance,
    relevance_score,
)
from core.work_type_classes import is_traditional as type_is_traditional

logger = logging.getLogger(__name__)


# zd#22072: W3150055031's only location is a Microsoft-Academic-Graph-era
# landing page (id `mag:3150055031`) on a domain that has lapsed and now serves
# malicious/pornographic pop-ups. Until the location is removed from the
# Databricks source (so it stays gone after the next snapshot rebuild), scrub it
# from every serialized response and mark the work toll-access. Map of
# OpenAlex work id -> set of offending location ids to strip.
SCRUBBED_WORK_LOCATIONS = {
    "https://openalex.org/W3150055031": {"mag:3150055031"},
}


def _parse_abstract_inverted_index(abstract_inverted_index_str):
    """
    Parse abstract_inverted_index JSON string and handle malformed data gracefully.

    Args:
        abstract_inverted_index_str: JSON string containing the abstract inverted index

    Returns:
        Parsed JSON object, or None if parsing fails
    """
    if not abstract_inverted_index_str:
        return None

    try:
        parsed = json.loads(abstract_inverted_index_str)
        # Some records may have the data nested under "InvertedIndex" key
        return parsed.get("InvertedIndex", parsed)
    except json.JSONDecodeError as e:
        logger.warning(
            f"Failed to parse abstract_inverted_index JSON: {e}. "
            f"Data preview: {abstract_inverted_index_str[:100]}..."
        )
        return None


class AuthorSchema(Schema):
    id = fields.Str()
    display_name = fields.Str()
    # oxjob #2437: human, organization or software-agent; null when not stated (most authors), and until the works
    # re-sync brings the field to the doc
    type = fields.Str(dump_default=None)
    orcid = fields.Str()
    observed_orcids = fields.List(fields.Str())  # every ORCID observed on the resolved profile; element 0 == orcid (oxjob #1340)

    class Meta:
        ordered = True


class InstitutionsSchema(Schema):
    id = fields.Str()
    display_name = fields.Str()
    ror = fields.Str()
    country_code = fields.Str()
    type = fields.Str()
    lineage = fields.List(fields.Str())

    class Meta:
        ordered = True


class AffiliationsSchema(Schema):
    raw_affiliation_string = fields.Str()
    institution_ids = fields.List(fields.Str())

    class Meta:
        ordered = True


class ContributorRoleSchema(Schema):
    """A CRediT role the author played on the work (oxjob #2075)."""

    id = fields.Str()
    display_name = fields.Str()

    class Meta:
        ordered = True


class ActedOnBehalfOfSchema(Schema):
    """Who the author acted for on this work (oxjob #2437, W3C PROV actedOnBehalfOf): a human is an author id, an
    organization an institution id (one with a ROR id), and an organization without a ROR id its name alone (id null)."""

    id = fields.Str()
    display_name = fields.Str()

    class Meta:
        ordered = True


class AuthorshipsSchema(Schema):
    author_position = fields.Str()
    author = fields.Nested(AuthorSchema)
    # oxjob #2437: [] unless a source states the delegation explicitly. No source does yet, so it is [] everywhere;
    # absent or null in the doc also dumps []
    acted_on_behalf_of = fields.Nested(ActedOnBehalfOfSchema, many=True, dump_default=[])
    institutions = fields.Nested(InstitutionsSchema, many=True)
    countries = fields.List(fields.Str())
    is_corresponding = fields.Bool()
    # oxjob #2075: [] when the publisher tagged no role for this author, and until the works
    # re-sync brings the field to the doc (it is absent there, or null)
    contributor_roles = fields.Nested(ContributorRoleSchema, many=True, dump_default=[])
    raw_author_name = fields.Str()
    raw_affiliation_strings = fields.List(fields.Str())
    raw_orcid = fields.Str()
    affiliations = fields.Nested(AffiliationsSchema, many=True)

    @post_dump
    def contributor_roles_never_null(self, data, **kwargs):
        for key in ("contributor_roles", "acted_on_behalf_of"):
            if key in data and data[key] is None:
                data[key] = []
        return data

    class Meta:
        ordered = True


class BiblioSchema(Schema):
    volume = fields.Str()
    issue = fields.Str()
    first_page = fields.Str()
    last_page = fields.Str()

    class Meta:
        ordered = True


class ConceptsSchema(Schema):
    id = fields.Str()
    wikidata = fields.Str()
    display_name = fields.Str()
    level = fields.Int()
    score = fields.Float()

    class Meta:
        ordered = True


class CitationNormalizedPercentileSchema(Schema):
    value = fields.Float()
    is_in_top_1_percent = fields.Bool()
    is_in_top_10_percent = fields.Bool()

    class Meta:
        ordered = True

class HasContentSchema(Schema):
    pdf = fields.Bool()
    grobid_xml = fields.Bool()


class ContentUrlsSchema(Schema):
    pdf = fields.Str()
    grobid_xml = fields.Str()


class AwardsSchema(Schema):
    id = fields.Str()
    display_name = fields.Str()
    funder_award_id = fields.Str()
    funder_id = fields.Str()
    funder_display_name = fields.Str()
    doi = fields.Str()

    class Meta:
        ordered = True

class FundersSchema(Schema):
    id = fields.Str()
    display_name = fields.Str()
    ror = fields.Str()

    class Meta:
        ordered = True

class SourceSchema(Schema):
    id = fields.Str()
    display_name = fields.Str()
    issn_l = fields.Str()
    issn = fields.List(fields.Str())
    is_oa = fields.Bool()
    is_in_doaj = fields.Bool()
    is_indexed_in_scopus = fields.Bool()
    is_core = fields.Bool()
    is_suspected_hijacked = FalseWhenMissing()  # oxjob #2600: walden stores it only when true
    listed_in = fields.List(fields.Str())
    host_organization = fields.Str()
    host_organization_name = fields.Str()
    host_organization_lineage = fields.List(fields.Str())
    host_organization_lineage_names = fields.List(fields.Str())
    type = fields.Str()

    class Meta:
        ordered = True


class HostOrganizationSchma(Schema):
    """
    New schema for Walden, replace host_organization in locations.
    """
    id = fields.Str()
    display_name = fields.Str()

    class Meta:
        ordered = True


class SourcesLocationsSchema(Schema):
    """
    New schema for Walden, replaces locations.
    """
    url = fields.Str()
    content_type = fields.Str()


class SourcesSchema(Schema):
    """
    New schema for Walden, replaces locations.
    """
    native_id = fields.Str()
    id = fields.Str()
    display_name = fields.Str()
    locations = fields.Nested(SourcesLocationsSchema, many=True)
    issn_l = fields.Str()
    issns = fields.List(fields.Str())
    is_oa = fields.Bool()
    is_in_doaj = fields.Bool()
    is_core = fields.Bool()
    is_suspected_hijacked = FalseWhenMissing()  # oxjob #2600: walden stores it only when true
    listed_in = fields.List(fields.Str())
    host_organization = fields.Nested(HostOrganizationSchma)
    type = fields.Str()

    class Meta:
        ordered = True


class LocationSchema(Schema):
    id = fields.Method("get_id")
    doi = fields.Str()
    is_oa = fields.Bool()
    landing_page_url = fields.Str()
    pdf_url = fields.Str()
    source = fields.Nested(SourceSchema)
    license = fields.Str()
    license_id = fields.Str()
    version = fields.Str()
    is_accepted = fields.Bool()
    is_published = fields.Bool()
    raw_source_name = fields.Str()
    raw_type = fields.Str()

    def get_id(self, obj):
        native_id = getattr(obj, 'native_id', '')
        provenance = getattr(obj, 'provenance', '')

        if not native_id or not provenance:
            return None

        prefix_map = {
            'crossref': 'doi',
            'datacite': 'doi',
            # The other DOI registration agencies (oxjob #2955): /locations already serves these copies as
            # doi:<doi>, and a location curation names its copy by that id.
            'medra': 'doi',
            'kisti': 'doi',
            'op': 'doi',
            'airiti': 'doi',
            'pubmed': 'pmid',
            'mag': 'mag',
            'repo': 'pmh',
            'repo_backfill': 'pmh'
        }

        prefix = prefix_map.get(provenance)
        return f"{prefix}:{native_id}" if prefix else None

    @post_dump
    def remove_null_id(self, data, **kwargs):
        if data.get("id") is None:
            data.pop("id")
        return data

    @post_dump
    def fill_version_flags(self, data, **kwargs):
        """is_published / is_accepted are booleans read off `version` (help: Locations).
        A copy whose version is unknown is stored with is_published null inside
        `locations` but false as primary_location / best_oa_location, so the same copy
        disagreed with itself on 28% of works (oxjob #1870). Serve false in all three."""
        version = data.get("version")
        if data.get("is_published") is None:
            data["is_published"] = version == "publishedVersion"
        if data.get("is_accepted") is None:
            data["is_accepted"] = version in ("acceptedVersion", "publishedVersion")
        return data

    class Meta:
        ordered = True


class OpenAccessSchema(Schema):
    is_oa = fields.Bool()
    oa_status = fields.Str()
    oa_url = fields.Str()
    any_repository_has_fulltext = fields.Bool()

    class Meta:
        ordered = True
        unknown = INCLUDE


class IDsSchema(Schema):
    openalex = fields.Str()
    doi = fields.Str()
    mag = fields.Str()
    pmid = fields.Str()
    pmcid = fields.Str()
    arxiv = fields.Str()  # https://arxiv.org/abs/<id>, one per work (oxjob #2177)
    isbn = fields.List(fields.Str())  # a book's ISBN-13s; absent on every other work (oxjob #3090)

    class Meta:
        ordered = True
        unknown = INCLUDE


class MeshSchema(Schema):
    descriptor_ui = fields.Str()
    descriptor_name = fields.Str()
    qualifier_ui = fields.Str()
    qualifier_name = fields.Str()
    is_major_topic = fields.Boolean()

    class Meta:
        ordered = True


class APCSchema(Schema):
    value = fields.Integer()
    currency = fields.Str()
    value_usd = fields.Integer()
    provenance = fields.Str()

    class Meta:
        ordered = True


class SDGSchema(Schema):
    id = fields.String()
    display_name = fields.String()
    score = fields.Float()


class StudyDesignSchema(Schema):
    id = fields.String()
    display_name = fields.String()


def zero_when_missing(obj, name):
    """A count the index stores only where it isn't 0 (works child_works_count, oxjob #2065;
    reviewed_by_count, oxjob #2481): no stored value is 0."""
    return getattr(obj, name, None) or 0


class ParentWorkSchema(Schema):
    """A parent work, dehydrated, and how this work relates to it (oxjob #2065): its link type key (subwork,
    component or data-series; oxjob #2724). `relationship`, the old name of `link_type`, left the record on
    7 December 2026 (oxjob #2481); a doc indexed before then stores the key under it, so it is read from there when
    `link_type` is missing."""

    id = fields.String()
    display_name = fields.String()
    link_type = fields.Function(
        lambda parent: get_value(parent, "link_type", None) or get_value(parent, "relationship", None))

    class Meta:
        ordered = True


class PullNoticeWorkSchema(Schema):
    """A notice that retracted, withdrew or removed this work (oxjob #2264), dehydrated: the notice work's id and
    title, and the kind of notice as a /link-types key (retraction, withdrawal or removal). Shaped like a parent
    work."""

    id = fields.String()
    display_name = fields.String()
    link_type = fields.String()

    class Meta:
        ordered = True


class CitedClinicalTrialSchema(Schema):
    """A clinical trial the work cites (oxjob #3262, SCHEMA § 5.1), listed once: the trial's id (null while OpenAlex
    doesn't hold the trial), the registry numbers the link rests on, and whether the work reports the trial's results.
    No title: trial titles change, and the work would re-stamp each time."""

    id = fields.String(dump_default=None)
    registration_numbers = fields.Function(lambda link: list(get_value(link, "registration_numbers", None) or []))
    reports_results = fields.Boolean()

    class Meta:
        ordered = True


class CitedByPercentileYearSchema(Schema):
    min = fields.Integer()
    max = fields.Integer()

    class Meta:
        ordered = True


class KeywordsSchema(Schema):
    id = fields.String()
    display_name = fields.String()
    score = fields.Float()

    class Meta:
        ordered = True


class WorksSchema(Schema):
    id = fields.Str()
    doi = fields.Str()
    title = fields.Str()
    display_name = fields.Str()
    # oxjob #1610: the work's other titles (mostly the same title in a second language); always a
    # list: [] when the doc predates the field or holds null.
    alternate_titles = fields.Method("get_alternate_titles")
    relevance_score = fields.Method("get_relevance_score")
    # rerank=true (oxjob #1521): Jev's probability that the work is a relevant
    # result, on the reranked top 100 only.
    rerank_score = fields.Float()
    publication_year = fields.Int()
    publication_date = fields.Str()
    # oxjob #1709 (D19): day, month or year, how much of publication_date the record states; null when we can't tell
    # (and on a doc the backfill hasn't reached)
    publication_date_precision = fields.Str(dump_default=None)
    ids = fields.Nested(IDsSchema)
    language = fields.Str()
    primary_location = fields.Nested(LocationSchema)
    # oxjob #2065: parent and child works. The index stores `lineage` and `child_works_count` only on
    # works that have a parent or a child; every other work is its own lineage and has 0 children.
    # (`volume`, the chapter's book of oxjob #1554, is retired: it is one of the parent works.)
    parent_works = fields.Method("get_parent_works")
    lineage = fields.Method("get_lineage")
    child_works_count = fields.Method("get_child_works_count")
    # oxjob #2264: the notices that retracted, withdrew or removed this work, oldest first; [] when it has none (and on
    # a doc walden hasn't re-stamped since the field shipped)
    pull_notice_works = fields.Method("get_pull_notice_works")
    sources = fields.Nested(SourcesSchema, many=True)
    type = fields.Str()
    # oxjob #2064: from the type (core/work_type_classes.py), so every work has it with no reindex
    is_traditional = fields.Method("get_is_traditional")
    type_crossref = fields.Str()
    indexed_in = fields.List(fields.Str())
    open_access = fields.Nested(OpenAccessSchema)
    authorships = fields.Nested(AuthorshipsSchema, many=True)
    institution_assertions = fields.Nested(InstitutionsSchema, many=True)
    institutions = fields.Nested(InstitutionsSchema, many=True)
    countries_distinct_count = fields.Int()
    institutions_distinct_count = fields.Int()
    corresponding_author_ids = fields.List(fields.Str())
    corresponding_institution_ids = fields.List(fields.Str())
    apc_list = fields.Nested(APCSchema)
    apc_paid = fields.Nested(APCSchema)
    fwci = fields.Float()
    # oxjob #1043: computed, as Walden never wrote the old Logstash `authorships_truncated`, so the key had
    # vanished from every response while `select=is_authors_truncated` still accepted it.
    is_authors_truncated = fields.Method("get_is_authors_truncated")
    has_fulltext = fields.Bool()
    fulltext_origin = fields.Str()
    cited_by_count = fields.Int()
    # oxjob #2481: the works that review this one. Stored only on works that have a review link, like
    # child_works_count, so every other work serves 0.
    reviewed_by_count = fields.Method("get_reviewed_by_count")
    # oxjob #3262: how many clinical trials' registry records cite this work; 0 when not stored (gated: __init__)
    cited_by_clinical_trial_count = fields.Method("get_cited_by_clinical_trial_count")
    citation_normalized_percentile = fields.Nested(CitationNormalizedPercentileSchema)
    cited_by_percentile_year = fields.Nested(CitedByPercentileYearSchema)
    biblio = fields.Nested(BiblioSchema)
    is_retracted = fields.Bool()
    # oxjob #2264: false on a doc walden hasn't re-stamped since the field shipped (only pulled works change hash)
    is_pulled = fields.Bool(dump_default=False)
    # oxjob #2788: the work's own statement that AI was used to make it, word for word, first 100 words. A doc without the
    # fields has none we found: false and null
    has_ai_disclosure = fields.Bool(dump_default=False)
    ai_disclosure = fields.Str(dump_default=None)
    is_paratext = fields.Bool()
    is_xpac = fields.Bool()
    primary_topic = fields.Nested(TopicSchema)
    topics = fields.Nested(TopicSchema, many=True)
    keywords = fields.Nested(KeywordsSchema, many=True)
    concepts = fields.Nested(ConceptsSchema, many=True)
    mesh = fields.List(fields.Nested(MeshSchema))
    locations_count = fields.Int()
    locations = fields.Nested(LocationSchema, many=True)
    best_oa_location = fields.Nested(LocationSchema)
    sustainable_development_goals = fields.Nested(SDGSchema, many=True)
    # oxjob #1312: [] when the work has no study design (and until the walden fill
    # reaches the doc)
    study_designs = fields.Nested(StudyDesignSchema, many=True, dump_default=[])
    awards = fields.Nested(AwardsSchema, many=True)
    funders = fields.Nested(FundersSchema, many=True)
    # oxjob #3262: the clinical trials the work cites, one entry per trial; [] when not stored (gated: __init__)
    clinical_trials = EmptyWhenMissing(CitedClinicalTrialSchema)
    datasets = fields.List(fields.Str())
    versions = fields.List(fields.Str())
    has_content = fields.Nested(HasContentSchema)
    content_urls = fields.Method("get_content_urls")
    referenced_works_count = fields.Int()
    referenced_works = fields.List(fields.Str())
    related_works = fields.List(fields.Str())
    abstract_inverted_index = fields.Function(
        lambda obj: (
            _parse_abstract_inverted_index(obj.abstract_inverted_index)
            if hasattr(obj, "abstract_inverted_index") and obj.abstract_inverted_index is not None
            else None
        )
    )
    # oxjob #1046 (Zendesk 6184, 6138, 6191): computed, as Walden's ES and Lakebase work docs don't carry it, so the
    # v1 key had vanished from every work since data version 2 (Nov 2025) while `select=cited_by_api_url` still
    # accepted it.
    cited_by_api_url = fields.Method("get_cited_by_api_url")
    counts_by_year = fields.List(fields.Nested(CountsByYearSchema))
    updated_date = fields.Str()
    created_date = fields.Str(dump_default=None)

    def __init__(self, *args, exclude=(), **kwargs):
        """Every works answer is dumped by this schema, built while the request is answered: the works side of
        clinical trials stays out unless core.release_gate.works_trials_shown()."""
        if not release_gate.works_trials_shown():
            exclude = tuple(exclude) + release_gate.WORKS_TRIAL_FIELDS
        super().__init__(*args, exclude=exclude, **kwargs)

    @pre_dump
    def pre_dump(self, data, **kwargs):
        """If single record, display authorships_full and locations_full rather than truncated lists."""
        if "single_record" in self.context and self.context["single_record"]:
            if hasattr(data, "authorships_full"):
                data.authorships = data.authorships_full
            if hasattr(data, "locations_full"):
                data.locations = data.locations_full
        open_fixes.fix_work(data)
        return data

    @post_dump
    def remove_relevance_score(self, data, many, **kwargs):
        return hide_relevance(data, self.context)

    @post_dump
    def scrub_bad_locations(self, data, many, **kwargs):
        """zd#22072: strip known-bad locations and force toll-access.

        Runs for both single-record and list (`results`) serialization, so the
        offending location never reaches the GUI's HTML button or the API.
        """
        bad_ids = SCRUBBED_WORK_LOCATIONS.get(data.get("id"))
        if not bad_ids:
            return data

        def is_bad(loc):
            return isinstance(loc, dict) and loc.get("id") in bad_ids

        # In list views `locations` holds the first 100 only (oxjob #1673): adjust the count rather than
        # recount it, and judge OA from the locations only when all of them are here.
        shown = data.get("locations") or []
        complete = "locations" not in data or data.get("locations_count") is None or len(shown) >= data["locations_count"]
        if "locations" in data:
            data["locations"] = [loc for loc in shown if not is_bad(loc)]
            if data.get("locations_count") is not None:
                data["locations_count"] -= len(shown) - len(data["locations"])

        for key in ("primary_location", "best_oa_location"):
            if is_bad(data.get(key)):
                data[key] = None

        # No OA location survives -> the work is toll-access (closed).
        remaining = data.get("locations") or []
        if complete and not any(isinstance(loc, dict) and loc.get("is_oa") for loc in remaining):
            if data.get("open_access") is not None:
                data["open_access"] = {
                    "is_oa": False,
                    "oa_status": "closed",
                    "oa_url": None,
                    "any_repository_has_fulltext": False,
                }

        return data

    @staticmethod
    def get_relevance_score(obj):
        return relevance_score(obj)

    @staticmethod
    def get_parent_works(obj):
        return ParentWorkSchema(many=True).dump(getattr(obj, "parent_works", None) or [])

    @staticmethod
    def get_pull_notice_works(obj):
        return PullNoticeWorkSchema(many=True).dump(getattr(obj, "pull_notice_works", None) or [])

    @staticmethod
    def get_alternate_titles(obj):
        return list(getattr(obj, "alternate_titles", None) or [])

    @staticmethod
    def get_lineage(obj):
        lineage = getattr(obj, "lineage", None)
        if lineage:
            return list(lineage)
        own_id = getattr(obj, "id", None)
        return [own_id] if own_id else []

    @staticmethod
    def get_child_works_count(obj):
        return zero_when_missing(obj, "child_works_count")

    @staticmethod
    def get_reviewed_by_count(obj):
        return zero_when_missing(obj, "reviewed_by_count")

    @staticmethod
    def get_cited_by_clinical_trial_count(obj):
        return zero_when_missing(obj, "cited_by_clinical_trial_count")

    @staticmethod
    def get_is_traditional(obj):
        return type_is_traditional(getattr(obj, "type", None))

    def get_is_authors_truncated(self, obj):
        """On a list of works: true when `authorships` holds fewer authors than the work has (oxjob #1043).

        Lists show the first 100 authorships (walden sync_works: slice(authorships_full, 1, 100)); `authors_count`,
        in every doc's _source, is the work's own count (walden keeps up to 5,000: CreateWorksEnriched). A single
        work shows every authorship it keeps, so it leaves the key out, as v1 did (and as the snapshot smoke test's
        API-vs-snapshot field check expects). None when the doc has no `authors_count`.
        """
        if self.context.get("single_record"):
            return missing
        count = getattr(obj, "authors_count", None)
        if count is None:
            return None
        return count > len(getattr(obj, "authorships", None) or [])

    @staticmethod
    def get_cited_by_api_url(obj):
        """The works that cite this one, as v1 gave it: `https://api.openalex.org/works?filter=cites:W...`
        (oxjob #1046). Built from the work's own id, so lists, single works and `select` all carry it.
        None when the doc has no id."""
        openalex_id = getattr(obj, "id", None)
        if not openalex_id:
            return None
        work_id = str(openalex_id).rstrip("/").split("/")[-1]
        return f"https://api.openalex.org/works?filter=cites:{work_id}"

    @staticmethod
    def get_content_urls(obj):
        has_content = getattr(obj, "has_content", None)
        if not has_content:
            return None

        has_pdf = getattr(has_content, "pdf", False)
        has_grobid = getattr(has_content, "grobid_xml", False)

        if not has_pdf and not has_grobid:
            return None

        # Extract work ID from full URL (e.g., "https://openalex.org/W2741809807" -> "W2741809807")
        work_id = obj.id.split("/")[-1] if hasattr(obj, "id") else None
        if not work_id:
            return None

        result = {}
        if has_pdf:
            result["pdf"] = f"https://content.openalex.org/works/{work_id}.pdf"
        if has_grobid:
            result["grobid_xml"] = f"https://content.openalex.org/works/{work_id}.grobid-xml"

        return result if result else None

    class Meta:
        ordered = True


# The _source fields a result field is made from, where that isn't the one field of the same name (oxjob #4131). A new
# field that reads another field goes here, or select= serves it empty (tests/unit/test_select_source_4131.py checks
# every field). `id` needs no mention: source_fields always asks for it.
SOURCE_FIELDS = {
    "relevance_score": (),  # the hit's _score
    "rerank_score": (),  # put on the hit by core/rerank.py
    "is_traditional": ("type",),
    "is_authors_truncated": ("authors_count", "authorships"),
    "content_urls": ("has_content",),  # and id
    "cited_by_api_url": (),  # id
}


def source_fields(select):
    """The _source fields a works list needs for the result fields in `select`. Always `id`: `lineage` falls back on
    it, URLs are built from it, and core/rerank.py matches hits by it. Sorted, so the order of a select doesn't
    split core/es_response_cache.py's entries."""
    if "corresponding_author_ids" in select and open_fixes.current():
        select = [*select, "authorships"]   # a fixed seat changes them
    return sorted({"id"}.union(*(SOURCE_FIELDS.get(name, (name,)) for name in select)))


# the names ?select= takes (core.utils.check_select_fields, core.properties.get_selectable_fields), gated (oxjob #3262)
WorksSchema.select_names = release_gate.works_select_names(WorksSchema._declared_fields)


class MessageSchema(Schema):
    meta = fields.Nested(MetaSchema)
    results = fields.Nested(WorksSchema, many=True)
    group_by = fields.Nested(GroupBySchema, many=True)
    group_bys = fields.Nested(GroupBysSchema, many=True)

    class Meta:
        ordered = True
