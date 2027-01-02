import copy
import datetime
import math
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import FrozenSet, List, Optional

from elasticsearch_dsl import Q, Search

import country_list
from core.entities import accepted_id_entities, entity_for_id_prefix
from core.exceptions import APIQueryParamsError
from core.search import (
    SearchOpenAlex,
    works_citation_scaling,
    works_keyword_search_query,
    full_search_query,
    full_search_query_exact,
    wildcard_chars_as_punctuation,
    pasted_door,
    strip_singleton_wildcard_quotes,
    refuse_wildcard_on_stemmed_text,
    validate_wildcard_requires_exact,
    validate_wildcards,
)
from core.name_search import is_name_search_index
from core.merged_ids import merged_winner, note_resolved, with_winners
from core.merged_keywords import surviving_keyword
from core.parent_link_types import PARENT_LINK_TYPE_PARAMS, parent_link_type_key
from core.utils import SHORT_OPENALEX_ID_PATTERN, get_full_openalex_id, normalize_openalex_id, strict_openalex_id
import settings
from settings import CONTINENT_PARAMS, EXTERNAL_ID_FIELDS, VERSIONS, WORKS_INDEX

# works filters that take an arXiv id in any form (TermField._arxiv_query, oxjob #2177)
ARXIV_PARAMS = ("ids.arxiv", "arxiv")


# Cross-type collection filter (#266): maps filter params with unambiguous
# entity-ID semantics to the users-api entity_type their values resolve to.
# Set on each Field instance via Field.entity_type (also settable per-instance
# in endpoint fields.py for endpoint-specific cases like `id` filters).
# Source of truth for valid entity types: openalex-users-api collection_validators
# SUPPORTED_ENTITY_TYPES — keep in sync if that set changes.
ENTITY_ID_PARAM_TYPES = {
    # authors
    "author.id": "authors",
    "authorships.author.id": "authors",
    "corresponding_author_ids": "authors",
    # institutions
    "affiliations.institution.id": "institutions",
    "affiliations.institution.lineage": "institutions",
    "authorships.institutions.id": "institutions",
    "authorships.institutions.lineage": "institutions",
    "corresponding_institution_ids": "institutions",
    "current_institutions.id": "institutions",  # oxjob #4071
    "current_institutions.lineage": "institutions",
    "institution.id": "institutions",
    "institutions.id": "institutions",
    "institution_assertions.id": "institutions",
    "institution_assertions.lineage": "institutions",
    "last_known_institutions.id": "institutions",
    "last_known_institutions.lineage": "institutions",
    "locations.source.host_institution_lineage": "institutions",
    "primary_location.source.host_institution_lineage": "institutions",
    # sources (journal/repository are sources at the index layer)
    "best_oa_location.source.id": "sources",
    "journal": "sources",
    "locations.source.id": "sources",
    "primary_location.source.id": "sources",
    "repository": "sources",
    # publishers (lineage fields are publisher-typed)
    "best_oa_location.source.host_organization_lineage": "publishers",
    "locations.source.host_organization_lineage": "publishers",
    "locations.source.publisher_lineage": "publishers",
    "primary_location.source.host_organization_lineage": "publishers",
    "primary_location.source.publisher_lineage": "publishers",
    # concepts
    "concept.id": "concepts",
    "concepts.id": "concepts",
    # topics
    "primary_topic.id": "topics",
    "topics.id": "topics",
    # funders
    "awards.funder_id": "funders",
    "funders.id": "funders",
    # SDGs
    "sustainable_development_goals.id": "sdgs",
    # keywords
    "keywords.id": "keywords",
    # --- #394: every registry entity is collectible (minus `locations`) ---
    # Only params that mean ONE entity type on EVERY endpoint go here. The bare
    # `type` param is polysemous (work-type on /works, source-type on /sources,
    # institution-type on /institutions), so it is annotated directly on each
    # Field instance instead — never add `type` to this dict.
    # countries (always a 2-letter country code, whatever the endpoint)
    "authorships.countries": "countries",
    "affiliations.institution.country_code": "countries",
    "authorships.institutions.country_code": "countries",
    "institutions.country_code": "countries",
    "institution_assertions.country_code": "countries",
    "institution_awarded.country_code": "countries",
    "last_known_institutions.country_code": "countries",
    "country_code": "countries",
    # continents
    "authorships.institutions.continent": "continents",
    "institutions.continent": "continents",
    "institution_awarded.continent": "continents",
    "last_known_institutions.continent": "continents",
    "continent": "continents",
    # languages
    "language": "languages",
    # licenses
    "best_oa_location.license": "licenses",
    "locations.license": "licenses",
    "primary_location.license": "licenses",
    "license": "licenses",
    # oa-statuses
    "oa_status": "oa-statuses",
    "open_access.oa_status": "oa-statuses",
    # indexes
    "indexed_in": "indexes",
    # source-lists (oxjob #1205): bare `listed_in` on /sources, dotted on /works;
    # all mean the same vocabulary
    "listed_in": "source-lists",
    "best_oa_location.source.listed_in": "source-lists",
    "locations.source.listed_in": "source-lists",
    "primary_location.source.listed_in": "source-lists",
    # study-designs (oxjob #1312): works `study_designs.id`
    "study_designs.id": "study-designs",
    # relationships (oxjob #2065): how a work relates to its parent work
    "parent_works.relationship": "relationships",
    # link-types (oxjob #2481): the same vocabulary under its new name
    "parent_works.link_type": "link-types",
    # oxjob #2264: the kind of notice that pulled a work (retraction, withdrawal, removal)
    "pull_notice_works.link_type": "link-types",
    # author-types (oxjob #2437): what kind of agent each of the work's authors is
    "authorships.author.type": "author-types",
    # source-types (dotted forms are unambiguous; the bare `type` is set per-Field)
    "best_oa_location.source.type": "source-types",
    "locations.source.type": "source-types",
    "primary_location.source.type": "source-types",
    # institution-types (dotted forms unambiguous; bare `type` set per-Field)
    "authorships.institutions.type": "institution-types",
    "institutions.type": "institution-types",
    "institution_assertions.type": "institution-types",
    "last_known_institutions.type": "institution-types",
    # domains / fields / subfields
    "domain.id": "domains",
    "primary_topic.domain.id": "domains",
    "topics.domain.id": "domains",
    "field.id": "fields",
    "fields.id": "fields",
    "primary_topic.field.id": "fields",
    "topics.field.id": "fields",
    "subfield.id": "subfields",
    "subfields.id": "subfields",
    "primary_topic.subfield.id": "subfields",
    "topics.subfield.id": "subfields",
    # awards (native G-prefixed IDs)
    "awards.id": "awards",
    # an award's institutions (awards-only params; every value is an I-id)
    "institution_awarded.id": "institutions",
    "institution_awarded.lineage": "institutions",
    "recipients.id": "institutions",
}


def annotate_entity_types(fields):
    """Set Field.entity_type for fields whose param appears in
    ENTITY_ID_PARAM_TYPES. Called from each endpoint's fields.py before the
    fields_dict is built so cross-type collection filters work consistently.
    Endpoint-specific cases (e.g. `id` filters) should be set on the Field
    instance directly."""
    for f in fields:
        if f.entity_type is None and f.param in ENTITY_ID_PARAM_TYPES:
            f.entity_type = ENTITY_ID_PARAM_TYPES[f.param]


@dataclass(frozen=True)
class Property:
    """A single queryable property of an entity type (#331).

    This is the canonical, serializable projection of one live `Field` — what the
    OQO validator consults to answer "is column X valid on entity Y with operator
    Z and value type T?": the value `type` it accepts, the `operators` valid on
    it, the high-level `actions` it affords (filter/sort/select/group_by), and the
    cross-type `entity_type` (when the property holds OpenAlex entity IDs).

    `.serialize()` is the ONE canonical PUBLIC wire form: it sorts `operators`
    and `actions` so the rendered `/properties` payload is deterministic — a
    content fingerprint over it is stable by construction, never flapping on
    dict/set iteration order (#331 Decision C). Renamed from the old per-column
    registry dict; `name`/`type` replace the former `param`/`field_type` keys.

    `alias` and `custom_es_field` are kept on the dataclass for internal callers
    (they describe how the server maps a property onto Elasticsearch) but are
    DELIBERATELY excluded from `serialize()` (#331 Phase 2): they are server
    implementation detail, not part of the public query contract. Excluding them
    means an internal ES remap (e.g. pointing a field at its `.keyword` subfield)
    does NOT flap the fingerprint or trip the version gate — only changes to the
    public surface (name/type/operators/actions/entity_type) do.

    `display_name`/`aliases` (#381) are the canonical human label + input-spelling
    aliases for the property, resolved from `core.display_names` by the properties
    builder (where the owning entity_type is known — the same `param` differs per
    entity), and emitted in the public `serialize()` payload as of #381 Phase 3.
    Adding them was a purely-additive (MINOR) contract change — no previously-valid
    query breaks — so `PROPERTIES_VERSION` went 1.2.0 → 1.3.0; the drift-gate
    classifier (`scripts/classify_properties_diff.py`) was extended in the same ship
    to see these fields (label add/tweak = MINOR; field or alias removal = MAJOR,
    since an alias is a parseable query-input spelling).
    """

    name: str
    type: Optional[str]
    operators: List[str]
    actions: List[str]
    alias: Optional[str] = None
    custom_es_field: Optional[str] = None
    entity_type: Optional[str] = None
    display_name: Optional[str] = None
    aliases: List[str] = field(default_factory=list)
    category: Optional[str] = None
    # Identity realignment (#446). Two SEPARATE, inverse concepts:
    #   * alternate_of — set on an ALIAS property: the canonical `param` this
    #     property is just an alternate machine-key spelling of (e.g. `is_oa`
    #     →`open_access.is_oa`). Server-internal: the alias stays a live,
    #     resolvable column in `ENTITY_PROPERTIES` (filter API / validator / OQL
    #     parse keep accepting it), but the PUBLIC `/properties` render drops it as
    #     a top-level entry. NOT serialized (after the public fold no surviving
    #     entry carries it). Distinct from `alias`/`custom_es_field`, which are an
    #     ES storage remap, not a public-key identity link.
    #   * alternate_keys — the INVERSE, set on the CANONICAL property by the
    #     catalog builder (`core.properties._fold_alternate_keys`): the list of
    #     alias `param`s that fold into it. PUBLIC (serialized) so API users can
    #     see every accepted spelling of an identity.
    # Both are also distinct from `aliases` (#381): `aliases` are human OQL input
    # words ("country"); `alternate_keys` are machine key spellings ("institution.id").
    alternate_of: Optional[str] = None
    alternate_keys: List[str] = field(default_factory=list)
    # Soft-deprecation visibility (#498). When True, this property stays a live,
    # resolvable column EVERYWHERE the server executes (filter API / validator /
    # OQL parse — it's still in `fields_dict` and `ENTITY_PROPERTIES`), but the
    # PUBLIC `/properties` render (`core.properties._merged_properties`) drops it
    # as a top-level entry so it is no longer advertised/discoverable. Distinct
    # from `alternate_of` (an alias machine-key spelling that folds into a
    # canonical property): an `unlisted` column has NO canonical replacement key —
    # it is simply retired from the catalog because a *different mechanism* now
    # covers it (e.g. `is_xpac` → the `corpus` selector). Server-internal: NOT
    # serialized (a dropped entry never reaches the wire anyway). Set via the
    # `Field(..., unlisted=True)` constructor arg.
    unlisted: bool = False
    # Boolean sentence phrasing (#428). The curated human sentence for a boolean
    # property's two values — e.g. open_access.is_oa: "it's open access" /
    # "it's not open access"; has_doi: "it has a DOI" / "it doesn't have a DOI".
    # These phrasings are OQL's render/parse surface for booleans and live in
    # `query_translation/oql_lang.py` (`_f(..., bool_true=, bool_false=)`); the
    # catalog render layer (`core.properties._merged_properties`) copies them on
    # so no-code clients (the GUI builder) can show the same sentence instead of
    # a raw true/false toggle. Null on non-boolean properties and on booleans
    # without a curated OQL sentence yet.
    bool_true: Optional[str] = None
    bool_false: Optional[str] = None
    # Surface support (#420). Which user-facing surfaces expose this property:
    #   "gui"   — the openalex-gui facet picker filter-facets it (computed at
    #             catalog build from the vendored scripts/client_registry.json)
    #   "oxurl" — the documented classic REST API surfaces it (works-only
    #             curated list, core/oxurl_documented.py)
    # Resolved entity-aware by the properties builder (like display_name /
    # category), never set on the engine `Field`. Empty = internal-only.
    # PUBLIC (serialized, v7.4.0). Replaces the retired generated allowlists in
    # query_translation/input_alias_columns.py: OQL's raw-column_id fallback
    # accepts a column iff supported_by is non-empty (works) / contains "gui"
    # (non-works — #572 strict GUI==OQL parity).
    supported_by: FrozenSet[str] = frozenset()
    # The field's closed list (core.closed_values), for the OQO validator. Server-internal: NOT serialized.
    closed_values: Optional[tuple] = None

    def serialize(self) -> dict:
        """The canonical PUBLIC JSON-ready dict. `operators`/`actions`/`aliases`/
        `alternate_keys` are sorted so repeated renders are byte-identical
        (fingerprint-stable). Server-internal `alias`/`custom_es_field`/`alternate_of`
        are intentionally omitted — see the class docstring. `display_name`/`aliases`
        (#381) are part of the public contract as of v1.3.0. `category` (#441) — a
        nullable, best-effort organizational grouping (mirrors the GUI's facetConfigs
        categories); purely descriptive, no query-behavior effect, resolved by the
        properties builder from `core.property_categories`. Added v1.13.0 (additive).
        `alternate_keys` (#446) — the alias machine-key spellings folded into this
        canonical property; added v2.0.0 (the same ship demotes those aliases from
        the top-level catalog, a MAJOR removal). `bool_true`/`bool_false` (#428) —
        the curated boolean sentence phrasings (nullable, descriptive only, no
        query-behavior effect); added v2.1.0 (additive)."""
        return {
            "name": self.name,
            "type": self.type,
            "operators": sorted(self.operators),
            "actions": sorted(self.actions),
            "entity_type": self.entity_type,
            "display_name": self.display_name,
            "aliases": sorted(self.aliases),
            "category": self.category,
            "alternate_keys": sorted(self.alternate_keys),
            "bool_true": self.bool_true,
            "bool_false": self.bool_false,
            "supported_by": sorted(self.supported_by),
        }


