"""Every sort and group_by /properties promises reads a field the index can sort and group on (oxjob #2373).

/awards?sort=funder.ror and group_by=funder.ror answered an HTML 500: the key sorted and grouped on funder.ror_id, which
awards-v4 maps as text, and Elasticsearch can't sort or group on text. test_sort_refusals.py checks each key sorts or
refuses as the catalog says, but not that the field it sorts on exists in the index as a sortable type; this does, offline,
against docs/index-fields.json (the live indexes' fields; refresh with scripts/filter_sweep.py --write-index-fields).
"""
import importlib
import re
import json
import pathlib

import pytest

from core.group_by.utils import is_boolean_field, is_works_version_group_by
from core.properties import CAP_GROUP_BY, CAP_SORT, ENTITY_FIELDS_MODULES, ENTITY_PROPERTIES
from core.sort import get_sort_fields

INDEX_FIELDS = json.loads((pathlib.Path(__file__).parents[2] / "docs" / "index-fields.json").read_text())["fields"]

# Promised, and an HTML 500 live on 8 Dec 2026: text fields with no keyword copy (awards lead_investigator names) and a
# group_by that reads the field's alias, a text field, not its sort_field (works locations.raw_type). Each leaves this set
# when it is fixed; dropping a promise from /properties is a MAJOR PROPERTIES_VERSION change, so it is not done here.
KNOWN_500 = {
    ("awards", "lead_investigator.affiliation.name", CAP_GROUP_BY),
    ("awards", "lead_investigator.family_name", CAP_GROUP_BY),
    ("awards", "lead_investigator.given_name", CAP_GROUP_BY),
    ("works", "locations.raw_type", CAP_GROUP_BY),
}


def _fields_dict(entity):
    mod = importlib.import_module(ENTITY_FIELDS_MODULES[entity])
    return getattr(mod, "fields_dict", None) or {f.param: f for f in mod.fields}


def _sort_path(fields_dict, key):
    (path,) = get_sort_fields(fields_dict, None, {key: "asc"})
    return next(iter(path)) if isinstance(path, dict) else path


def _group_by_path(field):
    """The field core.group_by.buckets aggregates on, or None when group_by takes its own route there."""
    if is_boolean_field(field) or is_works_version_group_by(field) or field.param == "best_open_version" or "continent" in field.param:
        return None
    return field.alias if field.alias else field.es_sort_field()


def _problems():
    out = set()
    for entity in ENTITY_FIELDS_MODULES:
        if entity not in INDEX_FIELDS:
            continue
        fields_dict = _fields_dict(entity)
        for key, prop in ENTITY_PROPERTIES[entity].items():
            field = fields_dict.get(key)
            if field is None:
                continue
            for cap in (CAP_SORT, CAP_GROUP_BY):
                if cap not in prop.actions:
                    continue
                path = _sort_path(fields_dict, key) if cap == CAP_SORT else _group_by_path(field)
                if path is None or path == "_score":
                    continue
                if (entity == "clinical-trials" and re.fullmatch(r"ids\.[a-z_]+", key) and cap == CAP_GROUP_BY
                        and not any(p == key or p.startswith(key + ".") for p in INDEX_FIELDS[entity])):
                    continue    # a registry no trial is in yet has no field: an empty group_by, never a 500 (oxjob #3262)
                if INDEX_FIELDS[entity].get(path.replace("__", ".")) in (None, "text"):
                    out.add((entity, key, cap))
    return out


def test_every_promised_sort_and_group_by_reads_a_sortable_field():
    assert _problems() == KNOWN_500


@pytest.mark.parametrize("cap", [CAP_SORT, CAP_GROUP_BY])
def test_funder_ror_sorts_and_groups_on_the_keyword_copy(cap):
    fields_dict = _fields_dict("awards")
    assert cap in ENTITY_PROPERTIES["awards"]["funder.ror"].actions  # the catalog is unchanged
    path = _sort_path(fields_dict, "funder.ror") if cap == CAP_SORT else _group_by_path(fields_dict["funder.ror"])
    assert path == "funder.ror_id.keyword" and INDEX_FIELDS["awards"][path] == "keyword"


def test_funder_ror_sort_both_ways_and_the_filter_unchanged():
    fields_dict = _fields_dict("awards")
    assert get_sort_fields(fields_dict, None, {"funder.ror": "desc"}) == ["-funder.ror_id.keyword"]
    f = fields_dict["funder.ror"]
    f.value = "021nxhr62"
    try:
        assert f.build_query().to_dict() == {"match_phrase": {"funder.ror_id": "https://ror.org/021nxhr62"}}
    finally:
        f.value = None
