from flask import Blueprint, jsonify, request

from core.export import export_group_by, is_group_by_export
from core.filters_view import shared_filter_view
from core.histogram import shared_histogram_view
from core.schemas import FiltersWrapperSchema, HistogramWrapperSchema
from core.shared_view import shared_view
from core.utils import (
    get_flattened_fields,
    get_valid_fields,
    process_only_fields,
)
from institution_types.fields import fields_dict
from institution_types.schemas import InstitutionTypesSchema, MessageSchema
from settings import INSTITUTION_TYPES_INDEX

blueprint = Blueprint("institution_types", __name__)

DESCRIPTIONS = {
    "education": "Universities, colleges, and medical schools that educate and employ researchers (e.g., Harvard, Oxford).",
    "healthcare": "Hospitals and medical centers like Mass General and Johns Hopkins Medicine — not medical schools.",
    "facility": "Specialized research facilities like national laboratories, telescopes, and particle accelerators.",
    "government": "Government agencies that conduct or fund research, like CNRS or the U.S. Geological Survey.",
    "company": "For-profit companies involved in research, from Google to small biotech firms.",
    "nonprofit": "Non-governmental organizations like the Max Planck Society that conduct or fund research.",
    "archive": "Museums, libraries, and zoos that steward research and cultural heritage materials.",
    "other": "Organizations like university presses that don't fit the standard ROR categories.",
    "funder": "Funding bodies that ROR lists as funders and nothing else, like some foundations and corporate research funds.",
}


def inject_descriptions(results):
    for item in results:
        short_id = item.get("id", "").split("/")[-1]
        item["description"] = DESCRIPTIONS.get(short_id)


@blueprint.route("/institution-types")
@blueprint.route("/entities/institution-types")
def institution_types():
    index_name = INSTITUTION_TYPES_INDEX
    default_sort = ["-works_count", "id"]
    only_fields = process_only_fields(request, InstitutionTypesSchema)
    result = shared_view(request, fields_dict, index_name, default_sort)
    # export option
    if is_group_by_export(request):
        return export_group_by(result, request)
    message_schema = MessageSchema(only=only_fields)
    dumped = message_schema.dump(result)
    # A group_by response carries no "results" (core.shared_view.format_response), so this
    # raised KeyError -> HTTP 500 on every ?group_by= since 11 Mar 2026 (oxjob #1882).
    inject_descriptions(dumped.get("results") or [])
    return dumped


@blueprint.route("/institution-types/filters/<path:params>")
def institution_types_filters(params):
    index_name = INSTITUTION_TYPES_INDEX
    results = shared_filter_view(request, params, fields_dict, index_name)
    filters_schema = FiltersWrapperSchema()
    return filters_schema.dump(results)


@blueprint.route("/institution-types/histogram/<string:param>")
def institution_types_histograms(param):
    index_name = INSTITUTION_TYPES_INDEX
    result = shared_histogram_view(request, param, fields_dict, index_name)
    histogram_schema = HistogramWrapperSchema()
    return histogram_schema.dump(result)


@blueprint.route("/institution-types/valid_fields")
def institution_types_valid_fields():
    valid_fields = get_valid_fields(fields_dict)
    return jsonify(valid_fields)


@blueprint.route("/institution-types/flattened_schema")
def institution_types_flattened_schema():
    flattened_schema = get_flattened_fields(InstitutionTypesSchema())
    return jsonify(flattened_schema)


@blueprint.route("/institution-types/filters_docstrings")
def institution_types_filters_doctrings():
    ret = {}
    for param, f in fields_dict.items():
        ret[param] = {
            "key": f.param,
            "entityType": "types",
            "docstring": f.docstring,
            "documentationLink": f.documentation_link,
            "alternateNames": f.alternate_names,
        }
    return jsonify(ret)
