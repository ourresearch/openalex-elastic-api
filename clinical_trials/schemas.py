"""The clinical-trial record, built from the schema contract (oxjob #3262).

Every contract path becomes a marshmallow field of its type, in the contract's order, so the API serves exactly the
schema's fields: fields.json is the serving allowlist, and a value the index holds that it doesn't name is never served
(CC0, facts only). A field the ClinicalTrials.gov parse or the build fills defaults to [] (lists) or null, as the golden
records show it; a field a later step fills (matching, links, classifiers) is served only when the record carries it,
so "not processed yet" never shows as null. A list of trials shows at most each list's `list_view_cap` entries (sites:
the first 100; `sites_count` says how many); the single record shows them all (SCHEMA § 11, "Long lists").
"""
from marshmallow import Schema, fields, post_dump, pre_dump

from clinical_trials.contract import FIELDS
from core.schemas import GroupBySchema, GroupBysSchema, MetaSchema, hide_relevance, relevance_score

_SCALARS = {"string": fields.Str, "integer": fields.Int, "number": fields.Float, "boolean": fields.Bool}


ALWAYS_FILLED = ("day-one", "build")
# {top-level list: the most entries a list of trials shows}
LIST_VIEW_CAPS = {row["path"]: row["list_view_cap"]["cap"] for row in FIELDS
                  if isinstance(row.get("list_view_cap"), dict) and row["list_view_cap"].get("cap")}


def _tree():
    """{name: {"type": ..., "fills": ..., "children": {...}}} from the contract's dotted paths. `x[]` describes the
    items of list x, so its children hang off x."""
    root = {}
    for row in FIELDS:
        *parents, leaf = row["path"].split(".")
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
    always = spec.get("fills") in ALWAYS_FILLED
    empty_list = {"dump_default": list} if always else {}
    null = {"dump_default": None} if always else {}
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
