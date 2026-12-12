"""OQL core v3: the scaled-back, English-first surface (oxjob #1555, Jason 2026-10-11).

Every statement starts with `get`, over the same OQO and engine (one way in: `rank` and
`break down` were dropped as input too, Jason 2026-10-20):

    get <works phrase>[, <order>]                                 a list of works
    get <things phrase>[, <order>]                                things by their own fields
    get the <numbers> of <works> by <splits>[, <order>]           a table of groups
    get the <numbers> of <works>                                  one row: the smallest table

plus optional `Show ...` (a thing's own fields) and `Only ...` (a count floor on a split)
sentences. The spec is #1555 `work/core_v3_spec.md`; its 44 cases are
`tests/oql/core_v3_cases.json`.

This module renders (OQO -> text) and parses (text -> OQO). The parser chunks the
English phrase into slots and hands each slot's conditions to today's parser as
key-value OQL, so leaf semantics (searches, links, years) stay in one place.
`render_core` returns None for an OQO that uses anything outside the core (walks,
condition groups, bins); callers fall back to today's echo.
"""
from __future__ import annotations

import re
from typing import Callable, Dict, List, Optional, Tuple

from query_translation import oql_lang as L
from query_translation.oql_pipeline import _COUNT_WORDS, _entity_type, _expr_text, english_list, link_text
from query_translation.oqo import (CORPUS_ALIASES, CORPUS_CANONICAL_PHRASE, OQO, AffiliationFilter,
                                   AuthorshipFilter, PERSON_COLUMN, PLACE_COLUMN, ROLE_COLUMN,
                                   any_role, authorship_value, is_any_role, is_role_choice,
                                   BranchFilter, GroupBy, LeafFilter, Measure, MeasureFilter, SortBy,
                                   is_collection_id, normalize_corpus)
from query_translation.oqo_canonicalizer import _sort_key
from query_translation.walks import WALK_LINKS, link_for

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------
# Works columns whose single value can be the possessive star (`[UBC]'s works`).
STAR_COLUMNS = ("authorships.institutions.lineage", "authorships.countries", "authorships.author.id")
# Works columns whose `or` list of values reads `A or B` in the phrase.
OR_LIST_COLUMNS = ("funders.id", "primary_location.source.id", "authorships.institutions.lineage",
                   "authorships.countries")

TYPE_NOUNS = {"article": "articles", "review": "reviews", "preprint": "preprints", "book": "books",
              "book-chapter": "book chapters", "dataset": "datasets",
              "conference-paper": "conference papers", "dissertation": "dissertations",
              "editorial": "editorials", "letter": "letters", "report": "reports"}
NOUN_TYPES = {v: k for k, v in TYPE_NOUNS.items()}

# yes/no works columns that read as adjectives before the noun
ADJECTIVES = {"open_access.is_oa": "open access", "is_retracted": "retracted", "is_pulled": "pulled",
              "citation_normalized_percentile.is_in_top_1_percent": "top 1% cited",
              "citation_normalized_percentile.is_in_top_10_percent": "top 10% cited"}

# negative yes/no words before the noun (cow paths, writing test 2026-10-11)
NEG_ADJECTIVES = {"is_retracted": "non-retracted", "open_access.is_oa": "closed access"}

# search bases: `about` (title, abstract, keywords) or `with ... in the <place>`; the
# broad search names all three places it reads (`search=`; it said `in the full text`,
# which read as the full text only, oxjob #1555)
SEARCH_PLACES = {"title_abstract_keywords": None, "display_name": "the title",
                 "abstract": "the abstract", "fulltext": "the title, abstract, or full text",
                 "title_and_abstract": "the title or abstract"}
# the parser's bridge: a place's key-value search word (`with X in the title` -> `title has X`)
SEARCH_FIELD_FOR = {place: L._search_word_of(base) for base, place in SEARCH_PLACES.items() if place}
# places still read but never written (the broad search's words until 2026-11-03)
_OLD_PLACES = {"the full text": SEARCH_FIELD_FOR["the title, abstract, or full text"]}


def _place_words(place: str) -> List[str]:
    """A place's words as `_Words` splits them (a comma is its own word)."""
    return re.sub(r",(?!\d)", " , ", place).split()


_PLACES_LONGEST = sorted({**SEARCH_FIELD_FOR, **_OLD_PLACES}, key=lambda w: -len(_place_words(w)))

# `in <key> [X]`: classification values that don't say their kind (Jason's #95 rule). Only
# the primary topic's columns: any of a work's topics (`topics.id`) reads in the `where`
# fallback, so the echo never covers which one it is (Jason 2026-10-12, no hidden keys)
IN_KEYS = {"sustainable_development_goals.id": "SDG",
           "primary_topic.id": "the topic", "primary_topic.subfield.id": "the subfield",
           "primary_topic.field.id": "the field", "primary_topic.domain.id": "the domain"}

# a list of things in a classification (`topics in the subfield [AI]`), both ways
THING_IN_KEYS = {"subfield.id": "the subfield", "field.id": "the field", "domain.id": "the domain"}
KEY_THING_IN = {v: k for k, v in THING_IN_KEYS.items()}

# breakdown dimensions
DIMS = {"publication_year": "year", "sustainable_development_goals.id": "SDG",
        "primary_topic.field.id": "field", "primary_topic.subfield.id": "subfield",
        "primary_topic.domain.id": "domain", "primary_topic.id": "topic", "type": "type",
        "open_access.is_oa": "open access", "open_access.oa_status": "open access status",
        "authorships.countries": "country", "authorships.institutions.lineage": "institution",
        "primary_location.source.id": "source", "funders.id": "funder",
        "primary_location.source.host_organization_lineage": "publisher",
        "language": "language", "corresponding_author_ids": "corresponding author",
        "corresponding_institution_ids": "corresponding institution",
        "is_retracted": "retracted", "is_pulled": "pulled", "authorships.author.id": "author",
        # the general form's words, now in the sentence too (oxjob #1555, 5 Nov)
        "authorships.institutions.continent": "continent",
        "authorships.institutions.type": "institution type",
        "authorships.institutions.is_global_south": "global south",
        "primary_location.source.type": "source type", "primary_location.license": "license",
        "keywords.id": "keyword"}
DIM_COLUMNS = {v: k for k, v in DIMS.items()}
_TYPE_NOUNS_LONGEST = sorted(NOUN_TYPES, key=lambda n: -len(n.split()))

# rank: group column -> the things' plural noun
THING_NOUNS = {"authorships.author.id": "authors", "authorships.institutions.lineage": "institutions",
               "authorships.countries": "countries", "primary_location.source.id": "sources",
               "primary_topic.id": "topics", "primary_topic.field.id": "fields",
               "primary_topic.subfield.id": "subfields", "funders.id": "funders",
               "primary_location.source.host_organization_lineage": "publishers"}
# a type on the things that has its own noun
THING_TYPE_NOUNS = {("institutions", "company"): "companies", ("sources", "journal"): "journals",
                    ("sources", "repository"): "repositories"}
NOUN_THINGS = {v: k for k, v in THING_NOUNS.items()}
NOUN_THING_TYPES = {v: k for k, v in THING_TYPE_NOUNS.items()}
# splits by a role or a field of the works (not things, not yes/no): their `Only` sentence's
# plural, a count floor only (`Only keywords with at least 50 works about kelp.`)
_PLURAL_OVERRIDES = {"open access status": "open access statuses"}
ONLY_PLURALS = {c: _PLURAL_OVERRIDES.get(w, w + "s") for c, w in DIMS.items()
                if c not in THING_NOUNS and getattr(L._BY_COLUMN.get(c), "kind", None) != "bool"}

# measures: (measure, column) -> name
MEASURE_NAMES = {("count", None): "count of works",
                 ("sum", "cited_by_count"): "sum of citations",
                 # in US dollars (oxjob #3093, 9 Dec 2026): apc_paid.value is each work's own currency, so its sum
                 # mixed rupiah with dollars (Michigan 2024 was topped by 7,500,000 IDR, about $470, read as $7.5M)
                 ("sum", "apc_paid.value_usd"): "sum of APCs paid",
                 ("sum", "apc_paid.value"): "sum of APCs paid in their own currencies",
                 ("mean", "fwci"): "mean FWCI", ("median", "fwci"): "median FWCI",
                 ("mean", "cited_by_count"): "mean citations",
                 ("median", "cited_by_count"): "median citations",
                 ("percent", "is_retracted"): "percent retracted",
                 ("percent", "is_pulled"): "percent pulled",
                 ("percent", "open_access.is_oa"): "percent open access",
                 ("percent", "has_abstract"): "percent with an abstract",
                 ("percent", "has_fulltext"): "percent with full text",
                 ("percent", "has_ai_disclosure"): "percent with an AI disclosure",  # oxjob #2788
                 ("percent", "has_doi"): "percent with a DOI",
                 ("percent_of_those", None): "share of the total",
                 ("value", "summary_stats.h_index"): "h-index",
                 ("value", "works_count"): "works count"}
for _col, _adj in ADJECTIVES.items():
    MEASURE_NAMES.setdefault(("percent", _col), f"percent {_adj}")
NAME_MEASURES = {v: k for k, v in MEASURE_NAMES.items()}
# a row's slice of the group one level up (the whole set with one split; each year with
# `by year and country`): the table sentence's word (oxjob #1555 D3); `share of the total` too
NAME_MEASURES["share"] = ("percent_of_those", None)
# the preposition a number takes before its works phrase
MEASURE_JOIN = {"sum of citations": "to", "sum of APCs paid": "for",
                "sum of APCs paid in their own currencies": "for"}

DEFAULT_BREAKDOWN = [("count", None), ("percent_of_those", None)]


def _default_breakdown() -> List[Measure]:
    return [Measure(*k) for k in DEFAULT_BREAKDOWN]

# own numeric fields of things, for `with an h-index above 50` and rank by own field
OWN_FIELDS = {"summary_stats.h_index": ("an h-index", "h-index"),
              "summary_stats.i10_index": ("an i10-index", "i10-index"),
              "works_count": ("a works count", "works count"),
              "cited_by_count": ("a citation count", "citation count")}
OWN_FIELD_BY_WORD = {v[1]: k for k, v in OWN_FIELDS.items()}

# order phrases for a list: (column, direction) -> words. Any other sortable column has
# words too, from its OQL name (`_sort_words`: Jason 2026-10-13 via #1658, "words for
# every order the API can do": `highest reference count first`, `alphabetical by type`)
ORDER_PHRASES = {"most cited first": ("cited_by_count", "desc"),
                 "least cited first": ("cited_by_count", "asc"),
                 "newest first": ("publication_date", "desc"),
                 "oldest first": ("publication_date", "asc"),
                 "best matches first": ("relevance_score", "desc"),
                 "highest FWCI first": ("fwci", "desc"), "lowest FWCI first": ("fwci", "asc"),
                 "alphabetical by title": ("display_name", "asc"),
                 "reverse alphabetical by title": ("display_name", "desc")}
ORDERS = {v: k for k, v in ORDER_PHRASES.items()}
ORDERS.update({("publication_year", "desc"): "newest first",       # the engine sorts years
               ("publication_year", "asc"): "oldest first"})        # by date
# The works default, "most cited (age-adjusted)" (Jason 2026-10-13 via #1658): the engine's
# ensemble. Never written when it's the default; with a search the default is best
# matches, so choosing it then is written. The other two phrasings read the same.
AGE_ADJUSTED = (SortBy("cited_by_percentile_year.max", "desc"), SortBy("cited_by_count", "desc"))
AGE_ADJUSTED_WORDS = "most cited (age-adjusted) first"
_AGE_ADJUSTED_RE = re.compile(r", (?:most cited (⟦Q\d+⟧)|most cited for their year|"
                              r"highest citation percentile by year) first$")

