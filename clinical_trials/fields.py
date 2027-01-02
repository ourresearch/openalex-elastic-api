"""/clinical-trials filters, sorts and searches, built from the schema contract (oxjob #3262).

Each contract row the API filters on becomes one Field, its class chosen by the row's type and path (below), so a
schema change is a re-sync of contract.json. The index (clinical-trials, an alias) maps every filtered string as
keyword + a `lower` subfield and lists of objects as nested with include_in_root, so each param reads the field of
the same dotted name, as SCHEMA § 10 writes them. Hand-written here: the works-style aliases, the date bounds, the
derived yes/no filters, the lead sponsor's filters and the searches over several fields (SCHEMA § 10); every other
searched row gets its own `<param>.search`.
"""
import re

from elasticsearch_dsl import Q

import settings
from awards.fields import AwardOrcidField
from clinical_trials.contract import FIELDS, INDEX_LABEL, NESTED_LISTS, REGISTRY_KEYS, param_of
from clinical_trials.id_fields import TrialIdField, TrialRorField
from clinical_trials.search import trial_text_query
from core.closed_values import ClosedValues
from core.entities import get_entity_type
from core.fields import (
    BooleanField,
    DateField,
    DateTimeField,
    DoiTermField,
    OpenAlexIDField,
    RangeField,
    SearchField,
    TermField,
)
from core.same_entry import mark_nested_lists

# Closed vocabularies whose ids the index holds as full URLs (https://openalex.org/<segment>/<slug>): the filter takes
# the slug, the short id or the full URL, as works' study_designs.id does.
# Every filter whose contract enum holds such URLs (registrations.status.id as well as status.id).
VOCAB_SEGMENTS = {
    param_of(row["path"]): row["enum"][0].split("/")[-2]
    for row in FIELDS
    if row["filter"] and row.get("enum") and str(row["enum"][0]).startswith("https://openalex.org/")
}

# Fields holding other entities' OpenAlex ids, by the entity they name.
WORK_LISTS = [r["path"] for r in FIELDS if r["type"] == "list<string>" and r["path"].endswith("_works")]
ENTITY_ID_TYPES = {"investigators.author.id": "authors", "primary_topic.id": "topics", "topics.id": "topics",
                   "funders.id": "funders", "awards.id": "awards", **{p: "works" for p in WORK_LISTS}}


def _entity_of(param):
    if param in ENTITY_ID_TYPES:
        return ENTITY_ID_TYPES[param]
    if re.search(r"(^|\.)(institutions|institution)\.(id|lineage)$", param):
        return "institutions"
    if param.endswith("source.id"):
        return "sources"         # a registry, as a repository source
    return None


class TrialTermField(TermField):
    """A string filter on keyword + `lower`; the clinical-trials vocabularies' ids expand to their full URLs."""
    FULL_URL_VOCAB_SEGMENTS = {**TermField.FULL_URL_VOCAB_SEGMENTS, **VOCAB_SEGMENTS}


class TrialInstitutionTypeField(TrialTermField):
    """An institution's type. The index holds the bare type, so the short id and the full URL are cut down to it."""

    def _normalize_term_value(self, value):
        neg = "!" if value.startswith("!") else ""
        return neg + self._strip_openalex_prefix(value.removeprefix("!").lower(), "institution-types/")

    def _get_formatted_value(self):   # the OR path
        return self._normalize_term_value(self.value)