class Field(ABC):
    # --- entity-property contract (#331; formerly #294 Phase B) ---
    # Each subclass declares the value type it accepts and the filter operators
    # the server actually supports (this mirrors the branching in build_query()
    # below — until now that contract was implicit in each method body). The
    # boot-time properties builder reads these via to_property(); the offline
    # audit tool work/extract_server.py keeps a parallel FIELD_OPERATORS table
    # that must stay in sync with these declarations.
    #   field_type — value type a filter on this column accepts
    #   operators  — filter operators valid on this column
    #   actions    — high-level affordances ("filter" / "search"); [] = synthetic
    field_type = None
    operators = []
    actions = ["filter"]
    # Sorting (oxjob #1900). A filter column sorts on es_sort_field(). `sort_field`
    # names the Elasticsearch field to sort on when the param's own spelling isn't
    # one (is_oa sorts on open_access.is_oa). `sortable=False`: the index holds no
    # value to sort by (a link looked up at query time like cited_by, a value the
    # filter computes like has_oa_submitted_version, a text field), so
    # sort=<param> answers a JSON 400 and /properties leaves "sort" off.
    sortable = True
    # Why group_by=<param> can never run, for a field whose stored values don't cover every
    # record (oxjob #2065); None = the usual rules (core.validate.group_by_rejection).
    group_by_refusal = None
    # The value records that store none count as: in an ascending sort (Elasticsearch `missing`;
    # None = they sort last, its default) and in OQL calculations (oxjob #2065).
    sort_missing = None
    # The nested list this filter reads a field of (core.same_entry): set where the index maps the list nested
    nested_path = None
    # A filter on one kind of entry of a nested list (trials' lead_sponsor.*: the sponsors entry with is_lead): the
    # list, and the query its entries must match; a group on it counts those entries alone (core.group_by.buckets)
    entry_path = None
    entry_query = None
    # The closed list this filter's values come from (core.closed_values.ClosedValues): any other value is a 400
    closed_values = None

    def __init__(
        self,
        param,
        alias=None,
        custom_es_field=None,
        unique_id=None,
        index=None,
        docstring="",
        documentation_link="",
        alternate_names=None,
        entity_type=None,
        alternate_of=None,
        unlisted=False,
        sort_field=None,
        sortable=None,
        filter_refusal=None,
    ):
        self.param = param
        self.alias = alias
        self.custom_es_field = custom_es_field
        self.sort_field = sort_field
        if sortable is not None:
            self.sortable = sortable
        # A filter on a value no record stores (oxjob #1901): the index has no such field, so every
        # query on it answered a silent 0 (topics_count:>2, is_in_jstage:true, authors scopus:...).
        # `filter_refusal` says why and what to use instead; the filter answers it as a JSON 400 on
        # every path (URL filter, OR list, OQL, group_by), and /properties stops listing it.
        self.filter_refusal = filter_refusal
        if filter_refusal:
            self.sortable = False
            self.build_query = self.build_terms_query = self.validate = self._refuse_filter
        self.value = None
        self.unique_id = unique_id
        self.index = index
        self.docstring = docstring
        self.documentation_link = documentation_link
        self.alternate_names = (
            alternate_names  # optional list of strings, useful for search
        )
        # Identity realignment (#446): the canonical `param` this field is just an
        # alternate machine-key spelling of (e.g. `is_oa` → `open_access.is_oa`).
        # The field stays a live, resolvable column everywhere (filter API /
        # validator / OQL parse — `fields_dict` is still 1:1); only the PUBLIC
        # `/properties` catalog demotes it from a top-level entry, folding it into
        # the canonical property's `alternate_keys`. None ⇒ this IS a canonical key.
        self.alternate_of = alternate_of
        # Soft-deprecation (#498): keep the column live + executable but drop it
        # from the PUBLIC `/properties` catalog. See Property.unlisted for the full
        # contract. Used for `is_xpac` (superseded by the `corpus` selector, #481).
        self.unlisted = unlisted or bool(filter_refusal)
        # Cross-type collection filter (#266): when set, allows
        # `<param>:col_xxx` to resolve a collection of this entity type and
        # apply it as a terms clause. None means the field does not support
        # cross-type collection refs (defense for params where the indexed
        # shape doesn't match any users-api entity_type).
        self.entity_type = entity_type

    @abstractmethod
    def build_query(self):
        pass

    def _refuse_filter(self, *args, **kwargs):
        raise APIQueryParamsError(f"{self.param} can't be used as a filter: {self.filter_refusal}")

    def validate(self, query):
        pass

    def es_field(self) -> str:
        if self.custom_es_field:
            field = self.custom_es_field
        elif self.alias:
            field = self.alias.replace(".", "__")
        elif "." in self.param:
            field = self.param.replace(".", "__")
        else:
            field = self.param
        return field

    def es_sort_field(self):
        if self.sort_field:
            return self.sort_field
        if self.custom_es_field:
            field = self.custom_es_field.replace("__", ".")
        elif self.alias and (self.alias.startswith("locations_full.") or self.alias == "authorships_full.countries"):
            # works fields aliased to every location / authorship sort on it too (oxjobs #1673, #1730)
            field = self.alias
        elif "publisher" in self.param or self.param == "display_name":
            field = f"{self.param}.keyword"
        else:
            field = self.param.replace("__", ".")
        return field

    def to_property(self):
        """Project this field into its `Property` — the entity-property contract
        (#331; renamed from #294 Phase B's `to_registry_entry`).

        ┌─ AGENT/HUMAN: this output is a PUBLIC CONTRACT ────────────────────────┐
        │ The `Property` rendered here flows into `/properties` and the committed │
        │ `docs/properties-snapshot.json` the libs bundle. If you add/remove a    │
        │ field, change its `field_type`, or alter its `operators`/`actions`, the │
        │ CI drift gate will block until `PROPERTIES_VERSION` is bumped to match  │
        │ the change class. Do NOT self-bump — flag Jason or Casey. See           │
        │ docs/PROPERTIES_VERSIONING.md.                                          │
        └────────────────────────────────────────────────────────────────────────┘

        Returns the `Property` the OQO validator consults to answer "is column X
        valid on entity Y with operator Z and value type T?": the value type the
        column accepts, the operators valid on it, and the cross-type entity_type
        (when the column holds OpenAlex entity IDs)."""
        return Property(
            name=self.param,
            type=self.field_type,
            operators=list(self.operators),
            actions=list(self.actions),
            alias=self.alias,
            custom_es_field=self.custom_es_field,
            entity_type=self.entity_type,
            alternate_of=self.alternate_of,
            unlisted=self.unlisted,
            closed_values=self.closed_values,
        )


# "Has an OA submitted version" means ONE copy that is both open and submitted (likewise accepted / published), as
# the website's column reads it. locations_full is a plain object array in Elasticsearch, not nested, so a test of
# locations_full.is_oa next to one of locations_full.version can be met by two different copies: a closed
# submitted copy beside an open published one answered "true" for about 15.7M works, and 6.4M for accepted /
# published (oxjob #2642). sync_works writes each answer as an internal boolean of the same name (never served).
# The two-term test never misses a true work, so the filter is that test minus the works whose stored answer is
# false; a doc indexed before sync_works wrote the booleans and not stamped by #2642 keeps the two-term answer,
# right for every such doc (#2642 stamped the ones it got wrong).
# shortcut: once every doc carries the booleans (the next index rebuild), a term on the boolean alone is enough.
OA_VERSION_FILTERS = {
    "has_oa_submitted_version": ["submittedVersion"],
    "has_oa_accepted_or_published_version": ["acceptedVersion", "publishedVersion"],
}


def oa_version_query(param):
    """`<param>:true`: some copy is open and some copy has the version, and the stored answer is not false."""
    return Q("bool",
             filter=[Q("term", locations_full__is_oa="true"),
                     Q("terms", locations_full__version=OA_VERSION_FILTERS[param])],
             must_not=[Q("term", **{param: False})])


# `authorships.author.id:null` finds works with at least one authorship that has no author ID, as the docs say and as
# every other value filter on an authorship sub-field reads ("some authorship has it"). authorships_full is a plain
# object array in Elasticsearch, not nested, so "no author.id exists" meant NO authorship has an ID: it missed an
# unassigned author beside assigned co-authors (24.3M core works) and took in works with no authorships at all (28.6M)
# (oxjob #2936). sync_works writes the answer per work as an internal boolean, has_null_author_id (never served). A doc
# indexed before that carries no answer; for it, "no authorship has an ID, and there is one" is right except for the
# mixed works, and #2936 stamped every one of those. A stored false always wins. `:!null` is the negation: no
# authorship lacks an ID (a work with no authorships included). Same speed as the old exists query (~520 ms core).
# shortcut: once every doc carries the boolean (the next index rebuild), the term on it alone is enough.
NULL_AUTHOR_ID_PARAMS = ("authorships.author.id", "author.id")


def null_author_id_query():
    """`authorships.author.id:null`: some authorship has no author ID."""
    return Q("bool", should=[
        Q("term", has_null_author_id=True),
        Q("bool", must_not=[Q("exists", field="authorships_full.author.id"), Q("term", has_null_author_id=False)],
          filter=[Q("range", authors_count={"gt": 0})]),
    ], minimum_should_match=1)


class BooleanField(Field):
    field_type = "boolean"
    operators = ["eq", "null"]

    def __init__(self, *args, true_when_in=None, absent_means_false=False, false_needs=None, exists=False, **kwargs):
        super().__init__(*args, **kwargs)
        # `true` = the field holds a value, `false` = it doesn't: works' has_references, has_pdf_url, has_parent_work...,
        # awards' has_proposal, has_parent_award, has_recipient_country (an empty list or no field = false), clinical
        # trials' has_doi and has_posted_results (oxjob #3262). Read before any rule keyed on the param's name.
        self.exists = exists
        # A yes/no the index doesn't store, read from another field (oxjob #2064): (es_field, values).
        # `true` = the field holds one of the values, `false` = it doesn't, so the two always split the
        # results. works is_traditional = ("type", the traditional types).
        self.true_when_in = true_when_in
        # A yes/no only some docs carry yet (oxjob #2264: walden writes works is_pulled when a work
        # re-stamps): `false` = NOT true, so a doc without the field counts as false, and true/false
        # split every work, in the filter and in group_by.
        self.absent_means_false = absent_means_false
        # With absent_means_false: an es field that must exist for `false` to match (oxjob #2600: works'
        # primary_location.source.is_suspected_hijacked:false needs a primary source, as is_core:false does).
        self.false_needs = false_needs

    def query_for(self, value):
        """The query `filter=<param>:<value>` runs, for "true" or "false". group_by
        and analytics splits count with it, so they always match the filter (oxjob
        #1859). build_query rewrites `value` on some columns, so it runs on a copy."""
        f = copy.copy(self)
        f.value = value
        return f.build_query()

    def build_query(self):
        q = None
        if self.exists:
            self.validate_true_false()
            q = Q("exists", field=self.es_field())
            return q if self.value.lower().strip() == "true" else ~q

        if self.true_when_in:
            self.validate_true_false()
            es_field, values = self.true_when_in
            q = Q("terms", **{es_field: sorted(values)})
            return q if self.value.lower().strip() == "true" else ~q

        if self.absent_means_false:
            self.validate_true_false()
            q = Q("term", **{self.es_field(): "true"})
            if self.value.lower().strip() == "true":
                return q
            return Q("bool", filter=[Q("exists", field=self.false_needs)], must_not=[q]) if self.false_needs else ~q

        if self.param in EXTERNAL_ID_FIELDS:
            self.validate_true_false()
            self.handle_external_id_fields()

        if self.param in OA_VERSION_FILTERS:
            self.validate_true_false()
            query = oa_version_query(self.param)
            if self.value.lower().strip() == "true":
                q = query
            elif self.value.lower().strip() == "false":
                q = ~query
        elif "is_global_south" in self.param:
            self.validate_true_false()
            country_codes = [
                c["country_code"] for c in country_list.GLOBAL_SOUTH_COUNTRIES
            ]
            if self.value.lower().strip() == "true":
                q = Q("terms", **{self.es_field(): country_codes})
            elif self.value.lower().strip() == "false":
                q = ~Q("terms", **{self.es_field(): country_codes})
            return q
        elif self.param == "has_old_authors":
            self.validate_true_false()
            q = (
                Q("prefix", authorships__author__id="https://openalex.org/A4")
                | Q("prefix", authorships__author__id="https://openalex.org/A3")
                | Q("prefix", authorships__author__id="https://openalex.org/A2")
                | Q("prefix", authorships__author__id="https://openalex.org/A1")
            )
            if self.value.lower().strip() == "false":
                q = ~q  # `false` ran the same query as `true` (oxjob #1859)
        elif self.param == "mag_only":
            self.validate_true_false()
            # an arXiv id counts as another index, as the GUI and CSV mag_only columns read it (8,561 works held
            # only a MAG id and an arXiv id when works began serving ids.arxiv, oxjob #2177)
            if self.value.lower().strip() == "true":
                q = (
                    Q("exists", field="ids.mag")
                    & ~Q("exists", field="ids.pmid")
                    & ~Q("exists", field="ids.pmcid")
                    & ~Q("exists", field="ids.doi")
                    & ~Q("exists", field="ids.arxiv")
                )
            else:
                q = (
                    Q("exists", field="ids.pmid")
                    | Q("exists", field="ids.pmcid")
                    | Q("exists", field="ids.doi")
                    | Q("exists", field="ids.arxiv")
                )
        elif self.param == "locations.is_published" and self.value.lower().strip() == "false":
            # A copy whose version is unknown is stored with is_published null (and
            # is_accepted false) in locations_full, so a term on false missed it:
            # 87,456,898 works matched where 192,943,740 have a copy that isn't the
            # published version (oxjob #1870). is_published means version ==
            # publishedVersion, and a copy that isn't accepted isn't published, so false
            # also matches is_accepted:false. `true` stays a plain term.
            q = Q("term", **{self.es_field(): False}) | Q("term", **{"locations_full.is_accepted": False})
        elif self.value == "null":
            q = ~Q("exists", field=self.es_sort_field())
        elif self.value == "!null":
            q = Q("exists", field=self.es_sort_field())
        else:
            self.validate(self.value)
            kwargs = {self.es_field(): self.value.lower().strip()}
            q = Q("term", **kwargs)
        return q

    def validate(self, query):
        valid_values = ["null", "!null", "true", "false"]
        query = query.lower().strip()
        if query not in valid_values:
            raise APIQueryParamsError(
                f"Value for {self.param} must be true, false null, or !null: not {query}."
            )

    def handle_external_id_fields(self):
        if self.value.lower().strip() == "true":
            self.value = "!null"
        elif self.value.lower().strip() == "false":
            self.value = "null"

    def validate_true_false(self):
        valid_values = ["true", "false"]
        query = self.value.lower().strip()
        if query not in valid_values:
            raise APIQueryParamsError(
                f"Value for {self.param} must be true or false, not {query}."
            )