COMPARATOR_WORDS = _COUNT_WORDS        # `with more than 10 works ...`
WORD_COMPARATORS = {v: k for k, v in COMPARATOR_WORDS.items()}
ABOVE_WORDS = L.NUMBER_WORDS            # `with an h-index above 50`
WORD_ABOVE = {v: k for k, v in ABOVE_WORDS.items()}
_OWN_THRESHOLD = re.compile(r"with (an?) ([\w\-]+(?: count)?) (above|at least|below|at most) ([\d,.]+)")

Resolver = Optional[Callable]


class NotCore(Exception):
    """The OQO (or text) uses something outside the core; fall back to today's form. A
    parse error may carry a `fix` (the words that would read), shown after `  Fix: `."""

    def __init__(self, message: str, fix: str = ""):
        self.fix = fix
        super().__init__(message + (f"  Fix: {fix}" if fix else ""))


# Fix-its for a sentence the parser can't read (#1589's recheck, 2026-10-23: "OQL never
# guesses" promises an error with a fix). Built from the tables the parser reads.
def _numbers_fix() -> str:
    names = ["count", "share"] + [n for n in MEASURE_NAMES.values()
                                  if n not in ("count of works", "share of the total")
                                  and not n.startswith("percent ")]
    return ("the numbers are " + ", ".join(names) + ", and percent <yes/no word> (percent open "
            "access, percent retracted, ...): `get the count and mean FWCI of works about kelp by year`")


def _splits_fix() -> str:
    return ("a table splits by " + ", ".join(sorted(set(_SPLIT_WORDS), key=str.lower))
            + ": `get the count of works about kelp by year`")


def _orders_fix() -> str:
    return ("a list ends with one order after a comma: " + "; ".join(", " + p for p in ORDER_PHRASES)
            + "; or `, highest <number> first`")


_WORKS_PHRASE_FIX = ("a works phrase reads like `works since 2020 about kelp from [UBC](I141945490)`; "
                     "any other condition goes after `where` (`where type is article`)")


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------
def _link(value, column_id: str, resolver: Resolver = None) -> str:
    if isinstance(value, str) and value.startswith("col_"):
        return link_text(value, "collections", resolver)
    name = None
    if resolver is not None:
        try:
            name = L._call_resolver(resolver, value, column_id) or None
        except Exception:  # noqa: BLE001 (a name is decoration)
            name = None
    text = link_text(value, _entity_type(column_id) or "", None, name=name)
    if column_id in ("referenced_works", "cited_by"):
        text = _short_title(text)
    return text


def _short_title(link: str, limit: int = 48) -> str:
    """A work's title cut at about `limit` characters on a word boundary, with an
    ellipsis; the ID in the link is the truth (Jason's #129 note)."""
    m = re.match(r"\[(.*)\]\((.*)\)$", link)
    if not m or len(m.group(1)) <= limit:
        return link
    cut = m.group(1)[:limit].rsplit(" ", 1)[0].rstrip(" ,;:")
    return f"[{cut}…]({m.group(2)})"


def _number(v) -> str:
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if isinstance(v, int) and abs(v) >= 10000:
        return f"{v:,}"
    return str(v)


def _search_string(rows: List, resolver: Resolver = None) -> str:
    """Today's search-string text for rows on one search base, without `<field> has `."""
    text = _expr_text(rows, resolver)
    i = text.find(" has ")
    if i < 0:
        raise NotCore(f"unexpected search text: {text}")
    return _unwrap(text[i + len(" has "):])


_ONE_TERM = re.compile(r'\((\"[^"()]*\"|[^\s()"]+)\)')


def _unwrap(text: str) -> str:
    """One word or one quoted phrase needs no parentheses: `kelp`, `"forest decline"`."""
    m = _ONE_TERM.fullmatch(text)
    return m.group(1) if m else text


def _where_text(rows, resolver=None) -> str:
    return re.sub(r'(\bhas )' + _ONE_TERM.pattern, r"\1\2", _expr_text(rows, resolver))


def _years_text(ops: Dict[str, object], dates: bool = False) -> str:
    lo, hi, lt = ops.get(">="), ops.get("<="), ops.get("<")
    if not dates:
        if lt is not None and lo is not None and hi is None:
            hi, lt = lt - 1, None       # whole years: since 1990 and before 2000 = 1990–1999
        if any(len(str(v)) != 4 for v in (lo, hi, lt, ops.get("=")) if v is not None):
            raise NotCore("a year the sentence can't write")       # the parser reads 4 digits
    # every bound is said or the sentence isn't used (a dropped `before 100` changed the query)
    if len([v for v in (lo, hi, lt, ops.get("=")) if v is not None]) > (2 if lt is None else 1):
        raise NotCore("year bounds")
    if "=" in ops:
        if lo is not None or hi is not None:
            raise NotCore("year bounds")
        return f"from {ops['=']}"
    if lo is not None and hi is not None:
        return f"from {lo} through {hi}" if dates else f"from {lo}–{hi}"
    if lo is not None:
        return f"since {lo}"
    if hi is not None:
        return f"through {hi}"
    if "<" in ops:
        return f"before {ops['<']}"
    raise NotCore("year bounds")


# ---------------------------------------------------------------------------
# The works phrase
# ---------------------------------------------------------------------------
class _Leftover(Exception):
    """A works column with no phrase: it goes into the `where` clause."""


class _Works:
    """Slots of a works phrase, read from an AND list of filters. The one institution,
    country or person that defines the set is the possessive star; a column with no
    phrase goes to `where`."""

    def __init__(self, rows: List, resolver: Resolver = None, possessive: bool = True,
                 thing: Optional[str] = None, corpus: Optional[str] = None):
        self.resolver = resolver
        self.corpus = CORPUS_CANONICAL_PHRASE.get(corpus)     # `works (all corpora)`
        self.adjectives: List[str] = []
        self.type_noun = "works"
        self.years: Dict[str, object] = {}
        self.dates: Dict[str, object] = {}
        self.searches: Dict[str, List] = {}
        self.parts: Dict[str, List[str]] = {}
        self.where: List = []
        self.authors: List = []
        singles = [f for f in rows if isinstance(f, LeafFilter) and not f.is_negated
                   and f.operator == "is" and f.column_id in STAR_COLUMNS
                   and isinstance(f.value, str) and not is_collection_id(f.value)]
        self.star = singles[0] if possessive and len(singles) == 1 else None
        for f in rows:
            if f is self.star:
                continue
            try:
                self._read_one(f, thing)
            except _Leftover:
                self.where.append(f)

    def _add(self, slot: str, text: str):
        self.parts.setdefault(slot, []).append(text)

    def _read_one(self, f, thing):
        r = self.resolver
        if isinstance(f, AuthorshipFilter):
            # `with [Jane Smith](A1) in the role [Software](software)` (oxjob #2537)
            self._add("role", authorship_phrase(f, r))
            return
        if isinstance(f, LeafFilter) and f.operator == "is" and is_collection_id(f.value):
            raise _Leftover()     # `institution is (col_x)`: no phrase says it (`get (col_x)'s works`)
        base = L._search_base(f)
        if base in SEARCH_PLACES:
            self.searches.setdefault(base, []).append(f)
            return
        if isinstance(f, BranchFilter):
            # an `or` list of one column's values reads `A or B` (funders, sources)
            if (f.join == "or" and not f.is_negated
                    and all(isinstance(lf, LeafFilter) and lf.operator == "is"
                            and not lf.is_negated for lf in f.filters)
                    and len({lf.column_id for lf in f.filters}) == 1):
                col = f.filters[0].column_id
                if col in OR_LIST_COLUMNS:
                    self._slot_for(col, " or ".join(_link(lf.value, col, r) for lf in f.filters), thing)
                    return
            raise _Leftover()
        if (isinstance(f, LeafFilter) and f.column_id in NEG_ADJECTIVES and f.operator == "is"
                and isinstance(f.value, bool) and f.is_negated == f.value):
            self.adjectives.append(NEG_ADJECTIVES[f.column_id])     # `it's not retracted`
            return
        if not isinstance(f, LeafFilter) or f.is_negated:
            raise _Leftover()
        col, val, op = f.column_id, f.value, f.operator
        if val is None:
            raise _Leftover()       # `institution is unknown` has no phrase; it was `from (None)`
        if col in ADJECTIVES and val is True and op == "is":
            self.adjectives.append(ADJECTIVES[col])
        elif col == "type" and op == "is" and val in TYPE_NOUNS and self.type_noun == "works":
            self.type_noun = TYPE_NOUNS[val]
        elif col == "publication_year" and isinstance(val, int):
            key = {"is": "=", ">=": ">=", "<=": "<=", "<": "<", ">": ">="}.get(op)
            if key is None:
                raise _Leftover()
            self.years[key] = val + 1 if op == ">" else val
        elif col in ("from_publication_date", "to_publication_date") and op == "is":
            self.dates[">=" if col.startswith("from") else "<="] = val
        elif op == "in collection":
            if col == "referenced_works":
                self._add("citing", f"citing works in the collection {_link(val, col, r)}")
            elif col in _BARE_COLLECTION_COLUMNS:
                self._add("in", f"in the collection {_link(val, col, r)}")
            else:
                # `in the collection [X]` reads back as X's own column, so any other column
                # (corresponding institution or author, a work type) keeps its field in the
                # `where` part, or the echo silently widens the query (oxjob #885)
                raise _Leftover()
        elif op != "is" or isinstance(val, OQO):
            raise _Leftover()
        elif col == "authorships.author.id":
            self.authors.append(val)
        else:
            self._slot_for(col, _link(val, col, r), thing)

    def _slot_for(self, col, link, thing):
        if col == "authorships.institutions.lineage":
            self._add("from", f"co-authored with {link}" if thing == "institutions" else f"from {link}")
        elif col in ("authorships.countries", "authorships.institutions.continent"):
            self._add("from", f"from {link}")
        elif col == "corresponding_author_ids":
            self._add("role", f"with {link} as corresponding author")
        elif col == "primary_location.source.id":
            self._add("in", f"in {link}")
        elif col in IN_KEYS:
            self._add("in", f"in {IN_KEYS[col]} {link}")
        elif col == "funders.id":
            self._add("funded", f"funded by {link}")
        elif col == "primary_location.source.host_organization_lineage":
            self._add("published", f"published by {link}")
        elif col == "primary_location.license":
            self._add("license", f"under the {link} license")
        elif col == "referenced_works":
            self._add("citing", f"citing {link}")
        elif col == "cited_by":
            self._add("citing", f"cited by {link}")
        else:
            raise _Leftover()

    def time_text(self) -> str:
        if self.dates:
            return _years_text(self.dates, dates=True)
        if self.years:
            return _years_text(self.years)
        return ""

    def text(self, all_works: bool = False, keep_time: bool = True) -> str:
        r = self.resolver
        words: List[str] = []
        if self.star is not None:
            words.append(_link(self.star.value, self.star.column_id, r) + "'s")
        words += self.adjectives
        noun = self.type_noun
        if all_works and noun == "works" and not self._has_conditions():
            noun = "all works"
        words.append(noun)
        if self.corpus:
            words.append(f"({self.corpus})")
        if keep_time and self.time_text():
            words.append(self.time_text())
        for base in SEARCH_PLACES:
            if base in self.searches:
                s = _search_string(self.searches[base], r)
                words.append(f"about {s}" if SEARCH_PLACES[base] is None
                             else f"with {s} in {SEARCH_PLACES[base]}")
        words += self.parts.get("citing", [])
        froms = self.parts.get("from", [])
        plain = [x[len("from "):] for x in froms if x.startswith("from ")]
        if len(plain) > 1:
            # works with every one of these places: `from both [Oxford] and [Cambridge]`, not
            # `from [Oxford] from [Cambridge]` (#1744's demo, B4)
            joined = ("both " if len(plain) == 2 else "all of ") + english_list(plain)
            froms = [x for x in froms if not x.startswith("from ")] + ["from " + joined]
        words += froms
        if len(self.authors) == 1:
            words.append(f"by {_link(self.authors[0], 'authorships.author.id', r)}")
        elif self.authors:
            words.append("co-authored by " + english_list(
                [_link(a, "authorships.author.id", r) for a in self.authors]))
        words += self.parts.get("role", [])
        for slot in ("in", "published", "funded", "license"):
            words += self.parts.get(slot, [])
        if self.where:
            words.append("where " + _where_text(self.where, r))
        return " ".join(words)

    def _has_conditions(self) -> bool:
        return bool(self.star or self.adjectives or self.searches or self.parts or self.where
                    or self.authors or self.years or self.dates)


