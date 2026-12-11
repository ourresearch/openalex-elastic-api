"""/clinical-trials filters, sorts and searches, built from the schema contract (oxjob #3262).

Each contract row the API filters on becomes one Field, its class chosen by the row's type and path (below), so a
schema change is a re-sync of contract.json. The index (clinical-trials, an alias) maps every filtered string as
keyword + a `lower` subfield and lists of objects as nested with include_in_root, so each param reads the field of
the same dotted name, as SCHEMA § 10 writes them. Hand-written here: the works-style aliases, the date bounds, the
derived yes/no filters and the searches (SCHEMA § 10).
"""
import re

from awards.fields import AwardOrcidField
from clinical_trials.contract import FIELDS, INDEX_LABEL, REGISTRY_KEYS, TRIAL_ID, param_of
from clinical_trials.search import trial_text_query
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

# Closed vocabularies whose ids the index holds as full URLs (https://openalex.org/<segment>/<slug>): the filter takes
# the slug, the short id or the full URL, as works' study_designs.id does.
# Every filter whose contract enum holds such URLs (registrations.status.id as well as status.id).
VOCAB_SEGMENTS = {
    param_of(row["path"]): row["enum"][0].split("/")[-2]
    for row in FIELDS
    if row["filter"] and row.get("enum") and str(row["enum"][0]).startswith("https://openalex.org/")
}

# Fields holding other entities' OpenAlex ids, by the entity they name.
WORK_LISTS = ("results_works", "protocol_works", "registration_works", "referenced_works")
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


class _NormalizedTermField(TermField):
    """A TermField whose values are rewritten to the stored form first (a leading ! is kept)."""

    def normalize(self, bare):
        raise NotImplementedError

    def _stored(self, value):
        neg, bare = ("!", value[1:]) if value.startswith("!") else ("", value)
        return neg + self.normalize(bare.strip())

    def build_query(self):
        self.value = self._stored(self.value)
        return super().build_query()

    def build_terms_query(self, values):
        return super().build_terms_query([self._stored(v) for v in values])


class TrialRorField(_NormalizedTermField):
    """A ROR on keyword + `lower`, stored as https://ror.org/<id>: a bare ROR id or ror.org/... reads as that URL."""

    def normalize(self, bare):
        m = re.fullmatch(r"(?:(?:https?://)?(?:www\.)?ror\.org/)?(0[0-9a-z]{6}[0-9]{2})/?", bare.lower())
        return "https://ror.org/" + m.group(1) if m else bare


class TrialIdField(_NormalizedTermField):
    """A trial's OpenAlex id on the keyword `id` (https://openalex.org/R123): R123, r123 or any URL form reads as it."""

    def normalize(self, bare):
        m = TRIAL_ID.fullmatch(bare)
        return f"https://openalex.org/R{int(m.group(1))}" if m else bare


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


def _field_for(row):
    """The Field for one filterable contract row, or None."""
    path, kind = row["path"], row["type"]
    param = param_of(path)
    common = dict(docstring=_docstring(row), sortable=bool(row["sort"]))
    if kind in ("integer", "number") and row["group_by"] and not _entity_of(param) and param not in VOCAB_SEGMENTS:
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
    if kind in ("integer", "number"):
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
        return TrialTermField(param=param, entity_type="institution-types", **common)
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
                                  docstring=f"The trial's number in the {key} registry, as the registry prints it"))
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

# Works-style aliases (SCHEMA § 10), so a works query carries over, and the derived yes/no filters.
_ALIASES = [
    TrialIdField(param="ids.openalex", custom_es_field="id", entity_type="clinical-trials", alternate_of="id",
                 sortable=False, docstring="The trial's OpenAlex ID (as ids.openalex on other entities)"),
    OpenAlexIDField(param="author.id", custom_es_field="investigators.author.id__lower", entity_type="authors",
                    alternate_of="investigators.author.id", sortable=False,
                    docstring="The OpenAlex ID of an investigator's author profile"),
    AwardOrcidField(param="author.orcid", custom_es_field="investigators.author.orcid__lower",
                    alternate_of="investigators.author.orcid", sortable=False,
                    docstring="An investigator's ORCID"),
    OpenAlexIDField(param="cites", custom_es_field="referenced_works__lower", entity_type="works",
                    alternate_of="referenced_works", sortable=False,
                    docstring="A work the trial's registry records cite"),
    BooleanField(param="has_doi", custom_es_field="doi", exists=True, sortable=False,
                 docstring="Whether the trial's primary registration has a DOI"),
    BooleanField(param="has_posted_results", custom_es_field="results_posted_date", exists=True, sortable=False,
                 docstring="Whether results were posted to a registry"),
]

fields = _contract_fields() + _date_bounds() + _SEARCHES + _ALIASES
fields_dict = {f.param: f for f in fields}

