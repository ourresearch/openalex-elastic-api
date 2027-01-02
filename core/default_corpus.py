"""Which corpus a works request gets when it names none (oxjob #1437).

"core" (today) leaves the expansion corpus (is_xpac) out. "all" is the merged default: no is_xpac condition. Every
works door asks default_corpus(), so the WORKS_DEFAULT_CORPUS setting is the whole switch, and unsetting it the whole
undo. `preview=merged` gives one request the "all" behaviour ahead of the switch, and changes nothing after it.

With "all", `corpus` chooses expansion works and nothing else (Jason, 15 Nov 2026): parts of other works stay hidden
whatever the corpus, unless include_parts=true, as pulled works already do. So corpus=all is the default. With "core",
corpus=all and corpus=expansion bring the parts back, as they always have (core/default_view.py)."""
from flask import has_request_context, request

import settings
from core.exceptions import APIQueryParamsError

PREVIEW_PARAM = "preview"


def default_corpus():
    """"core" or "all", for the current request (the setting alone outside one). A bad `preview` is a JSON 400."""
    if has_request_context():
        preview = (request.args.get(PREVIEW_PARAM) or "").strip().lower()
        if preview == "merged":
            return "all"
        if preview:
            raise APIQueryParamsError(
                f"preview takes one value, merged, not '{preview}'. preview=merged answers as the API will once "
                "expansion works are part of the default results.")
    return "all" if getattr(settings, "WORKS_DEFAULT_CORPUS", "core") == "all" else "core"


def unnamed_corpus():
    """The corpus of a query that names none: the default, or "core" when the request says include_xpac=false, which
    asks for expansion works to be left out. Not the one to leave unsaid in an echo: that is default_corpus()."""
    default = default_corpus()
    if default == "all" and has_request_context():
        from core.validate import xpac_choice  # here: core.validate imports this module
        if xpac_choice(request) is False:
            return "core"
    return default