_works = _Works


# ---------------------------------------------------------------------------
# Measures
# ---------------------------------------------------------------------------
def _measure_name(m: Measure) -> str:
    """A measure's name, from the one table the parser reads too (so the echo always
    parses back); any other measure keeps today's echo."""
    name = MEASURE_NAMES.get((m.measure, m.column_id))
    if name is None:
        raise NotCore(f"no core name for {m.measure} {m.column_id}")
    return name


def _show(measures: List[Measure], thing: Optional[str] = None) -> str:
    return "Show " + english_list([MEASURE_NAMES.get((m.measure, m.column_id)) or _show_word(m.column_id, thing)
                                   or _measure_name(m) for m in measures]) + "."


def _show_word(col: str, thing: Optional[str]) -> Optional[str]:
    """An own field's word in `Show` (`last known institution` beside authors, `country`
    beside institutions): the general form's word, when it reads back on the things."""
    if not thing:
        return None
    word = L.own_field_word(col) or L._oql_field(col)[0]
    return word if L._word_column(thing, word) == col else None


def _show_field(name: str, thing: Optional[str]) -> Measure:
    """A `Show` name: a number's name, else a field of the split's things."""
    try:
        return _measure_named(name)
    except NotCore:
        col = L._word_column(thing, name) if thing else None
        fld = L._BY_COLUMN.get(col) if col else None
        if col is None or not L._is_column_of(col, thing) or (fld and fld.kind in ("search", "collection")):
            raise
        return Measure("value", col)


def _thing_split(groups) -> Optional[str]:
    """The plural of the things a table splits by (`authors`), if it splits by things."""
    return next((THING_NOUNS[g.column_id] for g in groups
                 if g.column_id in THING_NOUNS and g.values is None), None)


# ---------------------------------------------------------------------------
# The things phrase (rank, and lists of things)
# ---------------------------------------------------------------------------
def _thing_parts(where, noun: str, resolver=None) -> Tuple[str, List[str], List, Optional[MeasureFilter]]:
    """(noun, phrases, leftovers, count filter) from a group's `where` tree."""
    parts: List[str] = []
    left: List = []
    count = None
    items = _and_items(where) if where is not None else []
    excluded = _excluded(items)
    except_text = _except_text(excluded, noun, resolver) if excluded else None   # base noun here
    for f in items:
        if f in excluded:
            if f is excluded[0]:
                parts.append(except_text)
            continue
        if (text := _record_text(f, resolver)) is not None:
            parts.append(text)
        elif isinstance(f, MeasureFilter) and f.measure == "count" and not f.is_negated \
                and f.operator in COMPARATOR_WORDS:
            count = f
        elif isinstance(f, LeafFilter) and f.column_id == "type" and not f.is_negated \
                and (noun, f.value) in THING_TYPE_NOUNS:
            noun = THING_TYPE_NOUNS[(noun, f.value)]
        elif (text := _own_place(f, noun, resolver)) is not None:
            parts.append(text)
        elif _is_own_threshold(f):
            parts.append(_own_threshold_text(f))
        else:
            left.append(f)
    return noun, parts, left, count


def _own_place(f, noun: str, resolver=None) -> Optional[str]:
    """A thing's own place: `in [Sweden](SE)`, `in [Africa](Q15)` (an author's place is
    their record, `_record_text`, so no continent for authors)."""
    if not isinstance(f, LeafFilter) or f.is_negated or f.operator != "is":
        return None
    if f.column_id == L._THING_IN.get(noun, "country_code"):   # the parser's place columns
        return f"in {_link(f.value, 'authorships.countries', resolver)}"
    if f.column_id == "continent" and noun != "authors":
        return f"in {_link(f.value, 'authorships.institutions.continent', resolver)}"
    return None


def _excluded(items) -> List:
    """`that institution is not ...`: the things left out by their own ID."""
    return [f for f in items if isinstance(f, LeafFilter) and f.column_id == "ids.openalex"
            and f.is_negated and f.operator == "is"]


def _except_text(excluded, noun: str, resolver=None) -> str:
    """`except [Kenya](KE)` / `except ([A](I1), [B](I2))` (found by #1744's demo, B5 and B6);
    `noun` is the things' base noun."""
    links = [_link(f.value, NOUN_THINGS[noun], resolver) for f in excluded]
    return "except " + (links[0] if len(links) == 1 else "(" + ", ".join(links) + ")")


def _and_items(node) -> List:
    if isinstance(node, BranchFilter) and node.join == "and" and not node.is_negated:
        return L._flatten_and(node)
    return [node]


def _is_own_threshold(f) -> bool:
    return (isinstance(f, LeafFilter) and f.column_id in OWN_FIELDS and f.operator in ABOVE_WORDS
            and not f.is_negated)


def _own_threshold_text(f: LeafFilter) -> str:
    """`with an h-index above 50`"""
    return f"with {OWN_FIELDS[f.column_id][0]} {ABOVE_WORDS[f.operator]} {_number(f.value)}"


# ---------------------------------------------------------------------------
# One authorship (oxjob #2537): `with [Jane Smith](A1) in the role [Software](software)`,
# `with an author listing [UBC](I1) on the work`, and on a split `by author in the role
# [Data curation](data-curation)`. "Listing ... on the work" is the institution the person
# put on that work, apart from `from [UBC]` (anyone on the work) and `at [UBC]` (the
# person's profile); "in the role" reads right for every role, editor and translator too.
# ---------------------------------------------------------------------------


def seat_words(leaves, resolver: Resolver = None, person: bool = True) -> Tuple[Optional[str], str]:
    """(the person's link or None, the rest: `listing [UBC] on the work in the role
    [Software]`) for one authorship's conditions; NotCore for anything else."""
    who, insts, roles, choices, any_role = None, [], [], [], False
    for f in leaves:
        if is_any_role(f):
            any_role = True
            continue
        if is_role_choice(f):
            choices.append(_or_list([_link(c.value, c.column_id, resolver) for c in f.filters]))
            continue
        if not isinstance(f, LeafFilter) or f.is_negated or f.operator != "is" or not isinstance(f.value, str):
            raise NotCore("an authorship condition with no words")
        if f.column_id == PERSON_COLUMN and person and who is None:
            who = _link(f.value, f.column_id, resolver)
        elif f.column_id == PLACE_COLUMN:
            insts.append(_link(f.value, f.column_id, resolver))
        elif f.column_id == ROLE_COLUMN:
            roles.append(_link(f.value, f.column_id, resolver))
        else:
            raise NotCore(f"no words for {f.column_id} on one authorship")
    words = []
    if insts:
        words.append(f"listing {english_list(insts)} on the work")
    if roles:
        words.append(f"in the role {roles[0]}" if len(roles) == 1
                     else f"in the roles {english_list(roles)}")
    words += [f"in the role {c}" for c in choices]        # `in the role [A] or [B]`
    if any_role:
        words.append("in any role")
    return who, " ".join(words)


def _or_list(items: List[str]) -> str:
    """`a or b`, `a, b, or c`."""
    return " or ".join(items) if len(items) <= 2 else ", ".join(items[:-1]) + ", or " + items[-1]


def authorship_phrase(f: AuthorshipFilter, resolver: Resolver = None) -> str:
    """A works condition on one authorship, as words."""
    if f.is_negated:
        raise NotCore("a negated authorship condition")
    who, rest = seat_words(f.filters, resolver)
    if not rest and who is None:
        raise NotCore("an empty authorship condition")
    return f"with {who or 'an author'}" + (f" {rest}" if rest else "")


def _record_text(f, resolver=None) -> Optional[str]:
    """An author's record as words, or None: `at [UBC](I141945490) in 2+ years since 2022`,
    as today's parser reads it. No years is any year, plain `at` / `in` (Jason 2026-10-12);
    today's parser keeps that as a plain leaf on the record's column."""
    if f.is_negated:
        # `never at [UBC]` (its general form leaked the column id, #1589's recheck 2026-10-23)
        if isinstance(f, LeafFilter) and f.operator == "is" and f.column_id in L._AT_EVER.values():
            country = f.column_id.endswith("country_code")
            col = "authorships.countries" if country else "authorships.institutions.lineage"
            return f"never {'in' if country else 'at'} {_link(f.value, col, resolver)}"
        return None
    if isinstance(f, AffiliationFilter):
        since, through, min_years = f.since, f.through, f.min_years
    elif isinstance(f, LeafFilter) and f.operator == "is" and f.column_id in L._AT_EVER.values():
        since = through = min_years = None
    else:
        return None
    country = f.column_id.endswith("country_code")
    link = _link(f.value, "authorships.countries" if country else "authorships.institutions.lineage",
                 resolver)
    years = {k: v for k, v in ((">=", since), ("<=", through)) if v is not None}
    return (f"in {link}" if country else f"at {link}") \
        + (f" in {min_years}+ years" if min_years else "") + (" " + _years_text(years) if years else "")


# ---------------------------------------------------------------------------
# Sentences
# ---------------------------------------------------------------------------
def render_core(oqo: OQO, resolver: Resolver = None) -> Optional[str]:
    """The core v3 echo of `oqo`, or None when it uses something outside the core."""
    # conditions read in the entity's own words (`subfield`, not `topics.subfield.id`,
    # on authors), as the pipeline renderer sets it for its walks
    tok = L._RENDER_ENTITY.set(oqo.get_rows)
    try:
        return _render(oqo, resolver)
    except (NotCore, _Leftover):
        return None
    finally:
        L._RENDER_ENTITY.reset(tok)


def _render(oqo: OQO, resolver: Resolver) -> str:
    if oqo.walks or oqo.each or oqo.sample:
        raise NotCore("walks and samples")
    if oqo.corpus not in (None, "core") and (oqo.get_rows != "works"
                                             or oqo.corpus not in CORPUS_CANONICAL_PHRASE):
        raise NotCore("a corpus belongs to works")
    if any(g.conditions is not None or g.bins is not None for g in oqo.group_by):
        raise NotCore("condition groups and bins")
    if oqo.get_rows != "works":
        if oqo.group_by or oqo.calculate:
            raise NotCore("a non-works start with splits")
        return _things_list(oqo, resolver)
    if not oqo.group_by:
        if oqo.calculate:
            return _number_sentence(oqo, resolver)
        return _works_list(oqo, resolver)
    return _table(oqo, resolver)


def _is_age_adjusted(sort_by) -> bool:
    keys = [(x.column_id, x.direction) for x in sort_by]
    ensemble = [(x.column_id, x.direction) for x in AGE_ADJUSTED]
    return bool(keys) and keys[0] == ensemble[0] and all(
        k in ensemble or k == ("id", "asc") for k in keys)


# things whose default order isn't most works: awards, newest start year first (oxjob #2168;
# the engine's list with its tie-breaks is awards.views.DEFAULT_SORT, which
# execution._resolve_entity reads); locations go by work, which has no words
_THINGS_DEFAULT_SORT = {"awards": SortBy("start_year", "desc"), "locations": None,
                        "clinical-trials": SortBy("cited_by_count", "desc")}   # oxjob #3262: most cited first


def _is_default_order(sort_by, entity: str, has_search: bool) -> bool:
    """The entity's default order (best matches with a search; else works: most cited
    (age-adjusted), awards: newest start year, other things: most works), which the text
    never writes (Jason 2026-10-13). A thing's is its one first key: the API breaks its
    ties with the default's other keys (core.sort.with_tie_break), so it runs the same."""
    first = (sort_by[0].column_id, sort_by[0].direction)
    if has_search:
        return first == ("relevance_score", "desc")
    if entity == "works":
        return _is_age_adjusted(sort_by)
    own = _THINGS_DEFAULT_SORT.get(entity)
    if own is not None:      # awards (oxjob #2168): their own first key, never most works
        return first == (own.column_id, own.direction) and len(sort_by) == 1
    return first == ("works_count", "desc") and len(sort_by) == 1