class DateField(Field):
    field_type = "date"
    operators = ["eq", "date_range", "null"]

    def build_query(self):
        if "<" in self.value:
            query = self.value[1:]
            self.validate(query)
            kwargs = {self.es_field(): {"lt": query}}
            q = Q("range", **kwargs)
        elif ">" in self.value:
            query = self.value[1:]
            self.validate(query)
            kwargs = {self.es_field(): {"gt": query}}
            q = Q("range", **kwargs)
        # Any from_<date> / to_<date> param is a bound on its date (oxjob #3262: clinical trials' start, completion,
        # registration and results-posted dates; before, only publication, created and updated dates had them).
        elif self.param.startswith("to_"):
            self.validate(self.value)
            kwargs = {self.es_field(): {"lte": self.value}}
            q = Q("range", **kwargs)
        elif self.param.startswith("from_"):
            self.validate(self.value)
            kwargs = {self.es_field(): {"gte": self.value}}
            q = Q("range", **kwargs)
        elif self.value == "null":
            q = ~Q("exists", field=self.es_field())
        elif self.value == "!null":   # "has a date", as on every other field type (oxjob #3265)
            q = Q("exists", field=self.es_field())
        else:
            self.validate(self.value)
            kwargs = {self.es_field(): self.value}
            q = Q("term", **kwargs)
        return q

    def validate(self, query):
        date = re.search("\d{4}-\d{2}-\d{2}", query)
        invalid_date_message = f"Value for param {self.param} is an invalid date. Format is yyyy-mm-dd (e.g. 2020-05-17)."
        if not date:
            raise APIQueryParamsError(invalid_date_message)
        try:
            datetime.datetime.strptime(query, "%Y-%m-%d")
        except ValueError:
            raise APIQueryParamsError(invalid_date_message)


class DateTimeField(DateField):
    field_type = "datetime"  # operators inherited from DateField

    def validate(self, query):
        # override DateField.validate()

        # First check to make sure it starts with a valid date string
        date = re.search("\d{4}-\d{2}-\d{2}", query)

        invalid_date_message = f'Value for param {self.param} is an invalid date. The date must be in ISO-8601 format, for example: "2020-05-17", "2020-05-17T15:30", or "2020-01-02T00:22:35.180390". (Value given was {query})'
        if not date:
            raise APIQueryParamsError(invalid_date_message)
        try:
            datetime.datetime.fromisoformat(query.replace("Z", "+00:00"))
        except ValueError:
            raise APIQueryParamsError(invalid_date_message)


# A native OpenAlex ID already in canonical short form, as core.utils.normalize_openalex_id
# would return it (no lowercase, no URL, nothing around it).
_CANONICAL_SHORT_ID_RE = re.compile(SHORT_OPENALEX_ID_PATTERN)
ID_URL_PREFIX = "https://openalex.org/"


class OpenAlexIDField(Field):
    field_type = "openalex_id"
    operators = ["eq", "or", "not", "null"]

    # Filters that match the works on a list the named work holds, by the list's field.
    LINK_LISTS = {"cited_by": "referenced_works", "related_to": "related_works"}

    @staticmethod
    def _id_query(field, value):
        """`term` on `field` for one OpenAlex ID. A merged-away work, author, source, institution, funder or award ID
        also matches its winner, so a filter on a stored pre-merge ID finds the surviving record's works
        (oxjob #1124)."""
        ids = with_winners([get_full_openalex_id(value, strict=True)])
        return Q("term", **{field: ids[0]}) if len(ids) == 1 else Q("terms", **{field: ids})

    def build_query(self):
        if self.param in ("authorships.institutions.id", "authorships.institutions.lineage"):
            field_name = self.es_field().replace("__", ".")
            if self.value == "null":
                q = ~Q("exists", field=field_name)
            elif self.value == "!null":
                q = Q("exists", field=field_name)
            elif self.value.startswith("!"):
                self.validate(self.value)
                q = ~self._id_query(field_name, self.value[1:])  # merged institutions too (#1037)
            else:
                self.validate(self.value)
                q = self._id_query(field_name, self.value)
            return q
        elif self.param in NULL_AUTHOR_ID_PARAMS and self.value in ("null", "!null"):
            q = null_author_id_query()
            return q if self.value == "null" else ~q
        elif self.value == "null" and self.param not in ["repository", "journal"]:
            field_name = self.es_field()
            field_name = field_name.replace("__", ".")
            q = ~Q("exists", field=field_name)
            return q
        elif self.value == "!null" and self.param not in ["repository", "journal"]:
            field_name = self.es_field()
            field_name = field_name.replace("__", ".")
            q = Q("exists", field=field_name)
            return q
        elif self.value.startswith("!") and self.value != "!null":
            self.validate(self.value[1:])
            if self.param == "repository":
                q = ~self._id_query("locations_full__source__id", self.value[1:])
            elif self.param == "journal":
                q = ~self._id_query("primary_location__source__id", self.value[1:])
            elif self.param in self.LINK_LISTS:   # it read a field no work has, so it left nothing out (oxjob #3262)
                q = ~Q("terms", id=self.get_ids(self.value[1:], self.LINK_LISTS[self.param]))
            else:
                q = ~self._id_query(self.es_field(), self.value[1:])
            return q
        elif self.param in self.LINK_LISTS:
            self.validate(self.value)
            q = Q("terms", id=self.get_ids(self.value, self.LINK_LISTS[self.param]))
        elif self.param == "repository":
            if self.value == "null":
                q = ~Q("exists", field=self.custom_es_field) & Q(
                    "term", **{"locations_full.source.type": "repository"}
                )
            elif self.value == "!null":
                q = Q("exists", field=self.custom_es_field) & Q(
                    "term", **{"locations_full.source.type": "repository"}
                )
            else:
                self.validate(self.value)
                q = self._id_query(self.custom_es_field, self.value) & Q(
                    "term", **{"locations_full.source.type": "repository"}
                )
        elif self.param == "journal":
            if self.value == "null":
                q = ~Q("exists", field=self.custom_es_field) & Q(
                    "term", **{"primary_location.source.type": "journal"}
                )
            elif self.value == "!null":
                q = Q("exists", field=self.custom_es_field) & Q(
                    "term", **{"primary_location.source.type": "journal"}
                )
            else:
                self.validate(self.value)
                q = self._id_query(self.custom_es_field, self.value) & Q(
                    "term", **{"primary_location.source.type": "journal"}
                )
        else:
            self.validate(self.value)
            q = self._id_query(self.es_field(), self.value)
        return q

    def es_field(self) -> str:
        if self.custom_es_field:
            field = self.custom_es_field
        elif self.alias:
            field = self.alias.replace(".", "__") + "__lower"
        elif "." in self.param:
            field = self.param.replace(".", "__") + "__lower"
        else:
            field = self.param + "__lower"
        return field

    def validate(self, query):
        short_id = strict_openalex_id(query[1:] if query.startswith("!") else query)  # `!` negates; not part of the ID
        if not short_id:
            error_id = f"'{self.value.replace('https://openalex.org/', '')}'"
            raise APIQueryParamsError(f"{error_id} is not a valid OpenAlex ID.")

        if (
            self.param == "locations.source.host_institution_lineage"
            and not short_id.startswith("I")
        ):
            raise APIQueryParamsError(
                "Use an institution ID with this convenience filter (OpenAlex ID that starts with I)."
            )
        elif (
            self.param == "locations.source.publisher_lineage"
            and not short_id.startswith("P")
        ):
            raise APIQueryParamsError(
                "Use a publisher ID with this convenience filter (OpenAlex ID that starts with P)."
            )
        # A wrong-type ID matches nothing: `authorships.author.id:I27837315` (an
        # institution) answered count 0 instead of an error (oxjob #1513).
        accepted = accepted_id_entities(self.param, self.entity_type)
        if accepted:
            given = entity_for_id_prefix(short_id[0])
            if given and given not in accepted:
                raise APIQueryParamsError(
                    f"'{short_id}' is an OpenAlex {given} ID; "
                    f"{self.param} takes {' or '.join(accepted)} IDs."
                )
        return short_id

    def _get_formatted_value(self):
        """Return the indexed value for self.value, or None if invalid.
        Mirrors TermField._get_formatted_value. For OpenAlexIDField this is
        the canonical full-URL form."""
        return get_full_openalex_id(self.value, strict=True)

    def build_terms_query(self, values):
        """Build an ES terms query for multiple OpenAlex IDs.

        Used by the cross-type collection filter (#266) to apply a resolved
        collection's ID list as a single terms clause on this field. Mirrors
        TermField.build_terms_query so the cross-type pre-pass can dispatch
        polymorphically across field classes."""
        formatted_values = []
        for val in values:
            # Fast path: a collection's members arrive in canonical short form (`S123`),
            # so a 260,000-ID filter skips the per-ID regex search (~0.5 s; oxjob #1527).
            if _CANONICAL_SHORT_ID_RE.fullmatch(val):
                formatted_values.append(ID_URL_PREFIX + val)
                continue
            self.value = val
            formatted = self._get_formatted_value()
            if formatted is None:
                raise APIQueryParamsError(
                    f"'{val}' is not a valid OpenAlex ID."
                )
            formatted_values.append(formatted)
        # merged-away work / author / source / institution / funder / award IDs also match their winners (oxjob #1124, #1037)
        formatted_values = with_winners(formatted_values)
        if self.param in (
            "authorships.institutions.id",
            "authorships.institutions.lineage",
        ):
            field_name = self.es_field().replace("__", ".")
        else:
            field_name = self.es_field()
        return Q("terms", **{field_name: formatted_values})

    @staticmethod
    def get_ids(openalex_id, category):
        full_openalex_id = get_full_openalex_id(openalex_id, strict=True)
        if not full_openalex_id:
            raise APIQueryParamsError(
                "Invalid OpenAlex ID in cited_by or related_to filter."
            )
        short_id = full_openalex_id.removeprefix(ID_URL_PREFIX)
        winner = merged_winner(short_id)  # merged-away work (#1037)
        if winner:
            note_resolved({short_id: winner})  # meta.merged_ids (#1975)
            full_openalex_id = ID_URL_PREFIX + winner
        openalex_ids = []
        s = Search(index=WORKS_INDEX).extra(size=1)
        s = s.filter("term", id=full_openalex_id)
        response = s.execute()
        if response:
            for h in response:
                openalex_ids = [id for id in h[category]]
        return openalex_ids


class WorkLineageField(OpenAlexIDField):
    """works `lineage` (oxjob #2065): the work itself, then its ancestors nearest first. The index
    stores it only on works that have a parent or a child; every other work's lineage is just
    itself. So `lineage:W1` is "the work is W1, or its stored lineage holds W1": W1 and
    everything under it. Never null (`null` matches nothing, `!null` everything)."""

    sortable = False
    group_by_refusal = ("the index stores a lineage only on works that have a parent or a child, so the "
                        "groups would leave most works out. Group by parent_works.id instead.")

    def build_query(self):
        if self.value == "null":
            return Q("match_none")
        if self.value == "!null":
            return Q("match_all")
        negated = self.value.startswith("!")
        value = self.value[1:] if negated else self.value
        full_id = ID_URL_PREFIX + self.validate(value)
        q = Q("bool", should=[Q("term", id=full_id), Q("term", **{self.es_field(): full_id})],
              minimum_should_match=1)
        return ~q if negated else q

    def validate(self, query):
        short_id = super().validate(query)
        if not short_id.startswith("W"):  # the bare name `lineage` can't go in the shared id-type map
            given = entity_for_id_prefix(short_id[0])
            raise APIQueryParamsError(
                f"'{short_id}' is an OpenAlex {given or 'non-work'} ID; {self.param} takes works IDs."
            )
        return short_id

    def build_terms_query(self, values):
        """An OR of works (a collection of works, or an OQL list)."""
        full_ids = []
        for val in values:
            self.value = val
            full_ids.append(ID_URL_PREFIX + self.validate(val))
        return Q("bool", should=[Q("terms", id=full_ids), Q("terms", **{self.es_field(): full_ids})],
                 minimum_should_match=1)


class PhraseField(Field):
    field_type = "phrase"
    operators = ["phrase"]
    actions = ["search"]

    def build_query(self):
        if self.value == "null":
            field_name = self.es_field()
            field_name = field_name.replace("__", ".")
            q = ~Q("exists", field=field_name)
        elif self.value == "!null":
            field_name = self.es_field()
            field_name = field_name.replace("__", ".")
            q = Q("exists", field=field_name)
        elif self.value.startswith("!"):
            query = self.value[1:]
            kwargs = {self.es_field(): query}
            q = ~Q("match_phrase", **kwargs)
        else:
            kwargs = {self.es_field(): self.value}
            q = Q("match_phrase", **kwargs)
        return q

    def es_field(self) -> str:
        if self.custom_es_field:
            field = self.custom_es_field
        elif self.alias:
            field = self.alias.replace(".", "__") + "__lower"
        elif "." in self.param:
            field = self.param.replace(".", "__") + "__lower"
        else:
            field = self.param + "__lower"
        return field


