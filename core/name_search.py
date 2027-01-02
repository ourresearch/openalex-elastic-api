"""Small words in entity names (oxjob #3430): `The University of Oxford` finds University of Oxford.

Institutions, sources, publishers and funders are searched by name, and a name search needs every
typed word. The names keep their small words, so one `The` too many found nothing: 193 of the 200
largest institutions were lost behind it, and `Economic and Political Weekly` (stored with `&`).
Read at query time, so no index changes. Other entities don't come here: authors are called `An`
and `Will`, and the works fields drop stop words in the index.
"""
import re

from elasticsearch_dsl import Q

NAME_SEARCH_ENTITIES = ("institutions", "sources", "publishers", "funders")

# Never tell two names apart: `the`, and `and` (an index token) where a name has `&` (none).
EMPTY_WORDS = {"the", "and"}
# Often differ between a name and what people type ("University of Illinois at Urbana-Champaign"),
# but may matter (University of York, York University): a match without them ranks low.
# Not `a`: in names it is a label ("Physical Review A", "Texas A and M").
SMALL_WORDS = EMPTY_WORDS | set("an at by for in of on to with".split())
SMALL_WORDS_WEIGHT = 0.1
# A name typed in full outranks one that only holds it: `Genomics` the journal over BMC
# Genomics, `Trends in Chemistry` over TrAC Trends in Analytical Chemistry. Not higher: a near-empty
# duplicate with the typed spelling would then beat the real journal.
FULL_NAME_WEIGHT = 20
# A search that is one of a record's other names in full ("IEEE", "NASA") scores at least this before the
# citation boost (oxjob #4083). Partial matches on a short display_name score about 30 to 90, so the
# Institute outranks IEEE Computer Society, and records sharing a short name (APS) rank by citations, not by
# how few other names they list. Not higher: 200 let a wrong alternate name outrank National Louis University.
ALTERNATE_NAME_SCORE = 100
# The fields that hold an entity's other names, searched in full and in autocomplete.
ALTERNATE_NAME_FIELDS = {
    "institutions": ("display_name_acronyms", "display_name_alternatives"),
    "sources": ("abbreviated_title", "alternate_titles"),
    "publishers": ("alternate_titles",),
    "funders": ("alternate_titles",),
}
# Elasticsearch refuses a case-blind term over 1,000 characters ("input automaton is too large"),
# which was an HTTP 500: 104 a day on autocomplete (Sentry, 14 Dec 2026).
CASE_BLIND_MAX_CHARS = 900

_LEADING_THE_RE = re.compile(r"^the\s+(?=.*\w)", re.IGNORECASE)
_AND_RE = re.compile(r"(?<=\s)and(?=\s)", re.IGNORECASE)
_AMPERSAND_RE = re.compile(r"(?<=\s)&(?=\s)")


def is_name_search_index(index_name):
    return bool(index_name) and index_name.lower().startswith(NAME_SEARCH_ENTITIES)


def alternate_name_fields(index_name):
    return next((f for entity, f in ALTERNATE_NAME_FIELDS.items() if index_name.lower().startswith(entity)), ())


def _without(text, small_words):
    """`text` without these words."""
    return " ".join(word for word in text.split() if re.sub(r"^\W+|\W+$", "", word).lower() not in small_words)


def looser_names(text):
    """[(text, weight)]: the typed name without its empty words, then without any small word."""
    names = []
    without_empty = _without(text, EMPTY_WORDS)
    if re.search(r"\w", without_empty) and without_empty != " ".join(text.split()):
        names.append((without_empty, 1))
    without_small = _without(text, SMALL_WORDS)
    # Two words at least: `University of` must not become every university.
    if len(re.findall(r"\w+", without_small)) > 1 and without_small not in (
        without_empty, " ".join(text.split())
    ):
        names.append((without_small, SMALL_WORDS_WEIGHT))
    return names


def name_spellings(text):
    """The typed name without a leading `the`, its `and` also as `&` and back."""
    name = _LEADING_THE_RE.sub("", " ".join(text.split()))
    return list(dict.fromkeys([name, _AND_RE.sub("&", name), _AMPERSAND_RE.sub("and", name)]))


def case_blind_term(field, value):
    """The field's whole value is `value`, in any case of the letters A-Z."""
    if len(value) > CASE_BLIND_MAX_CHARS:
        return Q("match_none")
    return Q("term", **{field: {"value": value, "case_insensitive": True}})


def full_name_query(text):
    """Matches the records whose whole display_name is the typed name, with or without a leading
    `The`, in any case of the letters A-Z."""
    return Q(
        "bool",
        should=[
            case_blind_term("display_name.keyword", name)
            for spelling in name_spellings(text)
            for name in (spelling, f"The {spelling}")
        ],
    )


def other_name_query(text, fields):
    """Matches the records with another name that is the typed one, in any case of the letters A-Z. Use it once
    in a query: on a long name each case-blind term takes milliseconds."""
    return Q(
        "bool", should=[case_blind_term(f"{field}.keyword", name) for field in fields for name in name_spellings(text)]
    )