def default_order_words(oqo) -> Optional[str]:
    """The name of a query's default order, never written in the text (Jason 2026-10-13),
    for the website's sort menu (oxjob #1658): best matches with a search; works: most cited
    (age-adjusted); awards: highest start year (#2168); other things and tables: most works;
    years: oldest first (#1555 D4). None for one number (no order) or a default with no words."""
    if oqo.group_by:
        return "oldest first" if oqo.group_by[0].column_id == "publication_year" \
            else "most works first"
    if oqo.calculate:
        return None
    if _has_search(oqo.filter_rows):
        return "best matches first"
    if oqo.get_rows == "works":
        return AGE_ADJUSTED_WORDS
    if oqo.get_rows in _THINGS_DEFAULT_SORT:
        s = _THINGS_DEFAULT_SORT[oqo.get_rows]
        return _sort_words(oqo.get_rows, s) if s else None
    return "most works first"


def _column_word(entity: str, cid: str) -> Optional[str]:
    """A column's OQL name on `entity`, only when it reads back as that column."""
    if entity != "works":
        w = L._entity_word(entity, cid)
        if w:
            return w
    fld = L._BY_COLUMN.get(cid)
    if fld is not None and L._word_column(entity, fld.oql) == cid:
        return fld.oql
    return None


def _sort_words(entity: str, s: SortBy) -> Optional[str]:
    """Words for one sort key: a named order, or the general pattern by the column's kind
    (`highest reference count first`, `latest created date first`, `open access first`,
    `alphabetical by type`, `in source ID order`: an ID column sorts by the ID, not the name)."""
    desc = s.direction == "desc"
    if (s.column_id, s.direction) in ORDERS:
        return ORDERS[(s.column_id, s.direction)]
    if s.column_id in OWN_FIELDS:
        return f"{'highest' if desc else 'lowest'} {OWN_FIELDS[s.column_id][1]} first"
    word = _column_word(entity, s.column_id)
    fld = L._word_field(entity, word) if word else None     # the Field the words read back as
    if fld is None or fld.column != s.column_id:
        return None
    if fld.kind == "num":
        return f"{'highest' if desc else 'lowest'} {word} first"
    if fld.kind == "date":
        return f"{'latest' if desc else 'earliest'} {word} first"
    if fld.kind == "bool":
        return f"{word} {'first' if desc else 'last'}"
    if fld.kind in ("string", "enum"):
        return f"{'reverse ' if desc else ''}alphabetical by {word}"
    if fld.kind == "id":
        return f"in {'reverse ' if desc else ''}{word} ID order"
    return None


def _order_text(sort_by: List[SortBy], entity: str = "works", has_search: bool = False) -> str:
    if not sort_by or _is_default_order(sort_by, entity, has_search):
        return ""
    if entity == "works" and _is_age_adjusted(sort_by):
        return ", " + AGE_ADJUSTED_WORDS
    words = _sort_words(entity, sort_by[0])
    if words is None:
        raise NotCore(f"no core words for sorting by {sort_by[0].column_id}")   # it must parse back
    return ", " + words


def _has_search(rows) -> bool:
    return any(isinstance(f, LeafFilter) and ".search" in (f.column_id or "")
               or isinstance(f, BranchFilter) and _has_search(f.filters) for f in rows or [])


def _works_list(oqo, resolver):
    w = _works(oqo.filter_rows, resolver, corpus=oqo.corpus)
    return "get " + w.text() + _order_text(oqo.sort_by, "works", _has_search(oqo.filter_rows))


def _number_sentence(oqo, resolver):
    w = _works(oqo.filter_rows, resolver, corpus=oqo.corpus)
    names = []
    for m in oqo.calculate:
        n = _measure_name(m)
        names.append("count" if n == "count of works" else n)
    join = MEASURE_JOIN.get(names[-1], "of")     # `sum of citations to works`, as tables say it
    return f"get the {english_list(names)} {join} {w.text()}"


def _things_list(oqo, resolver):
    noun = oqo.get_rows
    parts, thresholds, left = [], [], []
    excluded = _excluded(oqo.filter_rows)
    for f in oqo.filter_rows:
        if f in excluded:
            if f is excluded[0]:
                parts.append(_except_text(excluded, oqo.get_rows, resolver))
        elif isinstance(f, LeafFilter) and f.column_id == "type" and not f.is_negated \
                and (noun, f.value) in THING_TYPE_NOUNS and noun == oqo.get_rows:
            noun = THING_TYPE_NOUNS[(noun, f.value)]
        elif (text := _record_text(f, resolver)) is not None:
            parts.append(text)
        elif isinstance(f, LeafFilter) and not f.is_negated and f.operator == "is" \
                and f.column_id in THING_IN_KEYS:
            parts.append(f"in {THING_IN_KEYS[f.column_id]} {_link(f.value, f.column_id, resolver)}")
        elif (text := _own_place(f, noun, resolver)) is not None:
            parts.append(text)
        elif _is_own_threshold(f) and oqo.get_rows in NOUN_THINGS:     # the words core reads back for things
            thresholds.append(f)
        else:
            left.append(f)
    parts += [_own_threshold_text(f) for f in thresholds]
    if left:
        parts.append("where " + _where_text(left, resolver))
    phrase = " ".join([noun] + parts)
    # a list sorted by its own field is still a list (oxjob #1555 D1): the order goes at the
    # end, a threshold stays a condition
    return "get " + phrase + _order_text(oqo.sort_by, oqo.get_rows, _has_search(oqo.filter_rows))


def _dim_words(g, word: str, w, resolver) -> str:
    """A split's word, then the year range (`year since 2004`), then its listed values
    (`country in ([Canada](CA), ...)`, `institution in the collection [X](col_x)`): the
    order `_parse_dim` reads."""
    if g.column_id == "publication_year" and w.time_text():
        word += " " + w.time_text()
    if g.values is not None:
        if len(g.values) == 1 and isinstance(g.values[0], str) and g.values[0].startswith("col_"):
            word += f" in the collection {_link(g.values[0], g.column_id, resolver)}"
        else:
            word += " in (" + ", ".join(_link(v, g.column_id, resolver) for v in g.values) + ")"
    return word


def key_order_is_alphabetical(col: str) -> bool:
    """A split's key order reads `alphabetical by <split>` (text, codes, yes/no), not
    `in <split> ID order`. The engine sorts a split of codes by name on the same rule, so
    the words stay true (oxjob #1658: `alphabetical by country` sorted country codes)."""
    fld = L._BY_COLUMN.get(col)
    return fld is not None and fld.kind in ("string", "enum", "bool")


def _key_order(col: str, word: str, desc: bool) -> str:
    """A split's own-key order: `, alphabetical by type` or `, in institution ID order`
    (an ID column sorts by the ID, not the name)."""
    if key_order_is_alphabetical(col):
        return f", {'reverse ' if desc else ''}alphabetical by {word}"
    return f", in {'reverse ' if desc else ''}{word} ID order"


# ---------------------------------------------------------------------------
# Tables of groups (oxjob #1555, D1-D3, 2026-10-20): one sentence for every table,
# numbers first, `get the <numbers> of <works> by <splits>[, <order>]`, the way one number
# already reads. The sentence names the shape, never the order: a column sort changes only
# the order words at the end. Which groups sit on their split (`by author at [UBC]`), apart
# from which works; a count floor is its `Only` sentence; a thing's own fields not in the
# order are `Show`. `rank` and `break down` are gone, as input too (Jason 2026-10-20).
# ---------------------------------------------------------------------------

THING_SINGULAR = {"authors": "author", "institutions": "institution", "countries": "country",
                  "sources": "source", "journals": "journal", "repositories": "repository",
                  "companies": "company", "topics": "topic", "fields": "field",
                  "subfields": "subfield", "funders": "funder", "publishers": "publisher"}
SINGULAR_THING = {v: k for k, v in THING_SINGULAR.items()}
_SPLIT_WORDS = sorted(set(DIM_COLUMNS) | set(SINGULAR_THING), key=len, reverse=True)
_BY_SPLIT = re.compile(r" by (?:%s)\b" % "|".join(re.escape(w) for w in _SPLIT_WORDS))
_SPLIT_AND = re.compile(r"\s+and\s+(?=(?:%s)\b)" % "|".join(re.escape(w) for w in _SPLIT_WORDS))


# a number's short name in a sentence (the editor's autocomplete reads it too, #1597)
TABLE_NAMES = {"count of works": "count", "share of the total": "share"}


def _table_name(m: Measure) -> str:
    """A number's name in the table sentence: `count`, `share`, else the measure's name."""
    name = _measure_name(m)
    return TABLE_NAMES.get(name, name)


def _table(oqo, resolver):
    if len(oqo.group_by) > 2:
        raise NotCore("three splits")
    measures = list(oqo.calculate) or [Measure("count")]
    nums = [m for m in measures if m.measure != "value"] or [Measure("count")]
    own = [m for m in measures if m.measure == "value"]
    thing = _thing_split(oqo.group_by)
    for m in own:
        if m.column_id not in OWN_FIELDS and _show_word(m.column_id, thing) is None:
            raise NotCore(f"no words for {m.column_id}")
    possessive = not any(g.column_id in STAR_COLUMNS for g in oqo.group_by)
    w = _works(oqo.filter_rows, resolver, possessive=possessive, thing=thing, corpus=oqo.corpus)
    year_dim = any(g.column_id == "publication_year" for g in oqo.group_by)
    works_text = w.text(all_works=True, keep_time=not year_dim)
    splits, only = [], []
    for g in oqo.group_by:
        if g.values is not None:
            if g.column_id not in DIMS:
                raise NotCore("a list on a split with no word")
            word = _dim_words(g, DIMS[g.column_id], w, resolver)
        elif g.column_id in ONLY_PLURALS and g.where is not None:
            # `by corresponding author. Only corresponding authors with at least 10 works ...`
            count = g.where
            if not (isinstance(count, MeasureFilter) and count.measure == "count"
                    and not count.is_negated and count.operator in COMPARATOR_WORDS):
                raise NotCore("which groups, on a field split: only a count floor")
            word = _dim_words(g, DIMS[g.column_id], w, resolver)     # `year since 2015`
            only.append(f"Only {ONLY_PLURALS[g.column_id]} with {COMPARATOR_WORDS[count.operator]} "
                        f"{_number(count.value)} {w.text(keep_time=True)}.")
        elif g.same_authorship is not None:
            # `by author listing [UBC](I1) on the work` (oxjob #2537)
            if g.column_id != PERSON_COLUMN or any(x is not None for x in (g.where, g.values, g.bins, g.conditions)):
                raise NotCore("one authorship's conditions on a split other than a plain author split")
            _who, rest = seat_words(g.same_authorship, resolver, person=False)
            if not rest:
                raise NotCore("an empty authorship condition on a split")
            word = f"author {rest}"
        elif g.where is not None:
            if g.column_id not in THING_NOUNS:
                raise NotCore("which groups, on a split with no things")
            noun, parts, left, count = _thing_parts(g.where, THING_NOUNS[g.column_id], resolver)
            if any(L._has_measure_filter(x) for x in left):
                # `where mean citations of those works is above 50`: a number other than the
                # count; the general form says it (the condition writer has no words for it)
                raise NotCore("which groups, by a number other than the count")
            if left:
                # the things' own fields no phrase says, key-value in their own words, last
                # (`by author where last known institution is [X]`), as `_parse_things` reads
                # them; an `and <split word>` inside would read as a second split
                tok = L._RENDER_ENTITY.set(THING_NOUNS[g.column_id])
                try:
                    where = _where_text(left, resolver)
                finally:
                    L._RENDER_ENTITY.reset(tok)
                if _SPLIT_AND.search(where):
                    raise NotCore("which groups, with words that read as a second split")
                parts.append("where " + where)
            word = " ".join([THING_SINGULAR[noun]] + parts)
            if count is not None:
                only.append(f"Only {noun} with {COMPARATOR_WORDS[count.operator]} "
                            f"{_number(count.value)} {w.text(keep_time=True)}.")
        elif g.column_id in DIMS:
            word = _dim_words(g, DIMS[g.column_id], w, resolver)
        elif g.column_id in THING_NOUNS:
            word = THING_SINGULAR[THING_NOUNS[g.column_id]]
        else:
            raise NotCore(f"no word for splitting by {g.column_id}")
        splits.append(word)
    order, sorted_own = _table_order(oqo, measures)
    names = english_list([_table_name(m) for m in nums])
    join = MEASURE_JOIN.get(_measure_name(nums[-1]), "of")
    text = f"get the {names} {join} {works_text} by {' and '.join(splits)}{order}"
    shown = [m for m in own if m is not sorted_own]
    extras = ([_show(shown, thing)] if shown else []) + only
    return text + (". " + " ".join(extras) if extras else "")


