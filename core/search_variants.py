"""Which way this request's works searches are written (oxjob #4131): the WORKS_SEARCH_SHAPE,
WORKS_SEARCH_SPELLINGS and WORKS_ELIDED_ARTICLES settings, except that a cursor walk keeps the query its first page ran.

Each changes scores, and a relevance cursor is a position in one query's scores. So a plain cursor names the
non-default variants its query ran with (core/cursor.py), and a page asked for by cursor runs exactly those: today's
query when it names none, the lean one when it names it, whatever the settings say by then.

Code from before this module reads a marked cursor and runs today's query with it. So turn a setting on only once this
code is live on every server, and go back by unsetting it, not by deploying older code."""
from flask import g, has_app_context

import settings

SWITCHES = {"lean": "WORKS_SEARCH_SHAPE", "folded": "WORKS_SEARCH_SPELLINGS",
            "elided": "WORKS_ELIDED_ARTICLES"}


def _on(variant):
    followed = getattr(g, "works_search_variants", None) if has_app_context() else None
    if followed is not None:
        return variant in followed
    return getattr(settings, SWITCHES[variant], None) == variant


def works_search_shape():
    return "lean" if _on("lean") else "today"


def works_search_spellings():
    return "folded" if _on("folded") else "copies"


def works_elided_articles():
    return _on("elided")


def cursor_mark():
    """The non-default variants this request runs, as its next cursor names them; "" for today's query."""
    return " ".join(v for v in SWITCHES if _on(v))


def follow_cursor(params):
    """Call before a request builds its query. No cursor, `*`, and a group_by walk (its position is a bucket key, not
    a score) read the settings."""
    from core.cursor import read_mark
    from core.rerank import is_rerank_cursor, rerank_cursor_mark

    cursor = params.get("cursor")
    followed = None
    if cursor and cursor != "*" and not params.get("group_by"):
        followed = (rerank_cursor_mark(cursor) if is_rerank_cursor(cursor) else read_mark(cursor)).split()
    if has_app_context():
        g.works_search_variants = followed