class RangeField(Field):
    field_type = "number"
    operators = ["eq", "range", "or", "not", "null"]

    def build_query(self):
        if "<" in self.value:
            query = self.value[1:]
            self.validate(query)
            kwargs = {self.es_field(): {"lt": float(query)}}
            q = Q("range", **kwargs)
        elif self.value.startswith("-"):
            query = self.value[1:]
            self.validate(query)
            kwargs = {self.es_field(): {"lte": float(query)}}
            q = Q("range", **kwargs)
        elif ">" in self.value:
            query = self.value[1:]
            self.validate(query)
            kwargs = {self.es_field(): {"gt": float(query)}}
            q = Q("range", **kwargs)
        elif self.value.endswith("-"):
            query = self.value[:-1]
            self.validate(query)
            kwargs = {self.es_field(): {"gte": float(query)}}
            q = Q("range", **kwargs)
        elif self.value == "!null":
            # "has a value", as on every other field type. It used to reach float("null"):
            # HTTP 500 (Sentry OPENALEX-SEARCH-API-H, oxjob #1913). An exists query takes the
            # dotted path: `apc_list__value_usd` named no field, so !null answered 0 (oxjob #2140).
            q = Q("exists", field=self.es_field().replace("__", "."))
        elif self.value.startswith("!"):
            if "-" in self.value:
                left_value, right_value = self.range_bounds(self.value[1:])
                kwargs = {
                    self.es_field(): {
                        "gte": float(left_value),
                        "lte": float(right_value),
                    }
                }
                q = ~Q("range", **kwargs)
            else:
                query = self.value[1:]
                self.validate(query)
                kwargs = {self.es_field(): float(query)}
                q = ~Q("term", **kwargs)
        elif "-" in self.value:
            left_value, right_value = self.range_bounds(self.value)
            kwargs = {
                self.es_field(): {"gte": float(left_value), "lte": float(right_value)}
            }
            q = Q("range", **kwargs)
        elif self.value == "null":
            q = ~Q("exists", field=self.es_field().replace("__", "."))
        else:
            self.validate(self.value)
            kwargs = {self.es_field(): self.value}
            q = Q("term", **kwargs)
        return q

    def range_bounds(self, value):
        """The two numbers of a `low-high` range; a JSON 400 for any other shape
        (`2016-2019-2020` used to drop the third number silently)."""
        values = value.strip().split("-")
        if len(values) != 2:
            raise APIQueryParamsError(
                f"Value for param {self.param} must be a number or a range of two numbers, "
                f"like {self.param}:2016-2019."
            )
        for v in values:
            self.validate(v)
        return values

    def validate(self, query):
        """A plain finite number. Python's float() also reads "2016_2019" (as 20162019),
        "nan" and "inf", which Elasticsearch then rejects: HTTP 500 (Sentry
        OPENALEX-SEARCH-API-X, oxjob #1913). Those answer a JSON 400 here."""
        message = f"Value for param {self.param} must be a number."
        if not query.isascii():
            # float() reads Persian, Arabic and full-width digits too (float("۱۴۰۳") == 1403.0):
            # publication_year:۱۴۰۳ reached Elasticsearch as text, HTTP 500 (Sentry
            # OPENALEX-SEARCH-API-X, 29 Oct 2026), and in a range it silently meant the year 1403 AD.
            message += " Write it with the digits 0-9"
            if "year" in self.param:
                message += ", and give years in the Gregorian calendar, like 2024"
            raise APIQueryParamsError(message + ".")
        if "_" in query:
            parts = query.split("_")
            if len(parts) == 2 and all(map(_is_plain_number, parts)) and float(parts[0]) < float(parts[1]):
                message += f" For a range, use a hyphen: {self.param}:{parts[0]}-{parts[1]}."
            elif _is_plain_number(query.replace("_", "")):
                message += f" Write it without underscores: {query.replace('_', '')}."
            raise APIQueryParamsError(message)
        if not _is_plain_number(query):
            raise APIQueryParamsError(message)


class ZeroWhenMissingRangeField(RangeField):
    """A count the index stores only where it isn't 0 (oxjob #2065: works `child_works_count`,
    stored on works that have a parent or a child). A record with no stored value counts as 0:
    `:0`, `:<1` and `:0-3` include it, `:>0` leaves it out, and each negation is the exact
    complement. Never null (`null` matches nothing, `!null` everything). Sorts as 0 too."""

    sort_missing = 0

    def build_query(self):
        if self.value == "null":
            return Q("match_none")
        if self.value == "!null":
            return Q("match_all")
        negated = self.value.startswith("!")
        positive = copy.copy(self)
        positive.value = self.value[1:] if negated else self.value
        q = RangeField.build_query(positive)  # validates the number(s)
        if positive._zero_matches():
            no_value = ~Q("exists", field=self.es_field().replace("__", "."))
            q = Q("bool", should=[q, no_value], minimum_should_match=1)
        return ~q if negated else q

    def _zero_matches(self):
        """Whether 0 satisfies this (un-negated, already validated) value: the same forms, in the
        same order, as RangeField.build_query."""
        v = self.value
        if "<" in v:
            return 0 < float(v[1:])
        if v.startswith("-"):
            return 0 <= float(v[1:])
        if ">" in v:
            return 0 > float(v[1:])
        if v.endswith("-"):
            return 0 >= float(v[:-1])
        if "-" in v:
            low, high = self.range_bounds(v)
            return float(low) <= 0 <= float(high)
        return float(v) == 0


def _is_plain_number(value):
    try:
        number = float(value)
    except ValueError:
        return False
    return value.isascii() and "_" not in value and math.isfinite(number)


class SearchField(Field):
    field_type = "search"
    operators = ["search"]
    actions = ["search"]
    entity = None   # the registry entity that owns it, set at catalog build (core.properties)

    def build_query(self):
        # Quotes around a single word are a no-op (the OCS contract: quotes only
        # constrain multi-word adjacency/order), so unwrap a single-word wildcard
        # like `fulltext.search.exact:"machin*"` to `machin*` -- otherwise ES
        # query_string silently drops the `*` inside the quotes. zd#9063
        self.value = strip_singleton_wildcard_quotes(self.value)
        # A title's `?` (or a lone `*`) is punctuation, not a wildcard (oxjob #1327), before
        # validating: `title.search:What is life?` finds that title.
        if self.param != "semantic.search":
            self.value = wildcard_chars_as_punctuation(
                self.value, pasted=pasted_door(self.param, self.index))  # pasted text: oxjob #2201
        self.validate(self.value)
        # fulltext.search routes through the same broad builder as default.search —
        # title + abstract + full text, NOT body-only (oxjob #374). Its old body-only
        # behavior is intentionally removed: no param searches the body in isolation.
        # default.search is retained but deprecated (see works/fields.py); it behaves
        # identically. text.search (oxjob #430) is the honest non-works canonical for
        # this same broad per-entity search (name + alternates + description/keywords);
        # default.search is its alternate_of on every non-works entity. All three route
        # through full_search_query, which dispatches on index — so they are
        # byte-identical per entity.
        is_works = bool(self.index) and self.index.lower().startswith("works")
        scaling = works_citation_scaling() if is_works else "sqrt"

        def make_search(**kwargs):  # every branch below gets the index's citation scaling
            # works_text: stop-word phrases may fall back to the works .no_stem fields (#1883)
            # alternate_titles: a works title search also reads the work's other titles (#1610)
            return SearchOpenAlex(citation_scaling=scaling, works_text=is_works, alternate_titles=is_works, **kwargs)

        if self.param in ("title_abstract_keywords.search", "title_abstract_keywords.search.exact"):
            # Title + abstract + keywords (oxjob #1521): title/abstract text OR the
            # keywords a query phrase names, plus the keyword bonus.
            q = works_keyword_search_query(
                self.value, "exact" if self.param.endswith(".exact") else "default",
                with_fulltext=False,
            )
        elif (
            self.param in ("default.search", "default.search.exact", "fulltext.search", "fulltext.search.exact")
            and is_works and getattr(settings, "SEARCH_KEYWORDS", True)
        ):
            # The broad works search (search=, its echo fulltext.search, and the
            # deprecated alias default.search) gains keywords as one query, so
            # search= and its OQL echo stay byte-identical (oxjob #1521).
            q = works_keyword_search_query(
                self.value, "exact" if self.param.endswith(".exact") else "default",
                with_fulltext=True,
            )
        elif self.param in ("default.search", "fulltext.search", "text.search"):
            q = full_search_query(self.index, self.value)
        elif self.param in ("default.search.exact", "fulltext.search.exact"):
            # No-stem sibling of the broad search (#364) — the exact target a
            # wildcard on the top-level search must use. Works-only.
            q = full_search_query_exact(self.value)
        elif self.param == "title.search" and self.unique_id == "location_search":
            # Locations title search (oxjob #850): analyzed `title.text` (v3+).
            # Locations docs have no cited_by_count, so skip the citation boost
            # (same reason as the awards display_name.search branch below).
            search_oa = make_search(
                search_terms=self.value, primary_field=self.es_field()
            )
            q = search_oa.primary_match_query()
        elif (
            self.param == "raw_affiliation_strings.search"
            or self.param == "raw_affiliation_strings.search.exact"
            or self.param == "abstract.search"
            or self.param == "abstract.search.exact"
            or self.param == "keyword.search"
            # topics `keywords.search` (oxjob #1307): search the field it names; it used to fall
            # through to the default branch and search topic names instead
            or self.param == "keywords.search"
            or self.param == "description.search"
            or self.param == "title.search"
            or self.param == "title.search.exact"
            # sources: the host organization's name (oxjob #2398), on its analyzed subfield
            or self.param == "host_organization_name.search"
        ):
            search_oa = make_search(
                search_terms=self.value, primary_field=self.es_field()
            )
            q = search_oa.build_query()
        elif self.param == "display_name.search" and self.unique_id == "author_search":
            search_oa = make_search(
                search_terms=self.value,
                is_author_name_query=True,
            )
            q = search_oa.build_query()
        elif self.param == "display_name.search" and self.index == "awards":
            # Awards doesn't have cited_by_count, so skip citation boost
            search_oa = make_search(
                search_terms=self.value,
                primary_field=self.es_field(),
            )
            q = search_oa.primary_match_query()
        elif self.param == "display_name.search.exact":
            search_oa = make_search(
                search_terms=self.value,
                primary_field=self.es_field(),
            )
            q = search_oa.build_query()
        elif self.param == "raw_author_name.search":
            search_oa = make_search(
                search_terms=self.value,
                primary_field="authorships.raw_author_name",
            )
            q = search_oa.build_query()
        elif self.param == "title_and_abstract.search":
            search_oa = make_search(
                search_terms=self.value,
                primary_field="display_name",
                secondary_field="abstract",
                combine_fields=True,
            )
            q = search_oa.build_query()
        elif self.param == "title_and_abstract.search.exact":
            search_oa = make_search(
                search_terms=self.value,
                primary_field="display_name.no_stem",
                secondary_field="abstract.no_stem",
                combine_fields=True,
            )
            q = search_oa.build_query()
        elif self.param == "semantic.search":
            # The filter form ran a kNN on the old in-index vectors through an ES ML model that no longer exists, so
            # every call was an HTML 500 (oxjob #1886). Semantic search is the search.semantic parameter, which runs on
            # the vector index and takes filters alongside it.
            raise APIQueryParamsError(
                "semantic.search is not a filter. For semantic search use the search.semantic parameter, which "
                "works with filters: /works?search.semantic=coral reef bleaching&filter=publication_year:2020"
            )
        else:
            # display_name.search; entity names need no small words (oxjob #3430)
            search_oa = make_search(search_terms=self.value, entity_names=is_name_search_index(self.index))
            q = search_oa.build_query()
        return q

    def validate(self, query):
        # `!` used to be rejected outright here (Casey `e98d0ef`, 2023-04-03, "show error
        # if using not or pipe operator in search" — fail-loudly, since nothing implemented
        # it). oxjob #633 implemented it instead: a LEADING `!` is whole-value negation,
        # handled in `core/filter.py:handle_or_query` (filter door) and
        # `core/shared_view.py` (param door), both of which strip the `!` before building
        # the query — so a leading `!` never reaches this method. A mid-value `!` is
        # escaped to literal text by `escape_undocumented_lucene`, so it needs no error
        # either. Nothing left to reject.
        #
        # Reject unsupported wildcard shapes with friendly messages (oxjob #337):
        # leading `*`/`?` (raw ES parse error) and sub-3-char prefixes (silent literal).
        validate_wildcards(query)
        # Stemmed non-works text has no exact variant: refuse, as OQL does (oxjob #2606).
        refuse_wildcard_on_stemmed_text(self.param, query, self.entity or self.index)
        # #364: a wildcard on a stemmed `.search` field is silently wrong (stemming
        # removes the literal prefix). Require the no-stem `.search.exact` field.
        validate_wildcard_requires_exact(self.param, query, self.index)