def _table_order(oqo, measures) -> Tuple[str, Optional[Measure]]:
    """The order words, or "" for the default (most works first; years oldest first), and
    the own-field measure the order names (it shows the column, so no `Show` for it)."""
    if not oqo.sort_by:
        return "", None
    s = oqo.sort_by[0]
    desc = s.direction == "desc"
    first = oqo.group_by[0].column_id
    year_first = first == "publication_year"
    if s.column_id == "count":
        if desc:
            return (", most works first" if year_first else ""), None
        return ", fewest works first", None
    if s.column_id == "key":
        if year_first:
            return (", newest first" if desc else ""), None
        word = DIMS.get(first) or THING_SINGULAR.get(THING_NOUNS.get(first, ""), "")
        return _key_order(first, word, desc), None
    m = next((m for m in measures if m.key == s.column_id), None)
    if m is None:
        raise NotCore(f"an order by {s.column_id}, which the table doesn't show")
    word = "highest" if desc else "lowest"
    if len(measures) == 1 and m.measure != "value":
        return f", {word} first", None      # one number: `highest first` says enough
    if m.measure == "value" and m.column_id not in OWN_FIELDS:
        raise NotCore(f"an order by {m.column_id}, which has no order words")
    name = OWN_FIELDS[m.column_id][1] if m.measure == "value" else _table_name(m)
    return f", {word} {name} first", (m if m.measure == "value" else None)


# ===========================================================================
# Parsing: text -> OQO
# ===========================================================================
_LINK = re.compile(r"\[([^\[\]]*)\]\(([^()\s]+)\)")
# a link with no name, `(I141945490)`: the echo on executed queries carries bare IDs (no
# lookups), and the name is optional (2026-10-08), so it reads as a link too
_BARE_LINK = re.compile(r"(?<![\]\w])\(([WAISFPTQ]\d+|col_\w+)\)")
_ANY_LINK = re.compile(_LINK.pattern + "|" + _BARE_LINK.pattern)
_QUOTE = re.compile(r'"[^"]*"')


class _Text:
    """The statement with links, quoted strings and parenthesized groups held aside as
    single tokens (⟦L0⟧, ⟦Q0⟧, ⟦P0⟧), so the phrase grammar reads plain words."""

    def __init__(self, text: str):
        self.links: List[Tuple[str, str]] = []
        self.chunks: List[str] = []
        text = " ".join(text.split())
        text = _LINK.sub(self._keep_link, text)
        text = _BARE_LINK.sub(lambda m: self._keep_link_parts("", m.group(1)), text)
        text = _QUOTE.sub(self._keep, text)
        self.text = self._groups(text)

    def _keep_link(self, m):
        return self._keep_link_parts(m.group(1), m.group(2))

    def _keep_link_parts(self, name: str, id_: str) -> str:
        self.links.append((name, id_))
        return f"⟦L{len(self.links) - 1}⟧"

    def _keep(self, m):
        self.chunks.append(m.group(0))
        return f"⟦Q{len(self.chunks) - 1}⟧"

    def _groups(self, text: str) -> str:
        out, depth, start = [], 0, 0
        for i, ch in enumerate(text):
            if ch == "(":
                if depth == 0:
                    start = i
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    raise NotCore("unbalanced parentheses")
                if depth == 0:
                    self.chunks.append(text[start:i + 1])
                    out.append(f"⟦Q{len(self.chunks) - 1}⟧")
                continue
            if depth == 0:
                out.append(ch)
        if depth:
            raise NotCore("unbalanced parentheses")
        return "".join(out)

    def restore(self, s: str) -> str:
        """The original text of a held-aside span (links back as `[name](ID)`)."""
        while "⟦Q" in s:
            s = re.sub(r"⟦Q(\d+)⟧", lambda m: self.chunks[int(m.group(1))], s)
        def link(m):
            name, id_ = self.links[int(m.group(1))]
            return f"[{name}]({id_})" if name else f"({id_})"
        return re.sub(r"⟦L(\d+)⟧", link, s)

    def link_id(self, tok: str) -> Optional[str]:
        m = re.fullmatch(r"⟦L(\d+)⟧(?:'s)?", tok)
        return self.links[int(m.group(1))][1] if m else None


_KINDS = ("institutions", "authors", "sources", "funders", "publishers", "topics", "works",
          "continents", "countries")


def _kind_of(id_: str) -> Optional[str]:
    """The entity an ID's shape names (`I1` institutions, `KE` countries, `Q48`
    continents), from today's parser's table of ID shapes."""
    if id_.startswith("col_"):
        return "collections"
    return next((k for k in _KINDS if L._is_entity_id(k, id_)), None)


# the columns a bare `in the collection [X]` parses to, one per kind of collection (the
# parser's `_works_column`, and `collection` for a works collection): the only columns the
# echo may write that way
_BARE_COLLECTION_COLUMNS = frozenset(
    {"collection", "authorships.institutions.continent"} | set(WALK_LINKS.values()))


def _works_column(kind: Optional[str]) -> Optional[str]:
    """The works column a thing of this kind narrows (`institutions` -> lineage)."""
    if kind == "continents":
        return "authorships.institutions.continent"
    return link_for(kind) if kind else None


_YEAR = r"(\d{4})"
_RANGE = re.compile(r"(\d{4})\s*[–-]\s*(\d{4})$")
# a year's word and the bound it sets (`since 2020`). The parser and the editor's
# autocomplete (oql_core_context, oxjob #1597) read this one table
YEAR_OPS = {"since": ">=", "from": "is", "in": "is", "before": "<", "through": "<="}
# `<words> [X]` slots of a works phrase that take one link or an `or` list: the words and
# the works column the links narrow (also read by the editor's autocomplete, #1597)
LINK_SLOTS = {"co-authored with": "authorships.institutions.lineage",
              "published by": "primary_location.source.host_organization_lineage",
              "funded by": "funders.id"}
_LINK_SLOT_WORDS = [(tuple(p.split()), col) for p, col in LINK_SLOTS.items()]
# the kinds of place `from [X]` takes
FROM_KINDS = ("institutions", "countries", "continents")
# `from [X]` and `in [X]` read either way for a place, an institution or a journal ("works
# in Austria", "papers from Nature"); the echo writes `from` for places, `in` for journals
_FROM_OR_IN_KINDS = FROM_KINDS + ("sources",)
# the fix when `from`/`in` meet another kind of link: the words it takes in a works phrase
# (each fix reads back: tests/oql/test_echo_gaps_nov4.py)
_KIND_FIXES = {"publishers": "a publisher reads `published by", "funders": "a funder reads `funded by",
               "authors": "an author reads `by", "topics": "a topic reads `in the topic"}
# every kind of link `from` / `in` reads or explains: today's grammar leaves `get works in
# (S137773608)` to the sentence for these, rather than read works listed by ID (oql_lang)
IN_LINK_KINDS = _FROM_OR_IN_KINDS + tuple(_KIND_FIXES)


def _from_or_in(t: "_Text", word: str, ids: List[str]):
    """`from` / `in` + links -> the filter, by the first link's kind (#1589's list, 4 Nov)."""
    kind = _kind_of(ids[0])
    if kind in _FROM_OR_IN_KINDS:
        return _any_of(_works_column(kind), ids)
    link = link_text(ids[0], kind or "", name=next((n for n, i in t.links if i == ids[0] and n), None))
    fix = (f"{_KIND_FIXES[kind]} {link}`" if kind in _KIND_FIXES else
           f"`{word}` takes a place, an institution or a journal by its OpenAlex ID: `from "
           "[Austria](AT)`, `from [Africa](Q15)`, `from [MIT](I63966007)`, `in [Nature](S137773608)`")
    raise NotCore(f"`{word} {link}`", fix)


_DATE = r"(\d{4}-\d{2}-\d{2})"


def _old_filters(entity: str, condition: str) -> List:
    """Today's parser on one key-value condition list: its filter_rows."""
    from query_translation.oql_lang import parse
    oqo = parse(f"get {entity} where {condition}")
    # steps only: a relation or nested condition (`co-author is not [X]`) is a filter (#1589's recheck)
    if oqo.group_by or oqo.calculate or oqo.sort_by or oqo.sample or oqo.walks or oqo.each:
        # `get works about kelp where ...; then group those works by year` ran as a plain
        # list, the step dropped (MCP pre-flip audit, 2026-10-22): refuse it, never drop it
        raise NotCore("a `; then` step after a sentence: write the table sentence "
                      "(`get the count of works ... by year`)")
    return list(oqo.filter_rows)


class _Words:
    """A cursor over the protected text's words."""

    def __init__(self, t: _Text, s: str):
        self.t = t
        # a list's comma is its own word (`[A], [B], and [C]`); `1,000` stays whole
        self.w = re.sub(r",(?!\d)", " , ", s).split()
        self.i = 0

    def peek(self, n=0) -> Optional[str]:
        j = self.i + n
        return self.w[j] if j < len(self.w) else None

    def at(self, *words) -> bool:
        return all(self.peek(k) is not None and self.peek(k).lower() == w.lower()
                   for k, w in enumerate(words))

    def take(self, n=1) -> List[str]:
        if self.i + n > len(self.w):
            raise NotCore("the sentence ends too soon")
        out = self.w[self.i:self.i + n]
        self.i += n
        return out

    def done(self) -> bool:
        return self.i >= len(self.w)

    def rest(self) -> str:
        return " ".join(self.w[self.i:])


def _years_from(ws: _Words, col: str = "publication_year") -> Optional[List[LeafFilter]]:
    """since 2020 | from 2022 | from 2018–2025 | before 2010 | through 2024 |
    published ... | dates: since 2021-06-01, from D through D."""
    if ws.at("published"):
        save = ws.i
        ws.take()
        got = _years_from(ws, col)
        if got is None:
            ws.i = save
        return got
    a, b = ws.peek(), ws.peek(1)
    if a is None or b is None:
        return None
    a = a.lower()
    if a == "from" and re.fullmatch(_DATE, b) and ws.at("from", b, "through") and ws.peek(3) \
            and re.fullmatch(_DATE, ws.peek(3)):
        d1, d2 = b, ws.peek(3)
        ws.take(4)
        return [LeafFilter("from_publication_date", d1), LeafFilter("to_publication_date", d2)]
    if a in ("since", "through") and re.fullmatch(_DATE, b):
        ws.take(2)
        return [LeafFilter("from_publication_date" if a == "since" else "to_publication_date", b)]
    if a == "from" and _RANGE.match(b):
        m = _RANGE.match(b)
        ws.take(2)
        return [LeafFilter(col, int(m.group(1)), ">="), LeafFilter(col, int(m.group(2)), "<=")]
    if a == "from" and re.fullmatch(_YEAR, b) and ws.at("from", b, "through") and ws.peek(3) \
            and re.fullmatch(_YEAR, ws.peek(3)):
        y1, y2 = int(b), int(ws.peek(3))
        ws.take(4)
        return [LeafFilter(col, y1, ">="), LeafFilter(col, y2, "<=")]
    if re.fullmatch(_YEAR, b) and a in YEAR_OPS:
        ws.take(2)
        return [LeafFilter(col, int(b), YEAR_OPS[a])]
    return None


