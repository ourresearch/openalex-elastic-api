"""The clinical-trial record, built from the schema contract (oxjob #3262).

Every contract path becomes a marshmallow field of its type, in the contract's order, so the API serves exactly the
schema's fields: fields.json is the serving allowlist, and a value the index holds that it doesn't name is never served
(CC0, facts only). A field is served only once its step (`fills`) has run over every trial, settings
CLINICAL_TRIALS_FILLED_STEPS, and then on every record: [] for a list, null for anything else when the record has
none, as the golden records show (SCHEMA § 3.11), so "not processed yet" never shows. A list of trials shows at most each list's `list_view_cap` entries (sites:
the first 100; `sites_count` says how many); the single record shows them all (SCHEMA § 11, "Long lists").
"""
from marshmallow import Schema, fields, post_dump, pre_dump

import settings
from clinical_trials.contract import FIELDS
from clinical_trials.phones import strip_phones, strip_sure_phones
from core.schemas import GroupBySchema, GroupBysSchema, MetaSchema, hide_relevance, relevance_score

_SCALARS = {"string": fields.Str, "integer": fields.Int, "number": fields.Float, "boolean": fields.Bool}


# {top-level list: the most entries a list of trials shows}
LIST_VIEW_CAPS = {row["path"]: row["list_view_cap"]["cap"] for row in FIELDS
                  if isinstance(row.get("list_view_cap"), dict) and row["list_view_cap"].get("cap")}


def _tree():
    """{name: {"type": ..., "fills": ..., "children": {...}}} from the contract's dotted paths. `x[]` describes the
    items of list x, so its children hang off x."""
    root, unserved = {}, set()
    for row in FIELDS:
        path = row["path"]
        prefixes = {".".join(path.split(".")[:i]) for i in range(1, path.count(".") + 1)}
        prefixes |= {p.removesuffix("[]") for p in prefixes}
        if row["fills"] not in settings.CLINICAL_TRIALS_FILLED_STEPS or prefixes & unserved:
            unserved.add(path.removesuffix("[]"))   # not served yet, nor anything inside it
            continue
        *parents, leaf = path.split(".")
        node = root
        for part in parents:
            node = node.setdefault(part.removesuffix("[]"), {"type": None, "children": {}})["children"]
        entry = node.setdefault(leaf.removesuffix("[]"), {"type": None, "children": {}})
        if not leaf.endswith("[]"):
            entry["type"], entry["fills"] = row["type"], row["fills"]
    return root


def _schema_class(name, children):
    attrs = {key: _field(key, spec) for key, spec in children.items()}
    attrs["Meta"] = type("Meta", (), {"ordered": True})
    return type(name, (Schema,), attrs)


class _RegistryIds(fields.Dict):
    """ids.<registry>: an ES hit holds them as an AttrDict, which newer elasticsearch-dsl gives no .keys()."""

    def _serialize(self, value, attr, obj, **kwargs):
        return super()._serialize(value.to_dict() if hasattr(value, "to_dict") else value, attr, obj, **kwargs)


def _field(key, spec):
    kind, children = spec["type"] or "object", spec["children"]
    empty_list, null = {"dump_default": list}, {"dump_default": None}   # every served field, on every record
    if key == "ids":                       # ids.<registry>: one key per registry the trial is in
        return _RegistryIds(keys=fields.Str(), values=fields.Str(allow_none=True), dump_default=dict)
    if kind == "list<object>":
        if not children:
            return fields.List(fields.Raw(), **empty_list)
        return fields.List(fields.Nested(_schema_class(f"Trial_{key}", children)), **empty_list)
    if kind.startswith("list<"):
        inner = _SCALARS.get(kind[5:-1], fields.Raw)
        return fields.List(inner(), **empty_list)
    if kind == "object":
        if not children:
            return fields.Raw(**null)
        return fields.Nested(_schema_class(f"Trial_{key}", children), **null)
    return _SCALARS.get(kind, fields.Raw)(**null)


_TrialBase = _schema_class("ClinicalTrialBase", _tree())


class ClinicalTrialsSchema(_TrialBase):
    relevance_score = fields.Method("get_relevance_score")

    @post_dump
    def remove_relevance_score(self, data, many, **kwargs):
        return hide_relevance(data, self.context)

    @post_dump
    def strip_investigator_phones(self, data, many, **kwargs):
        """Investigators' phone numbers are never served (help page: "never publishes their email addresses or phone
        numbers"), though some registries type one into the name or affiliation: NCT03027739's "Jianda Hu,
        86-13959169016". Taken out here, on every record and list, until the pipeline strips them (#3860, 22 Dec)."""
        for inv in data.get("investigators") or []:
            if inv.get("raw_author_name"):
                inv["raw_author_name"] = strip_phones(inv["raw_author_name"], min_digits=7) or None
            author = inv.get("author")
            if isinstance(author, dict) and author.get("display_name"):   # an unmatched investigator: the raw name
                author["display_name"] = strip_phones(author["display_name"], min_digits=7) or None
            if inv.get("raw_affiliation_strings"):
                inv["raw_affiliation_strings"] = [a for a in map(strip_phones, inv["raw_affiliation_strings"]) if a]
            if inv.get("affiliations"):
                kept = []
                for aff in inv["affiliations"]:
                    if isinstance(aff, dict) and aff.get("raw_affiliation_string"):
                        aff["raw_affiliation_string"] = strip_phones(aff["raw_affiliation_string"]) or None
                        if aff["raw_affiliation_string"] is None and not aff.get("institution_ids"):
                            continue   # only a phone number, matched to nothing
                    kept.append(aff)
                inv["affiliations"] = kept
        return data

    @post_dump
    def strip_other_phones(self, data, many, **kwargs):
        """The same for the phone numbers some registries print in a site's or sponsor's name, or as a secondary ID
        ("Princess Alexandra Hospital +61(7)...", #3860, 29 Dec; oxjob #3326). A name that was only a number is null."""
        for place in [*(data.get("sites") or []), *(data.get("sponsors") or [])]:
            if place.get("raw_institution_name"):
                place["raw_institution_name"] = strip_sure_phones(place["raw_institution_name"]) or None
            institution = place.get("institution")
            if isinstance(institution, dict) and institution.get("display_name") and not institution.get("id"):
                institution["display_name"] = strip_sure_phones(institution["display_name"]) or None   # the raw name
        if data.get("secondary_ids"):
            data["secondary_ids"] = [i for i in (strip_sure_phones(i, is_name=False) for i in data["secondary_ids"]) if i]
        return data

    @staticmethod
    def get_relevance_score(obj):
        return relevance_score(obj)

    class Meta:
        ordered = True


class MessageSchema(Schema):
    meta = fields.Nested(MetaSchema)
    results = fields.Nested(ClinicalTrialsSchema, many=True)
    group_by = fields.Nested(GroupBySchema, many=True)
    group_bys = fields.Nested(GroupBysSchema, many=True)

    @pre_dump
    def cap_long_lists(self, data, many, **kwargs):
        """Cut each long list before it is serialized (a trial can list thousands of sites)."""
        for trial in data.get("results") or []:
            for key, cap in LIST_VIEW_CAPS.items():
                items = getattr(trial, key, None)
                if items is not None and len(items) > cap:
                    setattr(trial, key, list(items)[:cap])
        return data

    class Meta:
        ordered = True