class TermField(Field):
    field_type = "string"
    operators = ["eq", "or", "not", "null"]

    def build_terms_query(self, values):
        """
        Build an Elasticsearch terms query (plural) for multiple values.
        More efficient than multiple bool/should queries.
        """
        if self.param in ARXIV_PARAMS:
            # oxjob #2177: an OR list of arXiv ids, each matched as the single value is. The terms path below read
            # them as DOIs, so ids.arxiv:0704.0028|hep-th/9901001 matched nothing (the batch join arXiv users make).
            return Q("bool", should=[self._arxiv_query(v) for v in values], minimum_should_match=1)
        # `null` is a sentinel meaning "this field is missing", not a literal
        # term value. Peel it out of the OR-list and turn it into an exists
        # query, mirroring the single-value handling in build_query(). Without
        # this, `null` lands in the ES `terms` clause as the literal string
        # "null" and silently matches zero docs -- e.g. language:en|null
        # returned the exact same set as language:en, dropping ~20M
        # null-language works with no error. (oxjob #299)
        has_null = any(v == "null" for v in values)
        values = [v for v in values if v != "null"]
        null_query = None
        if has_null:
            # (The old works-only `version` special case — hardcoding
            # `locations.version` — was redundant: works' version field already
            # carries its own custom_es_field, and it broke the
            # locations ENTITY's own bare `version` column. oxjob #850.)
            null_query = ~Q("exists", field=self.es_field().replace("__", "."))

        # Special handling for continents - expand each to country codes and flatten
        if "continent" in self.param:
            all_country_codes = []
            for val in values:
                self.value = val
                country_codes = self.get_country_codes()
                all_country_codes.extend(country_codes)
            # Remove duplicates while preserving order
            formatted_values = list(dict.fromkeys(all_country_codes))
        else:
            # Format all values according to the field type
            formatted_values = []
            for val in values:
                self.value = val
                formatted_val = self._get_formatted_value()
                formatted_values.append(formatted_val)
            if self.param == "keywords.id":
                formatted_values = self._with_surviving_keywords(formatted_values)
            elif self._is_link():
                formatted_values = self._link_forms(formatted_values)

            # For DOI, we need to handle both v1 (full URL) and v2 (short form)
            # DOIs are stored lowercase, so we must lowercase the query values
            if self._is_doi() and not self._doi_on_keyword():
                expanded_values = []
                for val in values:
                    if "doi.org" in val:
                        short_doi = val.replace("https://doi.org/", "").lower()
                        full_doi = val.lower()
                        expanded_values.extend([full_doi, short_doi])
                    else:
                        short_doi = val.lower()
                        full_doi = f"https://doi.org/{val}".lower()
                        expanded_values.extend([short_doi, full_doi])
                # a pasted DOI ending in '.', ',' or ';' also matches without it (oxjob #2201)
                from ids.utils import doi_without_trailing_punctuation
                for short_doi in [v for v in expanded_values if not v.startswith("https://doi.org/")]:
                    stripped = doi_without_trailing_punctuation(short_doi)
                    if stripped:
                        expanded_values.extend([stripped, f"https://doi.org/{stripped}"])
                formatted_values = expanded_values

        terms_query = None
        if values and self._is_doi() and self._doi_on_keyword():
            terms_query = Q("bool", should=[self._doi_keyword_query(v) for v in values], minimum_should_match=1)
        elif values:
            kwargs = {self.es_field(): formatted_values}
            terms_query = Q("terms", **kwargs)
            if self.alias == "ids.doi":  # works: any location's DOI, not just the work's own (oxjob #1573)
                terms_query |= Q("terms", locations_full__doi__lower=formatted_values)
                terms_query |= Q("terms", alias_dois=formatted_values)  # and a registry's alias DOI (oxjob #2957)

        # Combine the literal-value terms clause with the null/missing clause.
        if terms_query is not None and null_query is not None:
            return Q("bool", should=[terms_query, null_query], minimum_should_match=1)
        if null_query is not None:
            return null_query
        return terms_query

    @staticmethod
    def _strip_openalex_prefix(value, *entity_prefixes):
        """Reduce a canonical entity URL or short form to its bare ES-indexed code.

        Strips a leading ``https://openalex.org/`` and then a single leading entity
        prefix (e.g. ``languages/``, ``countries/``, ``domains/``). This mirrors the
        long-standing keywords/license normalization (which strips the host FIRST) and
        is the fix for the canonical-id round-trip bug (#275): the old
        ``.replace("languages/", "")`` removed the substring but left the
        ``https://openalex.org`` host on, so the canonical id a user copies off an
        entity page matched zero docs.
        """
        if value.startswith("https://openalex.org/"):
            value = value[len("https://openalex.org/"):]
        for prefix in entity_prefixes:
            if value.startswith(prefix):
                return value[len(prefix):]
        return value

    @staticmethod
    def _normalize_sdg_value(value):
        """Normalize any accepted SDG filter form to the ES-indexed metadata URL.

        SDGs are indexed as ``https://metadata.un.org/sdg/N`` (NOT a bare code or an
        openalex.org URL), so the canonical ``https://openalex.org/sdgs/N`` a user
        copies from /sdgs/N must be *rewritten*, not merely stripped (#275). Accepts
        the bare number, ``sdgs/N``, the canonical openalex URL, and the already-indexed
        metadata URL.
        """
        if value.startswith("https://metadata.un.org/sdg/"):
            return value
        number = TermField._strip_openalex_prefix(value, "sdgs/")
        if number.isdigit():
            return f"https://metadata.un.org/sdg/{number}"
        return value

    # Works params holding a link type's short key (`subwork`, `retraction`): parent_works.relationship, its new
    # name parent_works.link_type (oxjob #2481) and pull_notice_works.link_type (oxjob #2264).
    LINK_TYPE_KEY_PARAMS = ("parent_works.relationship", "parent_works.link_type", "pull_notice_works.link_type")

    # Works params whose ES value is a closed vocabulary's full id,
    # https://openalex.org/<segment>/<slug>: study designs (oxjob #1312).
    FULL_URL_VOCAB_SEGMENTS = {
        "study_designs.id": "study-designs",
    }

    @staticmethod
    def _expand_vocab_id(value, segment):
        """Normalize any accepted form of a closed-vocabulary id to the ES-indexed full URL.

        The bare slug the GUI sends (``meta-analysis``) and the short id
        (``study-designs/meta-analysis``) are *expanded*, in any case, the reverse of the
        strip the bare-code vocabularies need. ``null`` passes through for the
        missing-value filter.
        """
        if value == "null":
            return value
        slug = value.strip().lower()
        for prefix in ("https://openalex.org/", f"{segment}/"):
            if slug.startswith(prefix):
                slug = slug[len(prefix):]
        return f"https://openalex.org/{segment}/{slug}"

    def _normalize_term_value(self, value):
        """Normalize a filter value to its ES-indexed form for `build_query`.

        For the params whose canonical id URL must be reduced — SDG (→ the indexed
        ``metadata.un.org`` URL), language / type / source-type / country (→ bare
        code), domain / field / subfield (→ bare number; the query builder re-wraps
        to the full URL), keywords / license (→ bare slug) — strip the leading
        ``https://openalex.org/`` + entity prefix a user copies off an entity page,
        so it round-trips as a filter value (#275). Params not listed are returned
        unchanged.

        A leading ``!`` negation marker is preserved (``!null`` is left intact), so
        the negated path round-trips too without each negation branch re-normalizing.
        This is the single source of value normalization for build_query's positive
        AND negated paths; the OR path uses the parallel switch in
        `_get_formatted_value` (which targets the full-URL form ES indexes for the
        terms query, so it can't simply share this one).
        """
        if value == "!null":
            return value
        neg = ""
        if value.startswith("!"):
            neg, value = "!", value[1:]
        if self._is_issn_param():
            from ids.utils import canonical_issn
            value = canonical_issn(value) or value
        elif self.param in self.ISBN_PARAMS and value != "null":
            # oxjob #3090: any ISBN form (hyphens, ISBN-10) reads as the stored 13 digits; an invalid one matches nothing
            from ids.utils import canonical_isbn
            value = canonical_isbn(value) or value
        elif self.param in ("topics.id", "topic_share.id") and value != "null":
            value = self._topic_id_url(value)
        elif self.param == "sustainable_development_goals.id":
            value = self._normalize_sdg_value(value)
        elif self.param in self.FULL_URL_VOCAB_SEGMENTS:
            value = self._expand_vocab_id(value, self.FULL_URL_VOCAB_SEGMENTS[self.param])
        elif self.param == "language":
            value = self._strip_openalex_prefix(value, "languages/")
        elif self.param in self.LINK_TYPE_KEY_PARAMS:
            # oxjob #2065: the work holds the short key (`subwork`), as `type` does; either id form
            # (relationships/ or its new name link-types/, oxjob #2481) gives the key
            value = self._strip_openalex_prefix(value, "relationships/", "link-types/")
            if self.param in PARENT_LINK_TYPE_PARAMS and value != "null":
                # oxjob #2724: volume reads as subwork; part answers a 400 naming subwork and component
                value = parent_link_type_key(value)
        elif self.param == "authorships.author.type":
            # oxjob #2437: each authorship's author holds the bare slug (`software-agent`)
            value = self._strip_openalex_prefix(value, "author-types/")
        elif (
            self.param == "type"
            or self.param == "last_known_institution.type"
            or self.param == "authorships.institutions.type"
        ):
            value = self._strip_openalex_prefix(
                value,
                "work-types/",
                "institution-types/",
                "source-types/",
                "author-types/",  # authors `type` (oxjob #2437)
                "types/",
            )
        elif (
            self.param == "primary_location.source.type"
            or self.param == "locations.source.type"
        ):
            value = self._strip_openalex_prefix(value, "source-types/").replace(
                "%20", " "
            )
        elif "country_code" in self.param or "countries" in self.param:
            value = self._strip_openalex_prefix(value, "countries/")
        elif "domain" in self.param:
            value = self._strip_openalex_prefix(value, "domains/")
        elif "field" in self.param and "subfield" not in self.param:
            value = self._strip_openalex_prefix(value, "fields/")
        elif "subfield" in self.param:
            value = self._strip_openalex_prefix(value, "subfields/")
        elif self.param == "keywords.id":
            # Every keyword id is a lower-case slug, as /keywords/<slug> reads it (oxjob #2903).
            value = self._strip_openalex_prefix(value.lower(), "keywords/")
        elif (
            self.param
            and self.param.endswith("license_id")
            or self.param.endswith("license")
        ):
            value = self._strip_openalex_prefix(value, "licenses/")
        return neg + value

    ISBN_PARAMS = ("ids.isbn", "isbn")  # works: a book's ISBN-13s (oxjob #3090)

    def _is_issn_param(self):
        """Sources' issn and issn_l, works' primary_location / locations / best_oa_location .source.issn: each value
        is read in the stored form, so 01406736 and 0140–6736 find what 0140-6736 finds (oxjob #3042)."""
        return self.param.rsplit(".", 1)[-1] in ("issn", "issn_l")

    def _get_formatted_value(self):
        """
        Get the formatted value for a single term, handling all the special cases.
        Returns the value that would be used in the term query.
        """
        id_params = [
            "affiliations.institution.ror",
            "author.orcid",
            "authorships.author.orcid",
            "authorships.institutions.ror",
            "doi",
            "ids.pmid",
            "ids.pmcid",
            "institutions.ror",
            "issn",
            "orcid",
            "openalex_id",
            "pmid",
            "pmcid",
            "authorships.raw_orcid",
            "recipients.ror",
            "ror",
            "wikidata_id",
        ]

        # Apply the same transformations as in build_query. Each strips a LEADING
        # https://openalex.org/ + entity prefix (via _strip_openalex_prefix) so the
        # canonical id copied off an entity page round-trips as a filter value (#275).
        if self._is_issn_param():
            from ids.utils import canonical_issn
            return canonical_issn(self.value) or self.value
        elif self.param in self.ISBN_PARAMS:
            from ids.utils import canonical_isbn  # oxjob #3090, as _normalize_term_value
            return canonical_isbn(self.value) or self.value
        elif self.param == "sustainable_development_goals.id":
            return self._normalize_sdg_value(self.value)
        elif self.param in self.FULL_URL_VOCAB_SEGMENTS:
            return self._expand_vocab_id(self.value, self.FULL_URL_VOCAB_SEGMENTS[self.param])
        elif self.param == "language":
            return self._strip_openalex_prefix(self.value, "languages/").lower()
        elif self.param in self.LINK_TYPE_KEY_PARAMS:
            key = self._strip_openalex_prefix(self.value, "relationships/", "link-types/")
            # oxjob #2724: the same reading of volume and part as build_query's
            return parent_link_type_key(key) if self.param in PARENT_LINK_TYPE_PARAMS else key
        elif self.param == "authorships.author.type":
            return self._strip_openalex_prefix(self.value, "author-types/")
        elif self.param == "type" or self.param == "last_known_institution.type":
            return self._strip_openalex_prefix(
                self.value,
                "work-types/",
                "institution-types/",
                "source-types/",
                "author-types/",  # authors `type` (oxjob #2437)
                "types/",
            )
        elif (
            self.param == "primary_location.source.type"
            or self.param == "locations.source.type"
        ):
            return self._strip_openalex_prefix(self.value, "source-types/").replace(
                "%20", " "
            )
        elif "country_code" in self.param or "countries" in self.param:
            return self._strip_openalex_prefix(self.value, "countries/")
        elif self.param == "keywords.id":
            # A lower-case slug, as in _normalize_term_value (oxjob #2903).
            return f"https://openalex.org/keywords/{self._strip_openalex_prefix(self.value.lower(), 'keywords/')}"
        elif (
            self.param
            and self.param.endswith("license_id")
            or self.param.endswith("license")
        ):
            # Full-URL license IDs are a works-index convention (all its license
            # params target `*license_id.keyword`). The locations entity's
            # `license` field stores the bare short code (`cc-by`) — converting
            # its values to full URLs matched nothing (oxjob #850).
            if "license_id" not in self.es_field():
                return self._strip_openalex_prefix(self.value, "licenses/")
            if self.value.startswith("https://openalex.org/licenses/"):
                return self.value
            elif self.value.startswith("licenses/"):
                return f"https://openalex.org/{self.value}"
            else:
                return f"https://openalex.org/licenses/{self.value}"
        elif self.param == "id":
            if "keywords/" in self.value and not self.value.startswith(
                "https://openalex.org/"
            ):
                return f"https://openalex.org/{self.value}"
        elif self.param == "doi":
            if "doi.org" in self.value:
                return self.value.lower()
            else:
                return f"https://doi.org/{self.value}".lower()
        elif self.param == "display_name":
            return self.value
        elif self.param == "topics.id" or self.param == "topic_share.id":
            return self._topic_id_url(self.value)
        elif (
            self.param == "topics.domain.id"
            or self.param == "primary_topic.domain.id"
            or self.param == "domain.id"
        ):
            if self.value.startswith("https://openalex.org/domains/"):
                return self.value
            elif self.value.startswith("domains/"):
                return f"https://openalex.org/{self.value}"
            else:
                return f"https://openalex.org/domains/{self.value}"
        elif (
            self.param == "topics.field.id"
            or self.param == "primary_topic.field.id"
            or self.param == "field.id"
            or self.param == "fields.id"  # a domain's fields (oxjob #3353)
        ):
            if self.value.startswith("https://openalex.org/fields/"):
                return self.value
            elif self.value.startswith("fields/"):
                return f"https://openalex.org/{self.value}"
            else:
                return f"https://openalex.org/fields/{self.value}"
        elif (
            self.param == "topics.subfield.id"
            or self.param == "primary_topic.subfield.id"
            or self.param == "subfield.id"
            or self.param == "subfields.id"  # a field's subfields (oxjob #3353)
        ):
            if self.value.startswith("https://openalex.org/subfields/"):
                return self.value
            elif self.value.startswith("subfields/"):
                return f"https://openalex.org/{self.value}"
            else:
                return f"https://openalex.org/subfields/{self.value}"
        elif self.param in id_params:
            formatted_id = self.format_id()
            if formatted_id is None:
                raise APIQueryParamsError(
                    f"{self.value} is not a valid ID for {self.param}"
                )
            return formatted_id

        return self.value

    def build_query(self):
        id_params = [
            "affiliations.institution.ror",
            "author.orcid",
            "authorships.author.orcid",
            "authorships.institutions.ror",
            "doi",
            "ids.pmid",
            "ids.pmcid",
            "institutions.ror",
            "issn",
            "orcid",
            "openalex_id",
            "pmid",
            "pmcid",
            "authorships.raw_orcid",
            "recipients.ror",
            "ror",
            "wikidata_id",
        ]
        # Normalize the value to its ES-indexed form up front — strips the canonical
        # https://openalex.org/<kind>/ prefix a user copies off an entity page (#275),
        # for the positive AND negated (!) paths alike (the marker is preserved). One
        # source of truth so the paths can't drift — the bug class that broke
        # SDG/language/type/country/domain/field/subfield round-trips to begin with.
        self.value = self._normalize_term_value(self.value)
        if self.param in (
            "authorships.institutions.country_code",
            "authorships.institutions.ror",
            "authorships.institutions.type",
        ):
            field_name = self.es_field().replace("__", ".")
            if self.value == "null":
                q = ~Q("exists", field=field_name)
            elif self.value == "!null":
                q = Q("exists", field=field_name)
            elif self.value.startswith("!"):
                query = self.value[1:]
                if self.param == "authorships.institutions.ror" and "ror.org" not in query:
                    query = f"https://ror.org/{query}"
                q = ~Q("term", **{field_name: query})
            else:
                if self.param == "authorships.institutions.ror" and "ror.org" not in self.value:
                    self.value = f"https://ror.org/{self.value}"
                q = Q("term", **{field_name: self.value})
            return q
        elif self.param == "id":
            if "keywords/" in self.value and not self.value.startswith(
                "https://openalex.org/"
            ):
                self.value = f"https://openalex.org/{self.value}"
        if self.param in ARXIV_PARAMS:
            if self.value in ("null", "!null"):  # no arXiv id / any arXiv id, as has_arxiv reads it
                q = Q("exists", field="ids.arxiv")
                return ~q if self.value == "null" else q
            neg = self.value.startswith("!")
            q = self._arxiv_query(self.value[1:] if neg else self.value)
            return ~q if neg else q
        if self.value == "null":
            # (Works' `version` no longer needs a special case here — its
            # custom_es_field covers it; the hardcode broke the
            # locations entity's bare `version` column. oxjob #850.)
            field_name = self.es_field()
            field_name = field_name.replace("__", ".")
            q = ~Q("exists", field=field_name)
            return q
        elif self.value == "!null":
            field_name = self.es_field()
            field_name = field_name.replace("__", ".")
            q = Q("exists", field=field_name)
        elif self.param == "doi_starts_with":
            if "https://doi.org" in self.value:
                raise APIQueryParamsError("Enter DOI in short format such as 10.12")
            if len(self.value) < 3:
                raise APIQueryParamsError(
                    "Enter more than 3 characters to use this filter. Such as 10.12"
                )
            query = f"https://doi.org/{self.value}"
            kwargs = {self.es_field(): query}
            q = Q("prefix", **kwargs)
        elif self.param == "scopus":
            # a search against the ids.scopus field should give the correct result
            from ids.utils import normalize_scopus

            scopus = normalize_scopus(self.value)
            q = Q("match", **{"ids.scopus": scopus})
        elif self.value.startswith("!") and self._is_doi():
            # Same DOI forms as the positive path; the plain term below matched only the short form, which is
            # never stored, so `doi:!10.x/y` excluded nothing (oxjob #1573)
            q = ~self._doi_query(self.value[1:])
        elif self.value.startswith("!") and self.param in ("pmid", "ids.pmid", "pmcid", "ids.pmcid"):
            # the positive path's query, negated: `pmid:!123` was a term on the bare digits, never stored (oxjob #1862, #2155)
            q = ~self._pubmed_id_query(self.value[1:])
        elif self.value.startswith("!"):
            query = self.value[1:]
            if (
                self.param
                in [
                    "affiliations.institution.ror",
                    "authorships.institutions.ror",
                    "institutions.ror",
                    "recipients.ror",
                    "ror",
                ]
                and "ror.org" not in self.value
            ):
                query = f"https://ror.org/{query}"
            kwargs = {self.es_field(): query}
            if "continent" in self.param:
                country_codes = self.get_country_codes()
                q = ~Q("terms", **{self.es_field(): country_codes})
            elif (
                self.param == "topics.domain.id"
                or self.param == "primary_topic.domain.id"
                or self.param == "domain.id"
            ):
                formatted_version = f"https://openalex.org/domains/{query}"
                kwargs_new_format = {self.es_field(): formatted_version}
                kwargs_old_format = {self.es_field(): query}
                q = ~(Q("term", **kwargs_new_format) | Q("term", **kwargs_old_format))
            elif (
                self.param == "topics.field.id"
                or self.param == "primary_topic.field.id"
                or self.param == "field.id"
                or self.param == "fields.id"
            or self.param == "fields.id"  # a domain's fields (oxjob #3353)
            ):
                formatted_version = f"https://openalex.org/fields/{query}"
                kwargs_new_format = {self.es_field(): formatted_version}
                kwargs_old_format = {self.es_field(): query}
                q = ~(Q("term", **kwargs_new_format) | Q("term", **kwargs_old_format))
            elif (
                self.param == "topics.subfield.id"
                or self.param == "primary_topic.subfield.id"
                or self.param == "subfield.id"
                or self.param == "subfields.id"
            or self.param == "subfields.id"  # a field's subfields (oxjob #3353)
            ):
                formatted_version = f"https://openalex.org/subfields/{query}"
                kwargs_new_format = {self.es_field(): formatted_version}
                kwargs_old_format = {self.es_field(): query}
                q = ~(Q("term", **kwargs_new_format) | Q("term", **kwargs_old_format))
            elif self.param == "keywords.id":
                q = ~self._keyword_query(query)
            elif self._is_link():
                q = ~self._link_query(query)
            elif (
                self.param
                and self.param.endswith("license_id")
                or self.param.endswith("license")
            ):
                # Bare-code license fields (locations entity) negate the code
                # as-is; only `*license_id*` es fields hold full URLs (#850).
                if "license_id" in self.es_field():
                    query = f"https://openalex.org/licenses/{query}"
                kwargs = {self.es_field(): query}
                q = ~Q("term", **kwargs)
            else:
                q = ~Q("term", **kwargs)
            return q
        elif self.param == "display_name":
            kwargs = {self.es_field(): self.value}
            q = Q("match", **kwargs)
        elif "continent" in self.param:
            country_codes = self.get_country_codes()
            kwargs = {self.es_field(): country_codes}
            q = Q("terms", **kwargs)
        elif self.param == "language":
            kwargs = {self.es_field(): self.value.lower()}
            q = Q("term", **kwargs)
        elif (
            self.param == "topics.domain.id"
            or self.param == "primary_topic.domain.id"
            or self.param == "domain.id"
        ):
            formatted_version = f"https://openalex.org/domains/{self.value}"
            kwargs_new_format = {self.es_field(): formatted_version}
            kwargs_old_format = {self.es_field(): self.value}
            q = Q("term", **kwargs_new_format) | Q("term", **kwargs_old_format)
        elif (
            self.param == "topics.field.id"
            or self.param == "primary_topic.field.id"
            or self.param == "field.id"
            or self.param == "fields.id"  # a domain's fields (oxjob #3353)
        ):
            formatted_version = f"https://openalex.org/fields/{self.value}"
            kwargs_new_format = {self.es_field(): formatted_version}
            kwargs_old_format = {self.es_field(): self.value}
            q = Q("term", **kwargs_new_format) | Q("term", **kwargs_old_format)
        elif (
            self.param == "topics.subfield.id"
            or self.param == "primary_topic.subfield.id"
            or self.param == "subfield.id"
            or self.param == "subfields.id"  # a field's subfields (oxjob #3353)
        ):
            formatted_version = f"https://openalex.org/subfields/{self.value}"
            kwargs_new_format = {self.es_field(): formatted_version}
            kwargs_old_format = {self.es_field(): self.value}
            q = Q("term", **kwargs_new_format) | Q("term", **kwargs_old_format)
        elif self.param == "keywords.id":
            q = self._keyword_query(self.value)
        elif self._is_link():
            q = self._link_query(self.value)
        elif (
            self.param
            and self.param.endswith("license_id")
            or self.param.endswith("license")
        ):
            # Bare-code license fields (locations entity) term on the code
            # as-is; only `*license_id*` es fields hold full URLs (#850).
            if "license_id" in self.es_field():
                formatted_version = f"https://openalex.org/licenses/{self.value}"
            else:
                formatted_version = self.value
            kwargs = {self.es_field(): formatted_version}
            q = Q("term", **kwargs)
        elif self._is_doi():
            q = self._doi_query(self.value)
        elif self.param in ("pmid", "ids.pmid", "pmcid", "ids.pmcid"):
            q = self._pubmed_id_query(self.value)
        elif self.param in id_params:
            formatted_id = self.format_id()
            if formatted_id is None:
                raise APIQueryParamsError(
                    f"{self.value} is not a valid ID for {self.param}"
                )
            kwargs = {self.es_field(): formatted_id}
            q = Q("term", **kwargs)
        else:
            kwargs = {self.es_field(): self.value}
            q = Q("term", **kwargs)
        return q

    def _keyword_query(self, slug):
        """`term` on one keyword id; a retired id also matches the keyword it was merged into (oxjob #3902)."""
        urls = self._with_surviving_keywords([f"https://openalex.org/keywords/{slug}"])
        return Q("term", **{self.es_field(): urls[0]}) if len(urls) == 1 else Q("terms", **{self.es_field(): urls})

    @staticmethod
    def _with_surviving_keywords(urls):
        """`urls` (full keyword ids) plus the survivor of each retired one among them."""
        survivors = [f"https://openalex.org/keywords/{s}" for s in map(surviving_keyword, urls) if s]
        return urls + [u for u in dict.fromkeys(survivors) if u not in urls]

    @staticmethod
    def _topic_id_url(value):
        """https://openalex.org/T<n> for T<n>, t<n> or the full URL: the form every index stores
        (authors / institutions topic_share.id are case-sensitive keywords). A full URL used to leave
        the query unset (an HTML 500) and !T<n> excluded nothing (oxjob #1901). T<n> with text after it is a
        400, not T<n> (oxjob #2075)."""
        short_id = strict_openalex_id(value)
        return ID_URL_PREFIX + short_id if short_id else value

    def _is_link(self):
        """works' primary_location / locations / best_oa_location .landing_page_url"""
        return self.param.rsplit(".", 1)[-1] == "landing_page_url"

    @staticmethod
    def _link_forms(urls):
        """Each web link as typed, with https and with http; anything else unchanged. Both open the same page, and the
        index holds whichever its record gave: arXiv's own pages print https, 2.8M of its works hold http, so a link
        copied from arXiv found nothing (oxjob #4160)."""
        forms = []
        for url in urls:
            forms.append(url)
            scheme, sep, rest = url.partition("://")
            if sep and scheme.lower() in ("http", "https"):
                forms += [f"https://{rest}", f"http://{rest}"]
        return list(dict.fromkeys(forms))

    def _link_query(self, url):
        forms = self._link_forms([url])
        return Q("term", **{self.es_field(): url}) if len(forms) == 1 else Q("terms", **{self.es_field(): forms})

    def _is_doi(self):
        return self.param == "doi"

    def _doi_on_keyword(self):
        """The DOI sits in a raw keyword field that keeps each record's own spelling (awards
        `doi.keyword`), not in a lowercased `.lower` one."""
        return self.es_field().endswith(".keyword")

    def _doi_keyword_query(self, value):
        """A DOI on a raw keyword field: https://doi.org/, http://dx.doi.org/ or bare, any case
        (oxjob #1901). The awards `doi` text field it used to query never matched a whole DOI."""
        from ids.utils import normalize_doi

        bare = normalize_doi(value, return_none_if_error=True) or value.strip()
        forms = (bare, f"https://doi.org/{bare}", f"http://dx.doi.org/{bare}")
        return Q("bool", should=[Q("term", **{self.es_field(): {"value": v, "case_insensitive": True}})
                                 for v in forms], minimum_should_match=1)

    def _arxiv_query(self, value):
        """filter=ids.arxiv:<id>: the work holding arXiv's DOI record 10.48550/arxiv.<id>, served or on a location, as
        /works/arxiv:<id> answers (oxjob #2157; ~4.4K requests a day answered 400). Takes any form /works/ takes, and
        arXiv's DOI. Also a work holding only an arXiv abs/pdf page for the id, as the lookup does: 38,596 arXiv works
        carry no arXiv DOI anywhere (oxjob #2177, 21 Nov 2026). And the work's own ids.arxiv, served since 22 Nov
        (oxjob #2177)."""
        from ids.utils import arxiv_copy_urls, arxiv_doi, arxiv_form, normalize_arxiv

        text = value.strip()
        doi_form = re.match(r"(?:doi:\s*|(?:https?:/{1,2})?(?:dx\.)?doi\.org/)?10\.48550/arxiv\.(.+)$", text, re.I)
        arxiv_id = normalize_arxiv(doi_form.group(1) if doi_form else (arxiv_form(text) or text))
        if not arxiv_id:
            raise APIQueryParamsError(
                f"{value} is not an arXiv id for {self.param}; use e.g. 2305.18290 or hep-th/9901001")
        return (Q("term", ids__arxiv__lower=f"https://arxiv.org/abs/{arxiv_id}")
                | self._doi_query(arxiv_doi(arxiv_id))
                | Q("terms", locations_full__landing_page_url=arxiv_copy_urls(arxiv_id)))

    def _doi_query(self, value):
        # Special handling for DOI to support both data versions:
        # v1: stores full URL like "https://doi.org/10.1590/..."
        # v2: stores short form like "10.1590/..."
        # DOIs are stored lowercase, so we must lowercase the query value
        if self._doi_on_keyword():
            return self._doi_keyword_query(value)
        from ids.utils import normalize_doi

        clean = normalize_doi(value, return_none_if_error=True)
        if clean:  # DOI:, doi:, http://dx.doi.org/, doi.org/: all the same DOI (oxjob #2157)
            short_doi, full_doi = clean, f"https://doi.org/{clean}"
        elif "doi.org" in value:
            short_doi = value.replace("https://doi.org/", "").lower()
            full_doi = value.lower()
        else:
            short_doi = value.lower()
            full_doi = f"https://doi.org/{value}".lower()
        from ids.utils import doi_without_trailing_punctuation

        # A pasted DOI that ends in '.', ',' or ';' also matches without it; a few real DOIs end in '.', so the
        # DOI as typed still matches (oxjob #2201).
        forms = [(short_doi, full_doi)]
        stripped = doi_without_trailing_punctuation(short_doi)
        if stripped:
            forms.append((stripped, f"https://doi.org/{stripped}"))
        q = None
        for short_doi, full_doi in forms:
            one = Q("term", **{self.es_field(): full_doi}) | Q("term", **{self.es_field(): short_doi})
            if self.alias == "ids.doi":  # works also match any location's DOI (the full URL form, oxjob #1573)
                one |= Q("term", locations_full__doi__lower=full_doi)
                # and an alias DOI: another language version or format the registry gave the work's publication its
                # own DOI for (the EU Publications Office), stored on the work in the internal field alias_dois as a
                # full lowercase URL (walden sync_works, oxjob #2957)
                one |= Q("term", alias_dois=full_doi)
            q = one if q is None else q | one
        return q

    def es_field(self) -> str:
        if self.custom_es_field:
            field = self.custom_es_field
        elif self.alias:
            field = self.alias.replace(".", "__") + "__lower"
        elif "." in self.param:
            field = self.param.replace(".", "__") + "__lower"
        else:
            field = self.param + "__lower"
        return field

    def format_id(self):
        if self.param == "doi" and "doi.org" not in self.value:
            formatted = f"https://doi.org/{self.value}"
        elif (
            self.param == "pmid" or self.param == "ids.pmid"
        ) and "pubmed.ncbi.nlm.nih.gov" not in self.value:
            pmid = re.sub(r"^pmid:\s*", "", self.value.strip(), flags=re.I)  # PMID:123 = 123 (oxjob #2157)
            formatted = f"https://pubmed.ncbi.nlm.nih.gov/{pmid}"
        elif self.param == "pmcid" or self.param == "ids.pmcid":
            formatted = self._pmcid_url(self.value)
        elif (
            self.param in ["author.orcid", "authorships.author.orcid", "orcid", "authorships.raw_orcid"]
            and "orcid.org" not in self.value
        ):
            formatted = f"https://orcid.org/{self.value}"
        elif self.param == "openalex_id":
            formatted = get_full_openalex_id(self.value, strict=True)
        elif (
            self.param
            in [
                "affiliations.institution.ror",
                "authorships.institutions.ror",
                "institutions.ror",
                "recipients.ror",
                "ror",
            ]
            and "ror.org" not in self.value
        ):
            formatted = f"https://ror.org/{self.value}"
        elif self.param == "wikidata_id" and "wikidata.org" not in self.value:
            if self.unique_id and self.unique_id == "wikidata_entity":
                formatted = f"https://www.wikidata.org/entity/{self.value}"
            else:
                formatted = f"https://www.wikidata.org/wiki/{self.value}"
        else:
            formatted = self.value
        return formatted

    def _pubmed_id_query(self, value):
        """The work serving this PMID / PMCID, in the stored URL form, so `pmid:!123` excludes it too (it was a term on
        the bare digits, never stored, oxjob #2155). Only the served id: a PubMed / PMC copy a work merely holds is no
        evidence the work is that article (oxjob #2155, 11 Nov: about 1 in 5 held PMIDs and 1 in 15 held PMC copies are
        another article per NCBI), so those stay 404 until the record sits on its own work (oxjob #2167)."""
        self.value = value
        return Q("term", **{self.es_field(): self.format_id()})

    @staticmethod
    def _pmcid_url(value):
        """Works serve ids.pmcid in the legacy digits form, which /works/pmcid: also builds (oxjob #1862), so
        PMC1078728, 1078728, PMC1078728.2 and either NCBI URL all become .../pmc/articles/1078728."""
        from ids.utils import normalize_pmcid

        digits = normalize_pmcid(value)
        return f"https://www.ncbi.nlm.nih.gov/pmc/articles/{digits}" if digits else value

    def get_country_codes(self):
        if self.value.startswith("!"):
            continent = self.value[1:].lower().strip()
        else:
            continent = self.value.lower().strip()
        if (
            continent not in CONTINENT_PARAMS.keys()
            and continent.upper() not in CONTINENT_PARAMS.values()
        ):
            params = list(CONTINENT_PARAMS.keys()) + list(CONTINENT_PARAMS.values())
            raise APIQueryParamsError(
                f"Value for {self.param} must be one of {', '.join(params)}."
            )
        if continent == "africa" or continent.upper() == CONTINENT_PARAMS["africa"]:
            country_codes = [
                c["country_code"] for c in country_list.COUNTRIES_BY_CONTINENT["Africa"]
            ]
        elif (
            continent == "antarctica"
            or continent.upper() == CONTINENT_PARAMS["antarctica"]
        ):
            country_codes = [
                c["country_code"]
                for c in country_list.COUNTRIES_BY_CONTINENT["Antarctica"]
            ]
        elif continent == "asia" or continent.upper() == CONTINENT_PARAMS["asia"]:
            country_codes = [
                c["country_code"] for c in country_list.COUNTRIES_BY_CONTINENT["Asia"]
            ]
        elif continent == "europe" or continent.upper() == CONTINENT_PARAMS["europe"]:
            country_codes = [
                c["country_code"] for c in country_list.COUNTRIES_BY_CONTINENT["Europe"]
            ]
        elif (
            continent == "north_america"
            or continent.upper() == CONTINENT_PARAMS["north_america"]
        ):
            country_codes = [
                c["country_code"]
                for c in country_list.COUNTRIES_BY_CONTINENT["North America"]
            ]
        elif continent == "oceania" or continent.upper() == CONTINENT_PARAMS["oceania"]:
            country_codes = [
                c["country_code"]
                for c in country_list.COUNTRIES_BY_CONTINENT["Oceania"]
            ]
        elif (
            continent == "south_america"
            or continent.upper() == CONTINENT_PARAMS["south_america"]
        ):
            country_codes = [
                c["country_code"]
                for c in country_list.COUNTRIES_BY_CONTINENT["South America"]
            ]
        else:
            country_codes = []
        return country_codes

    def validate_version(self):
        if self.value.startswith("!"):
            value = self.value[1:]
        else:
            value = self.value
        lower_case_versions = [v.lower() for v in VERSIONS]
        if value.lower() not in lower_case_versions:
            raise APIQueryParamsError(
                f"Value for {self.param} must be one of {', '.join(VERSIONS)}."
            )
        if value.lower() == "null":
            version = "null"
        elif value.lower() == "submittedversion":
            version = "submittedVersion"
        elif value.lower() == "acceptedversion":
            version = "acceptedVersion"
        elif value.lower() == "publishedversion":
            version = "publishedVersion"
        else:
            version = value
        return version