def _links_list(ws: _Words, sep: str = "or") -> List[str]:
    """⟦L0⟧ [or ⟦L1⟧ ...] -> IDs."""
    ids = []
    while True:
        id_ = ws.t.link_id(ws.peek() or "")
        if id_ is None:
            break
        ws.take()
        ids.append(id_)
        if ws.at(sep) and ws.t.link_id(ws.peek(1) or ""):
            ws.take()
            continue
        break
    return ids


def _any_of(col: str, ids: List[str]):
    leaves = [LeafFilter(col, i) for i in ids]
    return leaves[0] if len(leaves) == 1 else BranchFilter(join="or", filters=leaves)


_ADJECTIVE_WORDS = ([(c, a.split(), False) for c, a in NEG_ADJECTIVES.items()]
                    + [(c, a.split(), True) for c, a in ADJECTIVES.items()])


def _link_series(ws: _Words, conj: str = "and") -> List[str]:
    """⟦L0⟧ | ⟦L0⟧ and ⟦L1⟧ | ⟦L0⟧, ⟦L1⟧, and ⟦L2⟧ (english_list's forms; `or` for
    _or_list's) -> IDs."""
    ids = []
    while ws.t.link_id(ws.peek() or ""):
        ids.append(ws.t.link_id(ws.take()[0]))
        if ws.at(",") and ws.at(",", conj) and ws.t.link_id(ws.peek(2) or ""):
            ws.take(2)
        elif ws.at(",") and ws.t.link_id(ws.peek(1) or ""):
            ws.take()
        elif ws.at(conj) and ws.t.link_id(ws.peek(1) or ""):
            ws.take()
        else:
            break
    return ids


def _seat_conditions(ws: _Words) -> List[LeafFilter]:
    """One authorship's conditions after its person (oxjob #2537): `listing ⟦I⟧ on the
    work`, then `in the role ⟦R⟧` / `in the roles ⟦R1⟧ and ⟦R2⟧` (every one) / `in the role
    ⟦R1⟧ or ⟦R2⟧` (at least one; `in any of the roles ...` reads the same) / `in any role`.
    [] (the cursor where it was) when the words aren't there."""
    save, out = ws.i, []
    if ws.at("listing") and ws.t.link_id(ws.peek(1) or ""):
        ws.take()
        ids = _link_series(ws)
        if not ws.at("on", "the", "work"):
            ws.i = save
            return []
        ws.take(3)
        out += [LeafFilter(PLACE_COLUMN, _authorship_id(PLACE_COLUMN, i)) for i in ids]
    n = 3 if (ws.at("in", "the", "role") or ws.at("in", "the", "roles")) else \
        5 if ws.at("in", "any", "of", "the", "roles") else 0
    if n and ws.t.link_id(ws.peek(n) or ""):
        ws.take(n)
        # the list's own conjunction says which: `[A], [B], and [C]` every one, `[A] or [B]` at least one
        start = ws.i
        ids_or = _link_series(ws, "or")
        after_or, ws.i = ws.i, start
        ids = _link_series(ws, "and")
        roles = [LeafFilter(ROLE_COLUMN, _authorship_id(ROLE_COLUMN, i)) for i in (ids_or if after_or > ws.i else ids)]
        if after_or > ws.i:
            ws.i = after_or
            out.append(BranchFilter(join="or", filters=roles))
        else:
            out += roles
    if ws.at("in", "any", "role"):
        ws.take(3)
        out.append(any_role())          # some recorded contributor role
    return out


def _authorship_id(col: str, id_: str) -> str:
    """A link's ID in a same_authorship leaf, short (the validator checks a role is one)."""
    if col == PLACE_COLUMN and _kind_of(id_) != "institutions":
        raise NotCore(f"listing {id_!r} on the work: name an institution")
    return authorship_value(col, id_)


def _parse_works(t: _Text, s: str, collection_type: Optional[Callable] = None,
                 thing: Optional[str] = None) -> List:
    """A works phrase -> its filters (an AND list)."""
    ws = _Words(t, s)
    rows: List = []
    # possessive star
    tok = ws.peek() or ""
    if tok.endswith("'s") and t.link_id(tok):
        id_ = t.link_id(tok)
        col = _works_column(_kind_of(id_))
        if col not in STAR_COLUMNS:
            raise NotCore(f"a possessive on {id_}")
        rows.append(LeafFilter(col, id_))
        ws.take()
    # adjectives
    while True:
        hit = next(((c, w, v) for c, w, v in _ADJECTIVE_WORDS if ws.at(*w)), None)
        if hit is None:
            break
        rows.append(LeafFilter(hit[0], hit[2]))
        ws.take(len(hit[1]))
    # the type noun
    if ws.at("all", "works"):
        ws.take(2)
    else:
        if ws.at("all"):
            ws.take()
        for noun in _TYPE_NOUNS_LONGEST:
            if ws.at(*noun.split()):
                rows.append(LeafFilter("type", NOUN_TYPES[noun]))
                ws.take(len(noun.split()))
                break
        else:
            if ws.at("works"):
                ws.take()
            else:
                raise NotCore(f"expected works or a type of work, got {ws.peek()!r}")
    # the slots, in any order
    while not ws.done():
        yrs = _years_from(ws)
        if yrs is not None:
            rows += yrs
            continue
        if ws.at("about"):
            ws.take()
            s_tok = ws.take()[0]
            rows += _old_filters("works", f"title-abstract-keywords has {t.restore(s_tok)}")
            continue
        if ws.at("with") and not ws.at("with", "an") and t.link_id(ws.peek(1) or "") is None:
            # with <search> in the title / abstract / full text / title or abstract
            save = ws.i
            ws.take()
            s_tok = ws.take()[0]
            place = None
            for words in _PLACES_LONGEST:
                if ws.at("in", *_place_words(words)):
                    place = words
                    ws.take(1 + len(_place_words(words)))
                    break
            if place is None:
                ws.i = save
                raise NotCore("`with` needs `in the title` (or abstract, full text)")
            field = SEARCH_FIELD_FOR.get(place) or _OLD_PLACES[place]
            rows += _old_filters("works", f"{field} has {t.restore(s_tok)}")
            continue
        if ws.at("with") and (t.link_id(ws.peek(1) or "") or ws.at("with", "an", "author")):
            # one authorship (oxjob #2537): `with [Jane Smith](A1) in the role [Software](software)`,
            # `with an author listing [UBC](I1) on the work in the role [Software](software)`
            save = ws.i
            person = None if ws.at("with", "an", "author") else t.link_id(ws.peek(1))
            ws.take(3 if person is None else 2)
            seat = _seat_conditions(ws)
            if seat:
                if person is not None:
                    if _kind_of(person) != "authors":
                        raise NotCore(f"with {person!r} in a role or listing a place: name an author")
                    seat = [LeafFilter(PERSON_COLUMN, person)] + seat
                rows.append(AuthorshipFilter(filters=seat))
                continue
            ws.i = save
        if ws.at("with") and t.link_id(ws.peek(1) or "") and ws.at("with", ws.peek(1), "as",
                                                                   "corresponding", "author"):
            rows.append(LeafFilter("corresponding_author_ids", t.link_id(ws.peek(1))))
            ws.take(5)
            continue
        if ws.at("citing", "works", "in", "the", "collection"):
            ws.take(5)
            rows.append(LeafFilter("referenced_works", t.link_id(ws.take()[0]), "in collection"))
            continue
        if ws.at("citing"):
            ws.take()
            rows.append(_any_of("referenced_works", _links_list(ws)))
            continue
        if ws.at("cited", "by") and t.link_id(ws.peek(2) or ""):
            # `cited by [W](W1)`: the works W cites (core spec § 2.6; #1589's recheck)
            ws.take(2)
            rows.append(_any_of("cited_by", _links_list(ws)))
            continue
        slot = next(((words, col) for words, col in _LINK_SLOT_WORDS if ws.at(*words)), None)
        if slot is not None:
            ws.take(len(slot[0]))
            rows.append(_any_of(slot[1], _links_list(ws)))
            continue
        if ws.at("co-authored", "by"):
            ws.take(2)
            ids = []
            while t.link_id(ws.peek() or ""):   # `A, B, and C` or `A, B and C`
                ids.append(t.link_id(ws.take()[0]))
                if ws.at(","):
                    ws.take()
                if ws.at("and"):
                    ws.take()
            rows += [LeafFilter("authorships.author.id", i) for i in ids]
            continue
        if ws.at("from", "the", "collection") or (ws.at("from") and (t.link_id(ws.peek(1) or "") or "")
                                                  .startswith("col_")):
            ws.take(3 if ws.at("from", "the") else 1)
            rows.append(LeafFilter("authorships.institutions.lineage", t.link_id(ws.take()[0]),
                                   "in collection"))
            continue
        if ws.at("from", "both") or ws.at("from", "all", "of"):
            ws.take(2 if ws.at("from", "both") else 3)
            ids = []
            while (id_ := t.link_id(ws.peek() or "")) is not None:      # `A and B`, `A, B, and C`
                ws.take()
                ids.append(id_)
                if ws.at(","):
                    ws.take()
                if ws.at("and") and t.link_id(ws.peek(1) or ""):
                    ws.take()
            if len(ids) < 2:
                raise NotCore("`from both A and B`")
            rows += [_from_or_in(t, "from", [id_]) for id_ in ids]
            continue
        if ws.at("from"):
            ws.take()
            ids = _links_list(ws)
            if not ids:
                raise NotCore("`from` needs a place")
            rows.append(_from_or_in(t, "from", ids))
            continue
        if ws.at("by") and t.link_id(ws.peek(1) or ""):
            ws.take()
            rows.append(_any_of("authorships.author.id", _links_list(ws)))
            continue
        if ws.at("in", "the", "collection"):
            ws.take(3)
            cid = t.link_id(ws.take()[0])
            ctype = collection_type(cid) if collection_type else None
            # a works collection is the same-type `collection` column, as `?filter=collection:`
            # reads it (`id` is no column: it ran alone only via today's grammar, #1589)
            col = _works_column(ctype) if ctype not in (None, "works") else "collection"
            rows.append(LeafFilter(col, cid, "in collection"))
            continue
        key_hit = None
        for col, key in IN_KEYS.items():
            if col.startswith("topics."):
                continue
            if ws.at("in", *key.split()) and t.link_id(ws.peek(1 + len(key.split())) or ""):
                key_hit = (col, len(key.split()))
                break
        if key_hit:
            ws.take(1 + key_hit[1])
            rows.append(_any_of(key_hit[0], _links_list(ws)))
            continue
        if ws.at("in") and t.link_id(ws.peek(1) or ""):
            ws.take()
            rows.append(_from_or_in(t, "in", _links_list(ws)))
            continue
        if ws.at("under", "the") and t.link_id(ws.peek(2) or "") and ws.at("under", "the", ws.peek(2), "license"):
            rows.append(LeafFilter("primary_location.license", t.link_id(ws.peek(2))))
            ws.take(4)
            continue
        if ws.at("where"):
            ws.take()
            rest = t.restore(ws.rest())
            ws.i = len(ws.w)
            rows += _old_filters("works", rest)
            continue
        word = ws.peek() or ""
        if word.startswith(","):
            raise NotCore(f"unknown order {t.restore(ws.rest())!r}", _orders_fix())
        if word.lstrip(";").lower() in ("then", "then,") or word.startswith(";"):
            raise NotCore("a `; then` step", "a sentence has no steps: a table is one sentence, "
                          "`get the count of works about kelp by year`")
        if word.lower() == "by":
            raise NotCore(f"unknown split `by {ws.peek(1) or ''}`", _splits_fix())
        raise NotCore(f"unexpected {word!r} in a works phrase", _WORKS_PHRASE_FIX)
    return rows


def _split_sentences(t: _Text) -> List[str]:
    parts = [p.strip() for p in re.split(r"\.\s+(?=(?:Show|Only)\b)", t.text.strip())]
    return [p[:-1] if p.endswith(".") else p for p in parts]


