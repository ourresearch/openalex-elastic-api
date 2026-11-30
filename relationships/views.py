"""/relationships is the old name of /link-types (oxjob #2481). From 7 December 2026 every /relationships,
/work-relationships and /entities/relationships URL answers a 301 to the same URL under /link-types, its query string
kept, until at least 1 March 2027. The records were always the same: walden writes one vocabulary to both indexes.

The `relationships` registry entity (relationships/fields.py, schemas.py) stays for the OQO /query path, which reads
work-relationships-v1, until walden stops writing that index.
"""
from flask import Blueprint, redirect, request

blueprint = Blueprint("relationships", __name__)

# old path prefix -> new, longest first so /entities/relationships is not read as /relationships
MOVED_PREFIXES = (
    ("entities/relationships", "entities/link-types"),
    ("work-relationships", "link-types"),
    ("relationships", "link-types"),
)


def link_types_location(path, query_string):
    """The /link-types URL for an old /relationships path, with its query string. Relative, so it survives the
    proxies in front of the API (as core.default_view.pulled_redirect_location's is)."""
    p = path.lstrip("/")
    for old, new in MOVED_PREFIXES:
        if p == old or p.startswith(old + "/"):
            p = new + p[len(old):]
            break
    return f"/{p}?{query_string}" if query_string else f"/{p}"


@blueprint.route("/relationships")
@blueprint.route("/relationships/<path:rest>")
@blueprint.route("/work-relationships")
@blueprint.route("/work-relationships/<path:rest>")
@blueprint.route("/entities/relationships")
@blueprint.route("/entities/relationships/<path:rest>")
def relationships_moved(rest=None):
    return redirect(link_types_location(request.path, request.query_string.decode()), code=301)
