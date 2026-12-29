"""Retired keyword ids and the keyword each was merged into (oxjob #3902): British/American spelling twins, such as
feeding-behaviour -> feeding-behavior. The map is the file merged_keywords.json, {retired slug: surviving slug}.

A retired id's record answers a 301 to the survivor (ids/views.py), and the `keywords.id` filter matches both ids
(core.fields.TermField), so works not yet re-stamped with the survivor are still found."""
import json
from pathlib import Path

MERGED_KEYWORDS = json.loads(Path(__file__).with_name("merged_keywords.json").read_text(encoding="utf-8"))


def surviving_keyword(slug):
    """The surviving slug if `slug` (lower-case; bare, keywords/<slug> or the full URL) was retired, else None."""
    return MERGED_KEYWORDS.get(slug.removeprefix("https://openalex.org/").removeprefix("keywords/"))