def _names(s: str) -> List[str]:
    """`a, b, and c` (the Oxford comma, canonical) or `a, b and c`."""
    return [n.strip() for n in re.split(r",\s*(?:and\s+)?|\s+and\s+", s) if n.strip()]


def _parse_measures(t: _Text, s: str) -> List[Measure]:
    return [_measure_named(n) for n in _names(s)]


def _measure_named(n: str) -> Measure:
    """A number's name (`the count`, `count`, `share`, `mean FWCI`) -> its Measure."""
    if n.startswith("the "):
        n = n[len("the "):]
    if n == "count":
        n = "count of works"
    if n not in NAME_MEASURES:
        raise NotCore(f"unknown number {n!r}", _numbers_fix())
    return Measure(*NAME_MEASURES[n])


def _order(t, s: str, entity: str = "works") -> Tuple[str, List[SortBy]]:
    """A list's order phrase at the end of `s` -> (the rest, sort_by); the words
    `_sort_words` writes, read back by column kind."""
    for phrase, (col, d) in ORDER_PHRASES.items():
        if s.endswith(", " + phrase):
            return s[: -len(phrase) - 2], [SortBy(col, d)]
    m = _AGE_ADJUSTED_RE.search(s)
    if m and (m.group(1) is None or t.restore(m.group(1)) == "(age-adjusted)"):
        return s[: m.start()], list(AGE_ADJUSTED)
    if entity != "works" and entity not in _THINGS_DEFAULT_SORT and s.endswith(", most works first"):
        return s[: -len(", most works first")], []      # the default order, written out

    def col_of(word: str, kinds) -> Optional[str]:
        if word in OWN_FIELD_BY_WORD and "num" in kinds:
            return OWN_FIELD_BY_WORD[word]
        fld = L._word_field(entity, word)
        return fld.column if fld is not None and fld.kind in kinds else None

    patterns = ((r", (highest|lowest) ([^,]+?) first$", ("num",), "highest"),
                (r", (latest|earliest) ([^,]+?) first$", ("date",), "latest"),
                (r", (reverse )?alphabetical by ([^,]+)$", ("string", "enum"), "reverse "),
                (r", in (reverse )?([^,]+?) ID order$", ("id",), "reverse "),
                (r", ([^,]+?) (first|last)$", ("bool",), "first"))
    for rx, kinds, desc_word in patterns:
        m = re.search(rx, s)
        if not m:
            continue
        a, b = m.group(1), m.group(2)
        word, flag = (a, b) if kinds == ("bool",) else (b, a)
        col = col_of(word, kinds)
        if col is not None:
            return s[: m.start()], [SortBy(col, "desc" if flag == desc_word else "asc")]
    return s, []


_CORE_FIRST = re.compile(r"\s*get\s+the\s", re.I)


def core_first(text: str) -> bool:
    """Sentences only core v3 has: try its parser before today's."""
    return _CORE_FIRST.match(text) is not None


def parse_core(text: str, collection_type: Optional[Callable] = None) -> OQO:
    """A core v3 statement -> OQO. Raises NotCore when the text isn't a core sentence."""
    text, corpus = _lift_corpus(text)
    oqo = _parse_core(text, collection_type)
    if corpus is not None:
        if oqo.get_rows != "works":
            raise NotCore("a corpus belongs to works")
        oqo.corpus = corpus
    return oqo


# `works (all corpora)`: the corpus right after the works noun, as today's grammar reads it
_CORPUS_AFTER_NOUN = re.compile(
    r"\b(works|%s)\s+\(\s*(%s)\s*\)" % (
        "|".join(re.escape(n) for n in sorted(NOUN_TYPES, key=len, reverse=True)),
        "|".join(re.escape(a).replace(r"\ ", r"\s+") for a in sorted(CORPUS_ALIASES, key=len, reverse=True))),
    re.I)


def _lift_corpus(text: str) -> Tuple[str, Optional[str]]:
    """The text without its corpus parentheticals, and the corpus (None when it has none).
    A table's `Only` sentence repeats the works phrase, so the same corpus may come twice."""
    corpora = {normalize_corpus(m.group(2)) for m in _CORPUS_AFTER_NOUN.finditer(text)}
    if not corpora:
        return text, None
    if len(corpora) > 1:
        raise NotCore("one corpus, after the works noun: `get works (all corpora) about kelp`")
    return _CORPUS_AFTER_NOUN.sub(r"\1", text), corpora.pop()


def _parse_core(text: str, collection_type: Optional[Callable] = None) -> OQO:
    t = _Text(text)
    sentences = _split_sentences(t)
    main, extras = sentences[0], sentences[1:]
    show = [e[len("Show "):] for e in extras if e.startswith("Show ")]
    only = [e[len("Only "):] for e in extras if e.startswith("Only ")]
    low = main.lower()
    table = low.startswith("get the ") and _BY_SPLIT.search(main) is not None
    if only and not table:
        raise NotCore("an `Only` sentence follows a table")     # loud, never dropped
    if table:
        oqo = _parse_table(t, main[len("get the "):], collection_type, only)
        thing = _thing_split(oqo.group_by)
        for e in show:
            oqo.calculate = list(oqo.calculate) + [
                x for x in (_show_field(n, thing) for n in _names(e))
                if all(x.key != y.key for y in oqo.calculate)]
        return oqo
    if low.startswith("get the "):
        oqo = _parse_number(t, main[len("get the "):], collection_type)
    elif low.startswith("get "):
        oqo = _parse_get(t, main[len("get "):], collection_type)
    else:
        raise NotCore("not a core sentence")
    if show:
        oqo.calculate = list(oqo.calculate) + _parse_measures(t, show[0])
    return oqo


def _list_noun(noun: str) -> bool:
    """A noun `get <noun>` lists: a thing, or any other entity the API lists (awards, keywords, clinical trials
    for a caller who may see them), so `get awards, highest amount first`, the words the renderer writes, reads
    back (oxjob #3262)."""
    return noun in NOUN_THING_TYPES or noun != "works" and L.entity_named(noun)


def _parse_get(t, s, collection_type):
    two = re.match(r"(\S+)\s+([^\s,]+)", s)
    if two and "-" not in two.group(1) and L.entity_named(f"{two.group(1)} {two.group(2)}".lower()):
        s = f"{two.group(1)}-{two.group(2)}".lower() + s[two.end():]     # `clinical trials`: the noun's one-word form
    noun = (re.findall(r"[^\s,]+", s) or [""])[0].lower()
    entity = NOUN_THING_TYPES[noun][0] if noun in NOUN_THING_TYPES else noun if _list_noun(noun) else "works"
    body, sort = _order(t, s, entity)
    first = body.split()[0].lower() if body.split() else ""
    if _list_noun(first):
        oqo = _parse_things_list(t, body)
    else:
        oqo = OQO(get_rows="works", filter_rows=_parse_works(t, body, collection_type))
    oqo.sort_by = sort
    return oqo


def _parse_number(t, s, collection_type):
    # the measures end where a works phrase begins
    rest = None
    for mm in re.finditer(r" (of|for|to) ", s):
        cand = s[: mm.start()]
        try:
            measures = _parse_measures(t, cand)
        except NotCore:
            continue
        rest = s[mm.end():]
        break
    if rest is None:
        raise NotCore("unknown numbers", _numbers_fix())
    return OQO(get_rows="works", filter_rows=_parse_works(t, rest, collection_type),
               calculate=measures)


def _parse_things(t, s) -> Tuple[str, Optional[str], List]:
    """noun [type] and the things' own conditions -> (group column, type, where items)."""
    ws = _Words(t, s)
    noun = ws.take()[0].lower()
    typ = None
    if noun in NOUN_THING_TYPES:
        base, typ = NOUN_THING_TYPES[noun]
        noun = base
    if noun not in NOUN_THINGS:
        raise NotCore(f"unknown things {noun!r}")
    items: List = []
    while not ws.done():
        if noun == "authors" and (ws.at("ever", "at") or ws.at("at") or ws.at("ever", "in") or (
                ws.at("in") and _kind_of(t.link_id(ws.peek(1) or "") or "") == "countries")):
            # an author's record: today's parser reads the place and its years, so `at [UBC]`
            # means what it means there (any year)
            start = ws.i
            ws.take(2 if ws.at("ever") else 1)
            ws.take()
            while True:                     # years and `in 2+ years`, in either order
                if ws.at("in") and re.fullmatch(r"\d\+", ws.peek(1) or "") and ws.at("in", ws.peek(1), "years"):
                    ws.take(3)
                elif _years_from(ws, "years") is None:
                    break
            items += list(L.parse("get authors " + t.restore(" ".join(ws.w[start:ws.i]))).filter_rows)
            continue
        if ws.at("in") and _kind_of(t.link_id(ws.peek(1) or "") or "") == "countries":
            ws.take()
            items.append(LeafFilter("country_code", t.link_id(ws.take()[0])))
            continue
        if ws.at("except") or ws.at("other", "than"):        # `other than`: what writers reach for
            ws.take(2 if ws.at("other") else 1)
            tok = ws.take()[0]
            ids = [t.link_id(tok)] if t.link_id(tok) else \
                _inner_links(_paren_inner(t, tok, "`except [X]` or `except ([A], [B])`"))
            if not ids:
                raise NotCore("`except` needs the things it leaves out")
            items += [LeafFilter("ids.openalex", i, is_negated=True) for i in ids]
            continue
        if noun != "authors" and ws.at("in") and _kind_of(t.link_id(ws.peek(1) or "") or "") == "continents":
            ws.take()
            items.append(LeafFilter("continent", t.link_id(ws.take()[0])))
            continue
        if ws.at("with", "works") or ws.at("with", "articles") or (ws.at("with") and (ws.peek(1) or "").lower()
                                                                in NOUN_TYPES):
            ws.take()
            items.append(("count", ">=", 1, ws.rest()))
            ws.i = len(ws.w)
            continue
        if ws.at("with") and " ".join(w for w in (ws.peek(1), ws.peek(2)) if w).lower() in WORD_COMPARATORS:
            ws.take()
            word = " ".join(ws.take(2)).lower()
            n = int(ws.take()[0].replace(",", ""))
            items.append(("count", WORD_COMPARATORS[word], n, ws.rest()))
            ws.i = len(ws.w)
            continue
        if ws.at("with"):
            got = _parse_own_threshold(ws.rest())
            if got is not None:
                items.append(got[0])
                ws.take(len(got[1].split()))
                continue
        if ws.at("where"):
            # the things' own fields the phrase can't say, key-value, as the echo writes them
            # (`get authors with an h-index above 50 where last known institution is [X]`)
            ws.take()
            items += _old_filters(noun, t.restore(ws.rest()))
            ws.i = len(ws.w)
            continue
        raise NotCore(f"unexpected {ws.peek()!r} in a things phrase")
    return noun, typ, items


def _parse_own_threshold(s: str) -> Optional[Tuple[LeafFilter, str]]:
    """`with an h-index above 50 ...` -> (the filter, the words it took), or None."""
    m = _OWN_THRESHOLD.match(s)
    if not m or m.group(2) not in OWN_FIELD_BY_WORD:
        return None
    return LeafFilter(OWN_FIELD_BY_WORD[m.group(2)], _num(m.group(4)), WORD_ABOVE[m.group(3)]), m.group(0)


def _num(s: str):
    s = s.replace(",", "")
    return float(s) if "." in s else int(s)