class DoiTermField(TermField):
    """A DOI the index holds bare and the API serves as https://doi.org/... (awards `funder.doi`, funders `ids.doi`): the
    filter takes the bare DOI, the served URL, http://dx.doi.org/ or doi:, in any case, alone, negated or in an OR list, as
    awards `doi` does. The served URL used to match nothing."""

    def _is_doi(self):
        return True

    def _doi_on_keyword(self):
        return True


class BestOpenVersionField(TermField):
    """`best_open_version`: the version of the work's best open copy, at least as good as asked. The
    filter and its group_by both read VERSIONS (oxjob #2140; the filter read every location, so
    closed works matched). Keeps TermField's type and operators."""

    VERSIONS = {  # value -> the best_oa_location.version values it admits
        "any": ["submittedVersion", "acceptedVersion", "publishedVersion"],
        "acceptedOrPublished": ["acceptedVersion", "publishedVersion"],
        "published": ["publishedVersion"],
    }

    def _versions(self, value):
        for key, versions in self.VERSIONS.items():
            if key.lower() == value.lower():
                return versions
        raise APIQueryParamsError(
            f"Value for {self.param} must be one of {', '.join(self.VERSIONS)} and not {value}."
        )

    def build_query(self):
        if self.value in ("null", "!null"):
            return super().build_query()
        q = self.build_terms_query([self.value.lstrip("!")])
        return ~q if self.value.startswith("!") else q

    def build_terms_query(self, values):
        wanted = {v for value in values if value != "null" for v in self._versions(value)}
        versions = [v for v in self.VERSIONS["any"] if v in wanted]  # one order for every path
        q = Q("terms", **{self.es_field(): versions}) if versions else None
        if "null" in values:
            missing = ~Q("exists", field=self.es_field())
            q = missing if q is None else q | missing
        return q