class TrialSearchField(SearchField):
    """A search over named text fields of the trial (SCHEMA § 10): display_name.search, conditions.search, ..."""

    def __init__(self, *args, search_fields=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.search_fields = search_fields

    def build_query(self):
        if self.param in ("text.search", "default.search"):
            return super().build_query()  # the broad search: core.search.full_search_query -> trial_search_query
        self.validate(self.value)
        return trial_text_query(self.value, self.search_fields)


def _date_class(param):
    return DateTimeField if param == "updated_date" else DateField   # the build's timestamp; the rest are days


def _docstring(row):
    words = param_of(row["path"]).replace("_", " ").replace(".", " → ")
    return row.get("note") or f"The trial's {words}"


# Filters on fields no trial holds yet refuse, with why and what to use (oxjob #3255, 21 Dec 2026, before Launch A).
# A filter that can only answer 0 looks like a true 0 (ids.eudract:2009-016178-33 gave 0, while secondary_ids finds
# EMPA-REG), and closing one after launch would break callers' queries, so they are closed before it. Counted on the
# hidden index (clinical-trials-v3), 21 Dec 2026 19:58 CT: each field below is on 0 of 653,785 trials, and each
# registry outside SERVED_REGISTRIES has 0 records. When a registry starts serving (walden
# notebooks/clinical_trials/ingest/sources.csv, served=true) add its key here. The topic, keyword and SDG filters open
# with their record fields, when the "classifiers" step joins settings CLINICAL_TRIALS_FILLED_STEPS (oxjob #4249); when
# content.openalex.org fills has_content, drop it below. Reopening a filter is additive (a MINOR properties version).
SERVED_REGISTRIES = {"nct", "isrctn", "drks", "eclaire", "humres", "renis", "healthcanada", "tfda"}
_UNCLASSIFIED = ("no trial has {what} yet: OpenAlex hasn't run its {kind} classifier on trials. Filter by conditions "
                 "or use conditions.search or text.search instead")
EMPTY_FIELD_REFUSALS = {
    "has_content.markdown": ("no trial has a registry document on content.openalex.org yet. Search a trial's registry "
                             "text with text.search instead"),
}
if "classifiers" not in settings.CLINICAL_TRIALS_FILLED_STEPS:
    EMPTY_FIELD_REFUSALS |= {
        **{p: _UNCLASSIFIED.format(what="topics", kind="topic") for p in (
            "primary_topic.id", "primary_topic.subfield.id", "primary_topic.field.id", "primary_topic.domain.id",
            "topics.id", "topics.subfield.id", "topics.field.id", "topics.domain.id")},
        "keywords.id": _UNCLASSIFIED.format(what="keywords", kind="keyword"),
        "sustainable_development_goals.id": _UNCLASSIFIED.format(what="Sustainable Development Goals", kind="SDG"),
    }


def _registry_refusal(key):
    return (f"OpenAlex holds no records from the {key} registry. A trial's number there, when one of its registry "
            f"records lists it, is in secondary_ids: filter=secondary_ids:<number>")


def _field_for(row):
    """The Field for one filterable contract row, or None."""
    path, kind = row["path"], row["type"]
    param = param_of(path)
    common = dict(docstring=_docstring(row), sortable=bool(row["sort"]))
    if param in EMPTY_FIELD_REFUSALS:
        common["filter_refusal"] = EMPTY_FIELD_REFUSALS[param]
    numeric = kind in ("integer", "number", "list<integer>")   # phases: numbers 0-4, masking: 0-4 (SCHEMA § 3.2)
    if numeric and row["group_by"] and not _entity_of(param) and param not in VOCAB_SEGMENTS:
        field = RangeField(param=param, **common)
        field.groupable = True   # a year or count the contract groups by (core.validate.group_by_rejection)
        return field
    if path == "id":
        return TrialIdField(param="id", custom_es_field="id", entity_type="clinical-trials", **common)
    if path == "ids.<registry>":
        return None  # one TermField per registry, below
    if param in VOCAB_SEGMENTS:
        return TrialTermField(param=param, entity_type=VOCAB_SEGMENTS[param], **common)
    entity = _entity_of(param)
    if entity:
        return OpenAlexIDField(param=param, entity_type=entity, **common)
    if numeric:
        return RangeField(param=param, **common)
    if kind == "boolean":
        return BooleanField(param=param, **common)
    if param.endswith("_date"):
        return _date_class(param)(param=param, **common)
    if param.endswith(".ror"):
        return TrialRorField(param=param, **common)
    if param.endswith("doi"):
        return DoiTermField(param=param, **common)
    if param.endswith(".orcid"):
        return AwardOrcidField(param=param, **common)  # bare or URL, the same ORCID (as on awards)
    if param == "countries" or param.endswith("country_code") or param.endswith(".countries"):
        return TrialTermField(param=param, entity_type="countries", **common)
    if param.endswith("institution.type") or param.endswith("institutions.type"):
        return TrialInstitutionTypeField(param=param, entity_type="institution-types", **common)
    if kind.startswith("string") or kind == "list<string>":
        return TrialTermField(param=param, **common)
    return None


def _contract_fields():
    out = []
    for row in FIELDS:
        if not (row["filter"] or row["sort"]):   # a sort-only row (display_name) filters exactly too, as on works
            continue
        f = _field_for(row)
        if f is None:
            continue
        if row["search"] and not row["group_by"]:
            # indexed as text for search, so it has no groups (a group_by there was a 500)
            f.group_by_refusal = "it is free text, one value per trial; filter by it or search it instead"
        out.append(f)
    for key in REGISTRY_KEYS:
        out.append(TrialTermField(param=f"ids.{key}", sortable=False,
                                  docstring=f"The trial's number in the {key} registry, as the registry prints it",
                                  filter_refusal=None if key in SERVED_REGISTRIES else _registry_refusal(key)))
    return out


def _date_bounds():
    """from_<date> / to_<date> for every date the contract filters on (SCHEMA § 10), and the sync filters."""
    out = []
    for row in FIELDS:
        param = param_of(row["path"])
        if row["filter"] and param.endswith("_date"):
            for bound in ("from", "to"):
                out.append(_date_class(param)(param=f"{bound}_{param}", custom_es_field=param, sortable=False,
                               docstring=f"Trials whose {param.replace('_', ' ')} is on or {'after' if bound == 'from' else 'before'} this date"))
    return out


_SEARCHES = [
    TrialSearchField(param="text.search", index=INDEX_LABEL,
                     docstring="Titles, acronym, registry numbers, conditions, interventions and outcome measures"),
    TrialSearchField(param="default.search", index=INDEX_LABEL, alternate_of="text.search"),
    TrialSearchField(param="display_name.search", index=INDEX_LABEL, docstring="The trial's titles",
                     search_fields=[("display_name", 3), ("scientific_title", 1), ("acronym", 3), ("alternate_titles", 1)]),
    TrialSearchField(param="conditions.search", index=INDEX_LABEL, docstring="The conditions the trial studies",
                     search_fields=[("conditions", 1)]),
    TrialSearchField(param="interventions.search", index=INDEX_LABEL,
                     docstring="The names of the trial's interventions",
                     search_fields=[("interventions.display_name", 1), ("interventions.other_names", 1)]),
    TrialSearchField(param="outcomes.search", index=INDEX_LABEL, docstring="The trial's outcome measures",
                     search_fields=[("primary_outcomes.measure", 1), ("secondary_outcomes.measure", 1),
                                    ("other_outcomes.measure", 1)]),
]

# A searched list of objects searches this leaf of each entry (an outcome: its measure, as outcomes.search).
_OBJECT_SEARCH_LEAF = dict.fromkeys(("primary_outcomes", "secondary_outcomes", "other_outcomes"), "measure")
_SEARCH_DOCS = {
    "registration_number": "The primary registration's number",
    "scientific_title": "The trial's scientific title",
    "alternate_titles": "The trial's titles in its other registrations",
    "investigators.raw_author_name": "Investigators' names as the registry prints them, matched to an author or not",
    "investigators.raw_affiliation_strings": "Investigators' affiliations as the registry prints them",
    "sponsors.raw_institution_name": "Sponsors' names as the registry prints them, matched or not",
    "secondary_ids": "The trial's other identifiers as the registry prints them (sponsor protocol and grant numbers)",
    "sites.raw_institution_name": "Sites' names as the registry prints them, matched or not",
    **{f"{kind}_outcomes": f"The trial's {kind} outcome measures" for kind in ("primary", "secondary", "other")},
}


def _contract_searches():
    """`<param>.search` for every searched contract row not hand-written above (SCHEMA § 10)."""
    written, out = {f.param for f in _SEARCHES}, []
    for row in FIELDS:
        param = param_of(row["path"])
        if not row["search"] or row["path"].endswith("[]") or f"{param}.search" in written:
            continue
        if row["type"] == "list<object>":
            if param not in _OBJECT_SEARCH_LEAF:
                raise ValueError(f"contract searches {param}, a list of objects: name its text leaf")
            param_field = f"{param}.{_OBJECT_SEARCH_LEAF[param]}"
        else:
            param_field = param
        out.append(TrialSearchField(param=f"{param}.search", index=INDEX_LABEL, search_fields=[(param_field, 1)],
                                    docstring=_SEARCH_DOCS.get(param, f"The trial's {param.replace('_', ' ')}")))
    return out


_SEARCHES += _contract_searches()

# Works-style aliases (SCHEMA § 10), so a works query carries over, and the derived yes/no filters.
_ALIASES = [
    TrialIdField(param="ids.openalex", custom_es_field="id", entity_type="clinical-trials", alternate_of="id",
                 sortable=False, docstring="The trial's OpenAlex ID (as ids.openalex on other entities)"),
    OpenAlexIDField(param="author.id", alias="investigators.author.id", entity_type="authors",   # alias: group_by reads the id, not its lowercased copy (#3860)
                    alternate_of="investigators.author.id", sortable=False,
                    docstring="The OpenAlex ID of an investigator's author profile"),
    AwardOrcidField(param="author.orcid", custom_es_field="investigators.author.orcid__lower",
                    alternate_of="investigators.author.orcid", sortable=False,
                    docstring="An investigator's ORCID"),
    OpenAlexIDField(param="cites", alias="referenced_works", entity_type="works",
                    alternate_of="referenced_works", sortable=False,
                    docstring="A work the trial's registry records cite"),
    BooleanField(param="has_doi", custom_es_field="doi", exists=True, sortable=False,
                 docstring="Whether the trial's primary registration has a DOI"),
    BooleanField(param="has_posted_results", custom_es_field="results_posted_date", exists=True, sortable=False,
                 docstring="Whether results were posted to a registry"),
]

# The lead sponsor (SCHEMA § 10): `lead_sponsor.id`, `.lineage` and `.type` read the sponsors entry with is_lead, as
# works have no first-author field. sponsors is nested, so the lead and the value match in one entry; a trial has one
# lead, so these never join other sponsors.* filters in a same-entry query (sponsors.* means any sponsor).
LEAD_SPONSOR = Q("term", **{"sponsors.is_lead": True})


class _LeadSponsorField:
    entry_path = "sponsors"        # a group counts the lead entry alone (core.group_by.buckets.entry_filter)
    entry_query = LEAD_SPONSOR

    def _on_lead(self, q):
        return Q("nested", path=self.entry_path, query=Q("bool", filter=[self.entry_query, q]))

    def build_query(self):
        """A NOT is of the lead's value (`!company`: not industry-led, a trial with no lead sponsor too), as OQL's
        "is not" reads; `null` is a lead with no value, or no lead."""
        value = self.value.strip()
        if value in ("null", "!null"):
            has_one = self._on_lead(Q("exists", field=self.alias))
            return ~has_one if value == "null" else has_one
        if value.startswith("!"):
            self.value = value[1:]
            return ~self._on_lead(super().build_query())
        return self._on_lead(super().build_query())

    def build_terms_query(self, values):
        return self._on_lead(super().build_terms_query(values))


class LeadSponsorIdField(_LeadSponsorField, OpenAlexIDField):
    pass


class LeadSponsorTypeField(_LeadSponsorField, TrialInstitutionTypeField):
    pass


_LEAD_SPONSOR_FIELDS = [
    LeadSponsorIdField(param="lead_sponsor.id", alias="sponsors.institution.id", entity_type="institutions",
                       sortable=False, docstring="The OpenAlex ID of the trial's lead sponsor"),
    LeadSponsorIdField(param="lead_sponsor.lineage", alias="sponsors.institution.lineage", entity_type="institutions",
                       sortable=False, docstring="The trial's lead sponsor is this institution or one of its parts"),
    LeadSponsorTypeField(param="lead_sponsor.type", alias="sponsors.institution.type", entity_type="institution-types",
                         sortable=False,
                         docstring="The lead sponsor's institution type (company: industry-led trials)"),
]

# The lists a filter's value must come from, else a 400 that names them, not a silent 0 (core.closed_values, oxjob #3326)
_ENUMS = {param_of(row["path"]): row["enum"] for row in FIELDS if row.get("enum")}   # phases' is on its `phases[]` row
_NUMBER_LISTS = {"phases": ("trial phase", "trial phases", "0 is early phase 1"),
                 "masking": ("masking level", "masking levels", "the number of parties masked")}
# A type trials' institutions have (339 trials, 2 Jan 2027) that config/institution-types.yaml lacks.
_MORE_INSTITUTION_TYPES = ("funder",)


def _closed_values(field):
    """The field's ClosedValues, or None. The message lists what trials can hold (the contract's enum); the filter also
    takes the rest of the vocabulary, which no trial has (study_designs.id:meta-analysis is 0)."""
    if field.param in _NUMBER_LISTS:
        return ClosedValues(*_NUMBER_LISTS[field.param], tuple(_ENUMS[field.param]), frozenset(_ENUMS[field.param]))
    is_institution_type = isinstance(field, TrialInstitutionTypeField)
    if field.param not in VOCAB_SEGMENTS and not is_institution_type:
        return None
    entity = get_entity_type(field.entity_type)   # None for the trials' own lists while trials are hidden
    vocabulary = tuple(field._normalize_term_value(row["id"]) for row in entity.values) if entity else ()
    held = (*vocabulary, *_MORE_INSTITUTION_TYPES) if is_institution_type else _ENUMS[field.param]
    listed = tuple(dict.fromkeys(held))   # once each, if the config gains one of the extra types
    return ClosedValues(entity.display_name_singular if entity else "valid value", field.entity_type.replace("-", " "),
                        f"https://api.openalex.org/{field.entity_type}", listed, frozenset(vocabulary + listed),
                        field._normalize_term_value)


fields = _contract_fields() + _date_bounds() + _SEARCHES + _ALIASES
mark_nested_lists(fields, NESTED_LISTS)   # investigators.author.id with .contributor_roles.id: one investigator
fields += _LEAD_SPONSOR_FIELDS
for _field in fields:
    _field.closed_values = _closed_values(_field)
fields_dict = {f.param: f for f in fields}