def _parse_things_list(t, s) -> OQO:
    ws = _Words(t, s)
    noun = ws.peek().lower()
    if noun in NOUN_THING_TYPES:
        base, typ = NOUN_THING_TYPES[noun]
        inner = _parse_things_list(t, base + s[len(noun):])
        inner.filter_rows.insert(0, LeafFilter("type", typ))
        return inner
    entity = noun if _list_noun(noun) else None
    if entity is None:
        raise NotCore(f"a list of {noun}")
    rows: List = []
    rest = " ".join(s.split()[1:])
    if rest.startswith("where "):
        return OQO(get_rows=entity, filter_rows=_old_filters(entity, t.restore(rest[len("where "):])))
    if rest == "":
        return OQO(get_rows=entity)
    m = re.match(r"in (the subfield|the field|the domain) (⟦L\d+⟧)$", rest)
    if m:
        col = KEY_THING_IN[m.group(1)]
        return OQO(get_rows=entity, filter_rows=[LeafFilter(col, t.link_id(m.group(2)))])
    _, _, items = _parse_things(t, s)
    for it in items:
        if isinstance(it, tuple):
            _, op, n, ph = it
            ph = ph.strip()
            if ph.startswith("works where "):
                # `authors with more than 1,000 works where last known institution is [KU]`: the
                # `where` is the people's own fields (guide v8: conditions about people go on them)
                rows += _old_filters(entity, t.restore(ph[len("works where "):]))
                ph = "works"
            if ph != "works":
                # the fix in the query's own words (#1589's list: `get institutions with at
                # least 500 works in [Austria](AT)` read Austria as a works ID)
                count = f"with {COMPARATOR_WORDS[op]} {_number(n)}"
                works = t.restore(ph)
                fixes = [f"to count matching works, a table: `get the count of {works} by "
                         f"{THING_SINGULAR[entity]}. Only {entity} {count} {works}.`"]
                place = re.fullmatch(r"works (?:in|from) (⟦L\d+⟧)", ph)
                if place and entity in ("authors", "institutions") \
                        and _kind_of(t.link_id(place.group(1))) in ("countries", "continents"):
                    fixes.insert(0, f"a place goes on the {entity}: `get {entity} in "
                                    f"{t.restore(place.group(1))} {count} works`")
                raise NotCore("a count of matching works on a plain list", "; ".join(fixes))
            # `authors with more than 1,000 works`: their own works count (#1589's recheck)
            it = LeafFilter("works_count", n, op)
        rows.append(it)
    return OQO(get_rows=entity, filter_rows=rows)




def _parse_dim(t, word: str, rest: str, rows: List) -> GroupBy:
    """A dimension and what follows it: `year since 2004` (the years join `rows`),
    `country in ([Canada](CA), [China](CN))`, `institution in the collection [X](col_x)`."""
    g = GroupBy(column_id=DIM_COLUMNS[word])
    if not rest:
        return g
    ws = _Words(t, rest)
    if word == "year":
        yrs = _years_from(ws)
        if yrs is None:
            raise NotCore(f"after `by year`: {rest!r}")
        rows += yrs
    if ws.at("in", "the", "collection"):
        ws.take(3)
        g.values = [t.link_id(ws.take()[0])]
    elif ws.at("in"):
        ws.take()
        inner = _paren_inner(t, ws.take()[0], "a list of values in parentheses")
        # links named or bare (`[Canada](CA)`, `(I141945490)`), in order; else plain values
        g.values = _inner_links(inner) or [v.strip() for v in inner.split(",")]
    if not ws.done():
        raise NotCore(f"unexpected {ws.peek()!r} after `by {word}`")
    return g


def _paren_inner(t, tok: str, what: str) -> str:
    """The text inside a held-aside `( ... )` token, or NotCore(what)."""
    inner = t.restore(tok)
    if not (inner.startswith("(") and inner.endswith(")")):
        raise NotCore(what)
    return inner[1:-1]


def _inner_links(inner: str) -> List[str]:
    """The IDs of a list of links, in order. Anything else in a list that has links is
    refused, never dropped (`([IIT Bombay](I162827531), iit madras)` used to lose `iit
    madras` silently; oxjob #1597)."""
    ids = [m.group(2) or m.group(3) for m in _ANY_LINK.finditer(inner)]
    if ids:
        left = re.sub(r"[,\s]+|\b(?:and|or)\b", " ", _ANY_LINK.sub(" ", inner)).strip()
        if left:
            raise NotCore(f"unexpected {left!r} in a list of links",
                          "every item in the list is a link, `[name](ID)`")
    return ids


_TABLE_ORDER_RE = re.compile(r", (?:(most|fewest) works first|(oldest|newest) first|"
                             r"(reverse )?alphabetical by ([^,]+)|in (reverse )?([^,]+?) ID order|"
                             r"(highest|lowest)(?: ([^,]+?))? first)$")


def _parse_table(t, s, collection_type, only):
    """`get the <numbers> of <works> by <splits>[, <order>]` (oxjob #1555, D2)."""
    order = _TABLE_ORDER_RE.search(s)
    body = s[: order.start()] if order else s
    measures, rest = None, None
    for mm in re.finditer(r" (of|for|to) ", body):     # the longest list of numbers that reads
        try:
            got = _parse_measures(t, body[: mm.start()])
        except NotCore:
            continue
        measures, rest = got, body[mm.end():]
    if rest is None:
        raise NotCore("unknown numbers, or no `of <works>`",
                      "`get the <numbers> of <works> by <splits>`; " + _numbers_fix())
    cut = None
    for mm in re.finditer(r" by ", rest):
        nxt = rest[mm.end():]
        if any(nxt == w or nxt.startswith(w + " ") for w in _SPLIT_WORDS):
            cut = mm
            break
    if cut is None:
        raise NotCore("`get the <numbers> of <works> by <split>`")
    phrase, splits_text = rest[: cut.start()], rest[cut.end():]
    rows_extra: List = []
    groups = [_parse_split(t, part, rows_extra) for part in _SPLIT_AND.split(splits_text)]
    if len(groups) == 2 and groups[0].column_id == groups[1].column_id:
        raise NotCore("the same split twice", "split two different ways: `by year and country`")
    if len(groups) > 2:
        raise NotCore("three splits", "a table splits two ways at most: `by year and country`")
    thing = _thing_split(groups)
    rows = _parse_works(t, phrase, collection_type, thing=thing) + rows_extra
    for o in only:
        # `Only institutions with at least 10 works about kelp.`: a count floor on the split of
        # those things, over the same works; anything else is refused, never dropped
        role = next((c for c, plural in ONLY_PLURALS.items() if o.startswith(plural + " ")), None)
        if role:
            # `Only corresponding authors with at least 10 works about kelp.`: a count floor only
            o_noun, o_typ, o_items = _parse_things(t, "authors" + o[len(ONLY_PLURALS[role]):])
            if not all(isinstance(it, tuple) for it in o_items):
                raise NotCore("an `Only` sentence on a role split takes a count floor only")
        else:
            o_noun, o_typ, o_items = _parse_things(t, o)
        g = next((g for g in groups if g.values is None and g.column_id == (
            role or (THING_NOUNS.get(g.column_id) and NOUN_THINGS.get(o_noun)))), None)
        if g is None:
            raise NotCore("an `Only` sentence names things the table doesn't split by")
        extra = []
        for it in o_items:
            if not isinstance(it, tuple):
                extra.append(it)
                continue
            _, op, n, ph = it
            got = rows if ph.strip() == "works" else _parse_works(t, ph, collection_type, thing=thing)
            # the same conditions in any order: `by year since 2015 ... works since 2015 about
            # kelp` puts the year first, the table's own phrase after the search
            if sorted(map(_sort_key, got)) != sorted(map(_sort_key, rows)):
                raise NotCore("an `Only` count over other works than the table counts")
            extra.append(MeasureFilter("count", op, n))
        if o_typ:
            extra.append(LeafFilter("type", o_typ))
        have = _and_items(g.where) if g.where is not None else []
        # `by journal. Only journals with ...`: the split already says journal; don't say it twice
        extra = [x for x in extra if x.to_dict() not in [h.to_dict() for h in have]]
        items = ([g.where] if g.where is not None else []) + extra
        g.where = items[0] if len(items) == 1 else BranchFilter(join="and", filters=items)
    oqo = OQO(get_rows="works", filter_rows=rows, group_by=groups, calculate=measures)
    if order:
        oqo.sort_by = _table_sort(order, oqo)
    return oqo


def _parse_split(t, part, rows) -> GroupBy:
    word = next((w for w in _SPLIT_WORDS if part == w or part.startswith(w + " ")), None)
    if word is None:
        raise NotCore(f"unknown split {part!r}", _splits_fix())
    rest = part[len(word):].strip()
    if word == "journal" and rest.startswith("in ") and not rest.startswith("in the collection"):
        word = "source"     # named journals are sources by ID (`by journal in ([A](S1), ...)`, #1494)
    values_or_time = word == "year" or re.match(r"in (the collection |⟦Q)", rest)
    if word in DIM_COLUMNS and (not rest or values_or_time):
        return _parse_dim(t, word, rest, rows)
    if word not in SINGULAR_THING:
        raise NotCore(f"unexpected {rest!r} after `by {word}`")
    if word == "author" and rest.startswith(("listing ", "in the role", "in any role", "in any of the roles")):
        # `by author listing [UBC](I1) on the work`, `by author in the role [Data curation]`:
        # the person's own place on each work (oxjob #2537), never the profile (`at [UBC]`)
        ws = _Words(t, rest)
        seat = _seat_conditions(ws)
        if not seat or not ws.done():
            raise NotCore(f"unexpected {ws.rest()!r} after `by author`",
                          "`by author listing [UBC](I141945490) on the work in the role "
                          "[Software](software)`")
        return GroupBy(column_id=NOUN_THINGS["authors"], same_authorship=seat)
    noun, typ, items = _parse_things(t, SINGULAR_THING[word] + (" " + rest if rest else ""))
    if any(isinstance(it, tuple) for it in items):
        raise NotCore("a count floor on a split goes in an `Only` sentence")
    where = list(items) + ([LeafFilter("type", typ)] if typ else [])
    return GroupBy(column_id=NOUN_THINGS[noun],
                   where=(where[0] if len(where) == 1 else BranchFilter(join="and", filters=where))
                   if where else None)


def _table_sort(m, oqo) -> List[SortBy]:
    most, old_new, rev_a, a_word, rev_id, id_word, hi_lo, name = m.groups()
    if most:
        return [SortBy("count", "desc" if most == "most" else "asc")]
    if old_new or a_word or id_word:
        return [SortBy("key", "desc" if (old_new == "newest" or rev_a or rev_id) else "asc")]
    desc = hi_lo == "highest"
    nums = [x for x in oqo.calculate if x.measure != "value"]
    if name is None:
        if len(nums) != 1:
            raise NotCore("`highest first` with more than one number: name it")
        return [SortBy(nums[0].key, "desc" if desc else "asc")]
    meas = Measure("value", OWN_FIELD_BY_WORD[name]) if name in OWN_FIELD_BY_WORD else _measure_named(name)
    if all(x.key != meas.key for x in oqo.calculate):
        oqo.calculate = list(oqo.calculate) + [meas]       # ordering by a column shows it
    return [SortBy(meas.key, "desc" if desc else "asc")]


# ===========================================================================
# The automatic baseline (Jason, 2026-10-11 17:45 CT)
# ===========================================================================
BASELINE_COLUMNS = STAR_COLUMNS + ("primary_location.source.id", "funders.id")


def baseline_oqo(oqo: OQO) -> Optional[Tuple[OQO, LeafFilter]]:
    """For a breakdown narrowed by one named thing (an institution, country, person,
    journal or funder): the same breakdown with that thing removed and every other
    condition kept, measured as shares, and the filter it dropped. None otherwise
    (a rank, a plain list, two named things, or a split by that same thing)."""
    from dataclasses import replace
    if oqo.get_rows != "works" or not oqo.group_by or oqo.sort_by or oqo.walks or oqo.each:
        return None
    if any(g.where is not None or g.conditions is not None for g in oqo.group_by):
        return None
    named = [f for f in oqo.filter_rows
             if isinstance(f, LeafFilter) and f.column_id in BASELINE_COLUMNS]
    if len(named) != 1:
        return None
    star = named[0]
    if star.is_negated or star.operator != "is" or not isinstance(star.value, str) \
            or any(g.column_id == star.column_id for g in oqo.group_by):
        return None
    rest = [f for f in oqo.filter_rows if f is not star]
    return replace(oqo, filter_rows=rest, cursor=None, calculate=_default_breakdown()), star