class TextTermField(TermField):
    """A string filter on a text field that has no keyword copy (awards lead_investigator names,
    oxjob #1901). A term query on it never matched: the index holds the analyzed words ("hayashi"),
    not the value ("Hayashi"), so family_name:Hayashi answered 0. The value matches as a phrase,
    so case doesn't matter and "Kent State University" finds that affiliation. It keeps the string
    type and operators of a TermField; the query is PhraseField's."""

    build_query = PhraseField.build_query

    def build_terms_query(self, values):
        clauses = []
        for v in values:
            self.value = v
            clauses.append(self.build_query())
        return Q("bool", should=clauses, minimum_should_match=1)


class RorTermField(TextTermField):
    """A ROR filter on a field that stores full ROR URLs: a bare ROR id (`021nxhr62`) or `ror.org/...` reads as
    https://ror.org/<id>, as the works filters' RORs do. The query is TextTermField's phrase, so it matches whether the
    index maps the field as keyword or, by dynamic mapping, as text (awards' funder.ror_id; oxjob #2373)."""

    def build_query(self):
        neg, bare = ("!", self.value[1:]) if self.value.startswith("!") else ("", self.value)
        m = re.fullmatch(r"(?:(?:https?://)?(?:www\.)?ror\.org/)?(0[0-9a-z]{6}[0-9]{2})/?", bare.strip().lower())
        if m:
            bare = "https://ror.org/" + m.group(1)
        self.value = neg + bare
        return super().build_query()


class OpenAlexURLTermField(TermField):
    """A string filter on a keyword that stores full OpenAlex URLs: a bare short id (`G123`) reads as
    its URL, as on an OpenAlexIDField (oxjob #2140; it matched nothing). Keeps TermField's type and
    operators, so /properties is unchanged. A merged-away ID also matches its winner, as on an
    OpenAlexIDField (core.merged_ids): `/awards?filter=id:<redirected award>` finds the surviving award."""

    def _normalize_term_value(self, value):
        neg, bare = ("!", value[1:]) if value.startswith("!") else ("", value)
        short_id = strict_openalex_id(bare)  # an ID with text after it is a 400, not the ID (oxjob #2075)
        if short_id:
            bare = ID_URL_PREFIX + short_id
        return super()._normalize_term_value(neg + bare)

    def build_query(self):
        neg, bare = ("!", self.value[1:]) if self.value.startswith("!") else ("", self.value)
        ids = with_winners([self._normalize_term_value(bare)])
        if len(ids) == 1:  # not merged (or not an ID): TermField's query, unchanged
            return super().build_query()
        q = Q("terms", **{self.es_field(): ids})
        return ~q if neg else q

    def build_terms_query(self, values):  # the OR path
        return super().build_terms_query(with_winners([self._normalize_term_value(v) for v in values]))

    def _get_formatted_value(self):  # the OR path; build_query normalizes on its own
        self.value = self._normalize_term_value(self.value)
        return super()._get_formatted_value()


class OrcidField(TermField):
    """An ORCID filter that matches the primary OR any observed ORCID.

    Authors (oxjob #1267): a profile's `ids.observed_orcids` array holds every
    ORCID ever seen attached to it, with the primary `ids.orcid` always element
    0. Works (oxjob #1340): the dehydrated `authorships.author` carries the same
    pair (`orcid` + `observed_orcids`, copied from the profile at rebuild), so
    `authorships.author.orcid:X` finds a work by any ORCID its author has been
    seen with, not only the primary. Jason 2026-09-23: same shape as sources'
    `issn` — the existing filter word gains list semantics, no new filter.
    Every query this field builds is OR'd across BOTH es fields (the alias'
    `<path>.orcid.lower` and its sibling `<path>.observed_orcids.lower`).

    Implementation: reuse TermField's value formatting (via `format_id()`,
    which already special-cases `orcid`) and just build the term/exists query
    twice — once per field — combining with `|`. Negation and `null` are
    handled by wrapping the OR'd positive/exists query in `~`, which
    elasticsearch_dsl compiles to a `bool.must_not` around the nested `should`
    — i.e. NOT(A OR B), the correct De Morgan form — rather than naively OR-ing
    two independently-negated sub-queries (which would wrongly match nearly
    every document).
    """

    def __init__(self, *args, secondary_alias=None, **kwargs):
        super().__init__(*args, **kwargs)
        if secondary_alias is None:
            base = self.alias or self.param
            head, _, leaf = base.rpartition(".")
            assert leaf == "orcid", f"OrcidField needs a *.orcid alias, got {base!r}"
            secondary_alias = f"{head}.observed_orcids" if head else "observed_orcids"
        self.secondary_es_field = secondary_alias.replace(".", "__") + "__lower"

    def _formatted_value(self, value):
        # Reuses TermField.format_id()'s "orcid" branch (adds the
        # https://orcid.org/ prefix if missing) by temporarily swapping in the
        # value to format.
        original_value = self.value
        self.value = value
        try:
            return self.format_id()
        finally:
            self.value = original_value

    def _match_query(self, formatted_value):
        primary_field = self.es_field()
        return Q("term", **{primary_field: formatted_value}) | Q(
            "term", **{self.secondary_es_field: formatted_value}
        )

    def _exists_query(self):
        primary_field = self.es_field().replace("__", ".")
        secondary_field = self.secondary_es_field.replace("__", ".")
        return Q("exists", field=primary_field) | Q("exists", field=secondary_field)

    def build_query(self):
        if self.value == "null":
            return ~self._exists_query()
        if self.value == "!null":
            return self._exists_query()
        if self.value.startswith("!"):
            formatted_value = self._formatted_value(self.value[1:])
            return ~self._match_query(formatted_value)
        formatted_value = self._formatted_value(self.value)
        return self._match_query(formatted_value)

    def build_terms_query(self, values):
        # Mirrors TermField.build_terms_query's null-peeling (oxjob #299): a
        # literal "null" in an OR-list means "field missing", not a term value.
        has_null = any(v == "null" for v in values)
        values = [v for v in values if v != "null"]

        null_query = ~self._exists_query() if has_null else None

        match_query = None
        for value in values:
            formatted_value = self._formatted_value(value)
            q = self._match_query(formatted_value)
            match_query = q if match_query is None else (match_query | q)

        if match_query is not None and null_query is not None:
            return match_query | null_query
        return match_query if match_query is not None else null_query


class ExternalIDField(Field):
    """
    Field for handling special OpenAlex entity IDs like languages, countries, 
    licenses, and continents that don't follow the standard W123/A456 format.
    
    Accepts both formats:
    - Short form: languages/en, countries/us, licenses/cc-by
    - Full form: https://openalex.org/languages/en
    """

    field_type = "external_id"
    operators = ["eq", "null"]

    def __init__(self, param, entity_type, **kwargs):
        super().__init__(param, **kwargs)
        self.entity_type = entity_type
    
    def build_query(self):
        # Handle null values
        if self.value == "null":
            field_name = self.es_field()
            field_name = field_name.replace("__", ".")
            return ~Q("exists", field=field_name)
        elif self.value == "!null":
            field_name = self.es_field()
            field_name = field_name.replace("__", ".")
            return Q("exists", field=field_name)
        
        # Handle negation
        if self.value.startswith("!"):
            query_value = self.value[1:]
            formatted_value = self._format_id(query_value)
            kwargs = {self.es_field(): formatted_value}
            return ~Q("term", **kwargs)
        else:
            formatted_value = self._format_id(self.value)
            kwargs = {self.es_field(): formatted_value}
            return Q("term", **kwargs)
    
    def es_field(self) -> str:
        """Use the same field mapping pattern as TermField."""
        if self.custom_es_field:
            field = self.custom_es_field
        elif self.alias:
            field = self.alias.replace(".", "__") + "__lower"
        elif "." in self.param:
            field = self.param.replace(".", "__") + "__lower"
        else:
            field = self.param + "__lower"
        return field
    
    def _format_id(self, value):
        """Format ID to the full URL format expected in Elasticsearch."""
        # If already a full URL, return as-is
        if value.startswith("https://openalex.org/"):
            return value
        
        # If it has the entity prefix, add the base URL
        if value.startswith(f"{self.entity_type}/"):
            return f"https://openalex.org/{value}"
        
        # If it's just the bare code, add both entity prefix and base URL
        return f"https://openalex.org/{self.entity_type}/{value}"
    
    def validate(self, query):
        """Validate that the ID format is correct for this entity type."""
        clean_value = query
        if clean_value.startswith("!"):
            clean_value = clean_value[1:]
        
        if clean_value in ["null", "!null"]:
            return
        
        # Remove URL prefix for validation
        if clean_value.startswith("https://openalex.org/"):
            clean_value = clean_value.replace("https://openalex.org/", "")
        
        # Check if it's a valid format for this entity type
        if not (clean_value.startswith(f"{self.entity_type}/") or
                "/" not in clean_value):  # Allow bare codes like "en", "us"
            raise APIQueryParamsError(
                f"'{query}' is not a valid {self.entity_type} ID. Expected format: "
                f"{self.entity_type}/code or https://openalex.org/{self.entity_type}/code"
            )


class CollectionField(Field):
    """The `collection:` filter: resolves a user-owned collection ID into a list of entity
    IDs via openalex-users-api and builds a `terms` clause on the entity's id.

    Each entity registers its own CollectionField instance with the matching
    `entity_type` (e.g. "works" for /works). At resolve time the collection's
    entity_type must match this field's entity_type or the request 400s.

    See core/collection_resolver.py for the HTTP details. Multi-collection intersection
    happens in core/filter.py BEFORE CollectionField.build_query() is called; this
    class only handles a single positive or negated `collection:` filter.

    users-api stores short-form IDs (e.g. `W2741809807`) but ES indexes the
    canonical full URL (`https://openalex.org/W2741809807`), so we expand
    before building the terms clause.
    """

    field_type = "collection"
    operators = ["collection"]
    actions = []  # synthetic transport, not a user-facing column

    # Post-Phase-10 (oxjob #228 QA-042) collections all use the
    # `col_<10-char-base58>` ID shape; legacy `label-...`/`lab_...` rows were
    # swept to `col_*` by users-api migration 047. Range 1-48 leaves headroom
    # for a future cap bump without touching the regex.
    COLLECTION_ID_RE = re.compile(r"^!?col_[A-Za-z0-9]{1,48}$")

    def __init__(self, entity_type, **kwargs):
        kwargs.setdefault("param", "collection")
        super().__init__(entity_type=entity_type, **kwargs)

    def es_field(self) -> str:
        return "id"

    def validate(self, query):
        if not self.COLLECTION_ID_RE.match(query or ""):
            raise APIQueryParamsError(
                f"'{query}' is not a valid collection id (expected 'col_...')."
            )

    def build_query(self):
        from core.collection_resolver import resolve_collection

        raw = self.value or ""
        self.validate(raw)
        negated = raw.startswith("!")
        collection_id = raw[1:] if negated else raw

        # An unreadable collection raises "not found" (oxjob #646).
        collection_entity_type, entity_ids = resolve_collection(collection_id)

        if collection_entity_type != self.entity_type:
            raise APIQueryParamsError(
                f"collection {collection_id} is type '{collection_entity_type}', "
                f"not valid for /{self.entity_type}"
            )

        q = collection_ids_query(entity_ids, self.entity_type)
        if negated:
            q = ~Q("bool", must=q)
        return q



class JoinField(Field):
    """A filter on an attribute of a RELATED entity, resolved at query time (oxjob #1526).

    `works?filter=primary_location.source.country_code:CA` has no source country in the works
    document; it looks up the ids of the sources whose `country_code` is CA in the sources index
    (`core.join_resolver`), then filters works by `primary_location.source.id`. The value means
    exactly what it means on the related entity's own filter (`target_entity`/`target_param`).

    Filter only: no sort and no group_by (a work's source country isn't a stored value), so
    `group_by_rejection` and `_derive_actions` both exclude it. `like` is the related field's
    Field class, whose value type and operators this filter publishes.

    Boolean `false` resolves the (usually smaller) `true` set and negates it among documents that
    have the relation at all: on a two-valued attribute the two are the same set.
    # shortcut: ids ride in the request body (60K per terms clause); past settings.MAX_JOIN_IDS
    # the filter 400s instead of building a huge query.
    """

    sortable = False

    def __init__(self, param, target_entity, target_param, local_field, like, **kwargs):
        super().__init__(param=param, **kwargs)
        self.target_entity = target_entity
        self.target_param = target_param
        self.local_field = local_field
        self.like = like
        self.field_type = like.field_type
        self.operators = list(like.operators)

    def es_field(self) -> str:
        return self.local_field

    def build_terms_query(self, values):
        """ORed values in one lookup: the cross-type collection filter calls this with a
        collection's members (`primary_location.source.country_code:col_x` with a countries
        collection), as it does on TermField."""
        from core.join_resolver import resolve_ids, terms_query

        return terms_query(self.local_field, resolve_ids(self.target_entity, self.target_param, list(values), self.param))

    def build_query(self):
        from core.join_resolver import resolve_ids, terms_query

        raw = str(self.value if self.value is not None else "").strip()
        negated = raw.startswith("!")
        value = raw[1:] if negated else raw
        if not value or value.lower() in ("null", "unknown"):
            raise APIQueryParamsError(
                f"{self.param} doesn't take '{raw}'. It filters by the {self.target_entity}' "
                f"{self.target_param}; to find documents with no related {self.target_entity[:-1]}, "
                f"filter on {self.local_field}:null."
            )
        if self.like is BooleanField and value.lower() == "false":
            ids = resolve_ids(self.target_entity, self.target_param, "true", self.param)
            q = Q("exists", field=self.local_field) & ~Q("bool", must=terms_query(self.local_field, ids))
        else:
            ids = resolve_ids(self.target_entity, self.target_param, value, self.param)
            q = terms_query(self.local_field, ids)
        if negated:
            q = ~Q("bool", must=q)
        return q


# Path-segmented entities index `id` WITH their API path segment
# (`https://openalex.org/sdgs/1`, `https://openalex.org/countries/US`), while
# native letter-prefixed types (works `W123`, awards `G123`, …) index
# `https://openalex.org/<code>` bare. users-api stores bare codes either way,
# so canonicalization must insert the segment for these types or the terms
# clause on `id` matches nothing (oxjob #396). work-types is the one
# name/path mismatch: its canonical segment is `types` (`types/article`).
ID_PATH_SEGMENT_BY_ENTITY_TYPE = {
    "author-types": "author-types",
    "continents": "continents",
    "contributor-roles": "contributor-roles",
    "countries": "countries",
    "domains": "domains",
    "fields": "fields",
    "indexes": "indexes",
    "institution-types": "institution-types",
    "keywords": "keywords",
    "languages": "languages",
    "licenses": "licenses",
    "oa-statuses": "oa-statuses",
    "sdgs": "sdgs",
    "source-lists": "source-lists",
    "source-types": "source-types",
    "relationships": "relationships",
    "link-types": "link-types",
    "study-designs": "study-designs",
    "subfields": "subfields",
    "work-types": "types",
}


# Segmented-type codes are case-sensitive in the ES `id` (terms clauses don't
# case-fold): countries/continents codes are uppercase (`US`, `Q15`), every
# other segmented vocab is a lowercase slug/digit. users-api's lenient
# forward-compat gate can store an off-case code (`us`), so fix case at read
# time rather than matching nothing.
_UPPERCASE_CODE_ENTITY_TYPES = {"countries", "continents"}


# One `terms` clause takes at most 65,536 values (index.max_terms_count); a collection
# filter of up to 300,000 IDs is ORed from clauses of 60,000 (oxjob #1527, as #1526's
# join filters do). 100,000 author IDs in two clauses took 893 ms in ES (scale Table 1).
TERMS_CHUNK = 60_000


def any_of_terms(build, values):
    """`build(chunk)` for each chunk of at most TERMS_CHUNK `values`, ORed: one clause
    when they fit in one. `build` returns a terms query, e.g. a field's build_terms_query."""
    chunks = [values[i:i + TERMS_CHUNK] for i in range(0, len(values), TERMS_CHUNK)] or [values]
    queries = [build(c) for c in chunks]
    if len(queries) == 1:
        return queries[0]
    return Q("bool", should=queries, minimum_should_match=1)


def collection_ids_query(ids, entity_type):
    """Documents whose `id` is one of a collection's member IDs (short form, as users-api
    stores them), chunked under the per-clause cap."""
    return any_of_terms(lambda chunk: Q("terms", id=chunk), _canonicalize_entity_ids(ids, entity_type))


def _canonicalize_entity_ids(ids, entity_type=None):
    """Convert short-form OpenAlex IDs to the full-URL form ES indexes on."""
    segment = ID_PATH_SEGMENT_BY_ENTITY_TYPE.get(entity_type)
    out = []
    for v in ids or []:
        if not v:
            continue
        if entity_type == "locations":
            # The ES `id` is the namespaced id itself (`doi:10.7717/peerj.4375`),
            # case-sensitive: no URL prefix, no case change (oxjob #1524).
            out.append(v)
            continue
        if v.startswith("https://openalex.org/"):
            out.append(v)
            continue
        if segment:
            code = v[len(segment) + 1:] if v.startswith(f"{segment}/") else v
            code = (
                code.upper()
                if entity_type in _UPPERCASE_CODE_ENTITY_TYPES
                else code.lower()
            )
            out.append(f"https://openalex.org/{segment}/{code}")
        else:
            out.append(f"https://openalex.org/{v}")
    return out
