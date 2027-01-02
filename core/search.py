import re

from elasticsearch_dsl import Q

from core import elided_articles
from core.affiliation_spellings import affiliation_spellings
from core.author_names import author_name_spellings
from core.exceptions import APIQueryParamsError
from core.keyword_search import STOP_EN
from core.name_search import (
    ALTERNATE_NAME_SCORE, FULL_NAME_WEIGHT, alternate_name_fields, full_name_query, looser_names, other_name_query,
)
from core.knn import KNNQuery
from core.search_negation import has_leading_not, whole_query_negation_operand
from core.search_precedence import explicit_boolean_precedence
from core.search_punctuation import pasted_door, wildcard_chars_as_punctuation
from core.search_variants import works_elided_articles, works_search_shape, works_search_spellings
import requests

import settings
from settings import ES_URL_WALDEN


MAX_LONG_PHRASES_IN_OR = 3
LONG_PHRASE_CHAR_THRESHOLD = 80
QUOTED_PHRASE_RE = re.compile(r'"([^"]*)"')
# A single quoted phrase carrying a proximity slop, e.g. `"smart phone"~3`. When the
# phrase ALSO contains a wildcard (`"smart phone*"~3`), the engine builds an ES
# `intervals` query instead of query_string (which silently drops the wildcard) — see
# proximity_wildcard_query() / oxjob #355.
PROXIMITY_PHRASE_RE = re.compile(r'^"([^"]*)"~(\d+)$')
# A single quoted phrase with NO proximity slop, e.g. `"smart* phone"`. When it is
# multi-token AND contains a wildcard, the engine builds an ES `intervals` ADJACENCY
# query (ordered=true, max_gaps=0) — query_string would silently drop the wildcard, so
# this is the no-`~N` sibling of the proximity case — see adjacent_wildcard_query() /
# oxjob #355 (Goal A).
ADJACENT_PHRASE_RE = re.compile(r'^"([^"]*)"$')
# Binary proximity: two SEPARATE quoted operands joined by a slop, e.g.
# `"smart"~3~"phone"` (OQL `"smart" within 3 words of "phone"`). Either operand may
# itself be a multi-word phrase (`"machine learning"~5~"neural network"`). This is the
# WoS `NEAR/N` shape that `match_phrase`+slop genuinely cannot express (slop is
# whole-phrase): each operand is its own ordered sub-interval and the two are combined
# unordered with max_gaps=N. Built as an ES `intervals` query — see
# binary_proximity_query() / oxjob #355 (Goal B).
BINARY_PROXIMITY_RE = re.compile(r'^"([^"]*)"~(\d+)~"([^"]*)"$')
# K-ary list proximity `"A"~N~"B"~"C"[~...]` (3+ operands) — the generalization of the
# binary form above to K operands, NEAR each other within one window. Produced ONLY by
# the OQL `within N (a, b, c)` list surface (oxjob #514); the OXURL `~` surface still
# parses only the single (`"P"~N`) and binary (`"A"~N~"B"`) shapes, so it never reaches
# this path and its execution is byte-identical to before. The slop `N` appears once
# (between the first two operands); each operand may itself be a multi-word phrase.
# Requires {2,} trailing operands so binary (1 trailing) stays on its own frozen path.
LIST_PROXIMITY_RE = re.compile(r'^"[^"]*"~\d+(?:~"[^"]*"){2,}$')
# A quoted SINGLE word (no internal whitespace), not adjacent to a `~` proximity
# slop on either side. Quotes around one token are a no-op in the OCS search
# contract -- they only constrain how MULTIPLE words sit relative to each other
# (adjacency/order); a one-word "phrase" is just the word (guides/searching.mdx).
# strip_singleton_wildcard_quotes() unwraps these when they carry a wildcard. The
# `~` lookarounds exclude the proximity (`"x"~3`) and binary-proximity
# (`"a"~3~"b*"`) operands, whose quotes ARE meaningful (intervals queries). zd#9063
SINGLETON_QUOTE_RE = re.compile(r'(?<!~)"([^"\s]+)"(?!~)')

# oxjob #355 perf guard: two short prefix-wildcards in one `intervals` query multiply
# postings expansion (live on works-v33: `"pro* pro*"` ~265ms vs ~45ms once each prefix
# is >=4 chars). Cap wildcard tokens per intervals query and require longer prefixes
# when there are two. A lone wildcard keeps #337's >=3-char floor.
MAX_WILDCARDS_PER_INTERVALS = 2
MULTI_WILDCARD_MIN_PREFIX = 4

# oxjob #1260: analyzer-boundary split for wildcard tokens. Every text field here
# (the works `.no_stem` subfields included) runs the standard tokenizer, which breaks
# a hyphen/slash token into separate terms: `e-cigarette` -> `e`, `cigarette`;
# `APP/PS1` -> `app`, `ps1` (verified with `_analyze` on works-v34). Neither
# `query_string` (analyze_wildcard is off) nor the intervals `prefix`/`wildcard` rules
# analyze a wildcard term, so `e-cigarette*` compiled literally is a prefix on a term
# the index never contains -> 0 hits, silently (live: `e-cigarette*` = 0 vs
# `"e cigarette*"` = 10,850; `x-ray*` = 0 vs `"x ray*"` = 493,977). So a wildcard token
# is split at the same boundaries the tokenizer uses and compiled as adjacent, ordered
# sub-rules (match `e` + prefix `cigarette`). Kept whole, matching UAX#29: `'` and `.`
# mid-token (MidNumLet: `don't`, `1.5`, `o'brien`), `_` (ExtendNumLet: `pre_print`),
# and the `*`/`?` metachars themselves.
ANALYZER_SPLIT_RE = re.compile(r"[^\w*?'.\u2019]+")
# A `*` between two word characters (`Oncology*Biology*Physics`, `chem*stry`): see
# SearchOpenAlex.words_joined_by_star (oxjob #1327).
STAR_BETWEEN_WORDS_RE = re.compile(r"(?<=\w)\*(?=\w)")
# A straight apostrophe inside a word (`hartmann's`): see
# SearchOpenAlex.curly_apostrophe_spelling (oxjob #1882).
IN_WORD_APOSTROPHE_RE = re.compile(r"(?<=\w)'(?=\w)")
# A typed word that mixes letters and digits (`b12`, `co2`, `BaFe2S3`, `pm2.5`): see
# SearchOpenAlex.formula_split_spelling (oxjob #365). Only a word standing alone: after a
# space, `(` or the start, and before a space, `)`, `,;:!`, a sentence-final `.` or the end.
# A word glued to other punctuation (`10.1038/nature12373`, `co2-capturing`, `b12*`) keeps
# its form: a quoted phrase there could change how query_string reads the rest.
MIXED_WORD_RE = re.compile(r"(?<![^\s(])[^\W_]+(?:\.[^\W_]+)*(?![^\s),;:!.])(?!\.[^\s])")
# An abbreviation typed in capitals without periods (`US`, `JA`, `USA`): see
# SearchOpenAlex.acronym_spelling (oxjob #3640). Only one standing alone: not glued to a word,
# a period, a hyphen, an apostrophe or a wildcard (`US-led`, `US's`, `UK*` keep their form).
PLAIN_ACRONYM_RE = re.compile(r"(?<![\w.'’\-])[A-Z]{2,5}(?![\w.'’*?\-])")
# The dotted spelling's weight beside the typed one: about the ratio of their IDFs for a common
# abbreviation (`ai` 625K titles, IDF 6.6; `a.i` 2.5K, 12.1), so a work found only by the dotted
# spelling ranks among, not above, the works found as typed.
ACRONYM_SPELLING_WEIGHT = 0.5
# Its letter runs and digit runs (a decimal point stays inside its number: `pm2.5` -> pm, 2.5).
FORMULA_PART_RE = re.compile(r"[^\W\d_]+|\d+(?:\.\d+)*")
# shortcut: an id or hash pasted into a search (`a3f9c2e81b`) would become a long phrase of
# one-letter parts; a formula or a product name has a few parts.
MAX_FORMULA_PARTS = 8
# Text fields the variant never reads: a phrase of two very common tokens ("co 2") over every
# full text costs far more than over titles and abstracts, where the split spellings live.
FULLTEXT_FIELDS = ("fulltext", "fulltext.no_stem")
# Leading letters that read as prose before a number, not as a formula: stop words ("Vol. 18,
# No. 2" made `no2` match ~200K citations; a stemmed field reads "no 2" as "2") and the
# abbreviations "p. 53", "n = 2", "v. 1", "Fig. 3". shortcut: a fixed list from a 16 Nov 2026
# sample of the split matches (oxjob #365); measuring each term's split matches is the upgrade.
PROSE_BEFORE_NUMBER = STOP_EN | {"p", "pp", "n", "nr", "v", "vol", "fig", "eq", "ref"}

# oxjob #1883: the stemmed works fields drop stop words (STOP_EN), so inside quotes a stop
# word matched any word ("vitamin A deficiency" found "vitamin D deficiency") and a phrase
# of only stop words matched nothing. Short phrases with one run on the `.no_stem`
# subfields instead (no stemming, no stop words); the search's other terms stay stemmed
# (oxjob #2302, stop_word_phrases_on_exact_fields).
# shortcut: title and abstract only; fulltext `.no_stem` phrases cost 5x the ES time.
# Adding "fulltext" here is all it takes once a cheap stop-word phrase field exists.
NO_STEM_TEXT_FIELDS = ("display_name", "abstract", "alternate_titles")
# Where a word's other spelling may be written beside it (oxjob #4131; SearchOpenAlex.fold_spellings).
FOLD_FIELDS = NO_STEM_TEXT_FIELDS + ("fulltext",)
# Where a word's elided forms (`l'éducation`) are not looked up: over full texts they cost the most, to find works that only
# mention the word there; other titles hold 2% of the works they find in titles (oxjob #3960).
NOT_ELIDED_FIELDS = FULLTEXT_FIELDS + ("alternate_titles",)
# A field-qualified phrase (group 1), a quoted phrase or a bare word of cleaned query_string text.
FOLD_UNIT_RE = re.compile(r'([\w.]+:"[^"]*")|"[^"]*"|[^\s()"]+')
# oxjob #1610: a work's other titles (mostly the same title in a second language, from its
# Crossref record) are searched wherever its title is. Each title field and its own no-stem
# sibling; the index maps `alternate_titles` like `display_name`.
ALTERNATE_TITLE_FIELDS = {
    "display_name": "alternate_titles",
    "display_name.no_stem": "alternate_titles.no_stem",
    "display_name.thai": "alternate_titles.thai",
    "display_name.thai_exact": "alternate_titles.thai_exact",
}
# oxjob #2645: Thai writes no spaces between words, and the standard tokenizer keeps each
# space-delimited run as one token, so a word inside a Thai title found nothing. The works
# index (works-v42 on) gives display_name, alternate_titles, abstract and fulltext `.thai`
# (stemmed, like the field) and `.thai_exact` (like `.no_stem`) sub-fields cut by
# Elasticsearch's dictionary `thai` tokenizer; they hold only texts with a Thai letter, whole
# (Latin words too). A search holding Thai script also runs on those
# (SearchOpenAlex.thai_words_search). Before the index has them, the variant matches nothing
# (an unmapped field is no match, not an error), so this code runs on either index.
THAI_SCRIPT_RE = re.compile(r"[\u0E00-\u0E7F]")
THAI_WORD_FIELDS = {
    f"{field}{suffix}": f"{field}.thai{'_exact' if suffix else ''}"
    for field in ("display_name", "alternate_titles", "abstract", "fulltext")
    for suffix in ("", ".no_stem")
}
THAI_STEMMED_FIELDS = {v for v in THAI_WORD_FIELDS.values() if v.endswith(".thai")}
# A bare word holding Thai script, outside quotes: no wildcard, proximity or quote in it.
THAI_BARE_WORD_RE = re.compile(r"(?<![^\s(])(?=[^\s()\"]*[\u0E00-\u0E7F])[^\s()\"*?~]+(?![^\s)])")


def quote_thai_runs(text):
    """`text` with each bare word that holds Thai script quoted, so the Thai words the
    thai tokenizer cuts it into are matched as a phrase (oxjob #2645). Quoted phrases,
    words with a wildcard or `~`, and Boolean operators keep their form."""
    parts = text.split('"')
    for i in range(0, len(parts), 2):  # even parts are outside quotes
        parts[i] = THAI_BARE_WORD_RE.sub(lambda m: f'"{m.group(0)}"', parts[i])
    return '"'.join(parts)
# oxjob #2645: sub- and superscript digits (CO₂, Fe₃O₄, Ca²⁺) as digits, for the formula
# variant only, so a typed `CO₂` also finds the split "CO 2" spellings. The works analyzers
# read the glyphs as digits themselves (works-v42 on), so the typed search needs nothing.
SUBSUP_DIGITS = str.maketrans("₀₁₂₃₄₅₆₇₈₉⁰¹²³⁴⁵⁶⁷⁸⁹", "01234567890123456789")
# shortcut: longer phrases (pasted titles) are pinned down by their other words: 51 of 52
# real ones found the same works either way, at 5x the ES time.
MAX_CONTENT_WORDS_FOR_EXACT = 4
# Words as the standard tokenizer cuts them, for counting stop words: `it's` stays one
# word and `a.` is `a` (ANALYZER_SPLIT_RE keeps the `.`, which suits wildcards, not this).
WORD_RE = re.compile(r"[\w'’]+")


def phrase_needs_stop_words(phrase):
    """True when this quoted phrase's text holds an English stop word and at most
    MAX_CONTENT_WORDS_FOR_EXACT other words: the stemmed field would read its stop words
    as "any word" (or drop the whole phrase)."""
    words = WORD_RE.findall(phrase.lower())
    stops = sum(w in STOP_EN for w in words)
    return bool(stops) and len(words) - stops <= MAX_CONTENT_WORDS_FOR_EXACT


# A quoted phrase in cleaned query_string text, with its proximity slop if it has one, and
# the field it is already on (`keywords.id:"..."`, written by the API: cleaning turns a typed
# `:` into a space). An escaped quote (`\"`) is text, as query_string reads it.
QUOTED_PHRASE_WITH_SLOP_RE = re.compile(r'(?<!\\)([\w.]+:)?"((?:\\.|[^"\\])*)"(~\d+)?')


def stop_word_phrases_on_exact_fields(text, fields, suffix):
    """`text` (cleaned query_string text) with each quoted phrase that needs its stop words
    written as that phrase on each field's exact twin (`<field><suffix>`), the field's
    boost kept; every other term stays on the stemmed fields (oxjob #2302).

    ES's quote_field_suffix would send every quoted term of the query to the twins, so
    `"unconsciousness" OR "loss of consciousness"` lost the stemmed forms of its first
    term and found fewer works than `"unconsciousness"` alone.
    shortcut: over several fields the phrase's clauses are ORed, so a work holding it in
    title and abstract scores their sum, where quote_field_suffix scored the best one.
    """
    def on_exact_fields(m):
        if m.group(1) or not phrase_needs_stop_words(m.group(2)):
            return m.group(0)
        clauses = []
        for field in fields:
            name, _, boost = field.partition("^")
            clauses.append(f"{name}{suffix}:{m.group(0)}" + (f"^{boost}" if boost else ""))
        return clauses[0] if len(clauses) == 1 else "(" + " OR ".join(clauses) + ")"

    return QUOTED_PHRASE_WITH_SLOP_RE.sub(on_exact_fields, text)


def only_stop_words(search_terms):
    """True when every word of the search is an English stop word ("It", "To be")."""
    text = (search_terms or "").lower()
    return WORD_RE.search(text) is not None and all(m.group() in STOP_EN for m in WORD_RE.finditer(text))


def analyzer_subtokens(word):
    """Split one search token the way the standard tokenizer will (see above).

    `e-cigarette*` -> ["e", "cigarette*"]; `smart*` -> ["smart*"]; `1.5*` -> ["1.5*"].
    """
    return [p for p in ANALYZER_SPLIT_RE.split(word) if re.search(r"[\w*?]", p)]


def wildcard_prefix_len(word):
    """Length of the `\w` run immediately before the first `*` -- the prefix the engine
    actually expands. On `covid-19*` that is `19` (2), not `covid-19` (8): the tokenizer
    splits at the hyphen first, so the anchor the prefix rule gets is only `19`.
    """
    m = re.search(r"(\w*)\*", word)
    return len(m.group(1)) if m else 0


def _split_short_prefix_message(word):
    """The fix-it for a short prefix that only LOOKS long (`covid-19*`): say where the
    engine splits the token, so the user isn't told to add characters to a 8-char word.
    Returns None when the token doesn't split (the plain `ab*` message applies)."""
    parts = analyzer_subtokens(word)
    if len(parts) < 2:
        return None
    wild = next((p for p in parts if "*" in p), parts[-1])
    listed = ", ".join(f'"{p}"' for p in parts)
    return (
        f'The search engine splits "{word}" into the words {listed}, so the * applies '
        f'only to "{wild}", which needs at least 3 leading characters before the *. '
        f'Use a longer prefix (e.g. abc*), or drop the wildcard.'
    )


# #364: stemmed text fields whose wildcards are silently wrong. Stemming happens
# at INDEX time, so the literal prefix the user types (e.g. `studies` in
# `studies*`) is usually absent from the stemmed index (it was stored as `studi`)
# and the wildcard matches ~nothing (live: `studies*` = 2,423 stemmed vs
# 2,210,904 no-stem, works-v33). A wildcard must target the no-stem `.exact`
# field instead. This maps each stemmed `.search` param → the `.search.exact`
# param a wildcard has to use. Works-only: the `.no_stem` ES subfields these
# point at exist on the works index. Other entities' `default.search`/
# `display_name.search` have no no-stem sibling and are left unchanged (a
# follow-up would need no-stem mappings added to those indices).
WILDCARD_REQUIRES_EXACT = {
    "default.search": "default.search.exact",
    "title.search": "title.search.exact",
    "abstract.search": "abstract.search.exact",
    "fulltext.search": "fulltext.search.exact",
    "display_name.search": "display_name.search.exact",
    "title_and_abstract.search": "title_and_abstract.search.exact",
    "title_abstract_keywords.search": "title_abstract_keywords.search.exact",
}


def _has_unquoted_wildcard(search_terms):
    """True if a `*`/`?` wildcard appears OUTSIDE quotes (the stemmed-field path).

    A wildcard inside quotes is handled by validate_wildcards (rejected unless it
    carries a proximity slop `~N`, which the engine routes to a no-stem
    `intervals` query — oxjob #355). Only an UNQUOTED wildcard lands on the
    stemmed `.search` field, so that is the shape #364 gates. Both callers get text
    the doors already ran through wildcard_chars_as_punctuation (oxjob #1327).
    """
    if not search_terms or not isinstance(search_terms, str):
        return False
    unquoted = QUOTED_PHRASE_RE.sub(" ", search_terms)
    return any(("*" in word or "?" in word) for word in unquoted.split())


def strip_singleton_wildcard_quotes(search_terms):
    """Unwrap a quoted SINGLE word that contains a wildcard: `"bar*"` -> `bar*`.

    In the OCS URL search contract, quotes only constrain how MULTIPLE words sit
    relative to each other (adjacency/order). Around a single token they're a
    no-op -- a one-word phrase is just the word (guides/searching.mdx). But ES
    `query_string` silently drops a `*`/`?` inside quotes, so those meaningless
    quotes would otherwise null out the wildcard and return ~nothing. Strip them so
    the wildcard runs as written (on the no-stem field; #364's exact-search
    requirement still applies via the validators, unchanged).

    Left untouched: multi-word phrases (`"smart* phone"`, real adjacency) and the
    `~`-neighbor shapes -- proximity (`"smart phone*"~3`) / binary proximity
    (`"a"~3~"b*"`) -- which compile to ES `intervals` queries that DO honor the
    wildcard. Quoted words WITHOUT a wildcard are also left alone (a quoted single
    token can still differ from the bare form when the analyzer splits it on a
    hyphen/slash -- see oxjob #363). This mirrors what OQL already does: a quoted
    wildcard renders to the bare no-stem form (corpus #19). zd#9063
    """
    if not search_terms or not isinstance(search_terms, str):
        return search_terms

    def _unwrap(m):
        inner = m.group(1)
        return inner if ("*" in inner or "?" in inner) else m.group(0)

    return SINGLETON_QUOTE_RE.sub(_unwrap, search_terms)


def _has_wildcard_char(text):
    return "*" in text or "?" in text


def _is_proximity_wildcard(t):
    """A quoted proximity phrase with a wildcard: `"smart phone*"~3` (oxjob #355)."""
    m = PROXIMITY_PHRASE_RE.match(t)
    return bool(m) and _has_wildcard_char(m.group(1))


def _is_adjacent_wildcard_phrase(t):
    """A quoted phrase of 2+ words, no `~N`, with a wildcard: `"smart* phone"` (#355).
    One quoted word (`"studies*"`) is unwrapped upstream and runs bare (#364)."""
    m = ADJACENT_PHRASE_RE.match(t)
    return bool(m) and _has_wildcard_char(m.group(1)) and len(m.group(1).split()) >= 2


def _is_binary_proximity(t):
    """Two quoted operands near each other: `"a"~3~"b"` (#355)."""
    return bool(BINARY_PROXIMITY_RE.match(t))


def _is_list_proximity(t):
    """Three or more quoted operands in one window: `"a"~3~"b"~"c"` (#514)."""
    return bool(LIST_PROXIMITY_RE.match(t))


def _is_split_wildcard_token(t):
    """One bare wildcard token the analyzer splits: `e-cigarette*`, `APP/PS1*` (#1260).
    A parenthesis is Boolean structure (`(meta-analy*)`, `(a*)OR(b*)`), and a backslash
    escapes a wildcard character into text: neither is one bare token."""
    if not t or re.search(r'[\s"()\\]', t) or not _has_wildcard_char(t):
        return False
    return len(analyzer_subtokens(t)) > 1


# The shapes SearchOpenAlex._build_as_typed sends to an `intervals` query. A new
# intervals route adds its check here too, or a Boolean holding it falls back to
# query_string (oxjob #2860).
INTERVALS_SHAPES = (
    _is_proximity_wildcard,
    _is_adjacent_wildcard_phrase,
    _is_binary_proximity,
    _is_list_proximity,
    _is_split_wildcard_token,
)


def needs_intervals(text):
    """True when `text`, as the WHOLE search, takes one of the `intervals` routes
    (INTERVALS_SHAPES). query_string reads none of them right: it drops the wildcard,
    or runs a prefix on a term the index never holds."""
    t = (text or "").strip()
    return any(is_shape(t) for is_shape in INTERVALS_SHAPES)


def _holds_span(run):
    """True when a run of text, or one of its words, needs intervals."""
    return needs_intervals(run) or any(needs_intervals(w) for w in run.split())


def span_boolean_tree(text):
    """A Boolean search whose operands include one that only an `intervals` query reads
    right (needs_intervals), read into a tree; None for any other search (oxjob #2860).

    query_string runs a Boolean as one string, so inside `(meta-analy* OR x)`,
    `covid-19 AND long-term*` or `("developing countr*"~0 OR x)` it ran `meta-analy*`
    as a prefix on a term the index never holds and dropped the wildcard from the
    phrase: 0 works instead of 806,972, with HTTP 200. The intervals routes only fired
    when such an operand was the whole search. So such a Boolean is read with the URL
    parser's grammar, the one the API's echo (`meta.x_query.oql`) and the OQL door
    use (NOT > AND > OR, a space between operands is AND), and each operand is built
    on its own, the way the OQL executor builds each leaf.

    Tree nodes: ("leaf", text, negated) and ("and" | "or", [children], negated). A bare
    run of words holding a split wildcard token (`covid-19 long-term*`) becomes an AND
    of its words, so the token runs alone. Raises APIQueryParamsError when the text
    can't be read for sure: never a silent wrong answer.
    """
    if not text or not isinstance(text, str):
        return None
    if not (_has_wildcard_char(text) or "~" in text) or needs_intervals(text):
        return None
    from query_translation.oqo import BranchFilter
    from query_translation.url_parser import _parse_search_boolean, _tokenize_search_boolean

    # Only the structural repairs. Each operand gets the rest of the cleaning when it is
    # built (tilde_as_text here would split `"a"~3~"b"`).
    cleaned = repair_structure(text.strip())
    tokens = _tokenize_search_boolean(cleaned)
    runs = [t for kind, t in tokens if kind == "PHRASE"]
    if not any(_holds_span(r) for r in runs):
        return None

    unreadable = APIQueryParamsError(
        "This search has a wildcard on a hyphenated word or inside a quoted phrase, and "
        f"AND/OR/NOT or parentheses in a place the engine can't read for sure: {text}. "
        "Check that each AND and OR has a term on both sides and NOT a term after it, or "
        "send the parts as separate filters."
    )

    def branch(join, children, negated):
        children = [c for c in children if c is not None]
        if not children:
            raise unreadable
        if len(children) == 1:
            kind, body, inner = children[0]
            return (kind, body, inner != negated)
        return (join, children, negated)

    def node(n):
        if isinstance(n, BranchFilter):
            if n.join not in ("and", "or"):
                raise unreadable
            return branch(n.join, [node(c) for c in n.filters], n.is_negated)
        value = (n.value or "").strip()
        # A lone operator, parenthesis or `~` read as an operand: nothing an operand can be.
        if value in ("AND", "OR", "NOT", "(", ")") or (not re.search(r"\w", value) and (not value or "~" in value)):
            raise unreadable
        if value.startswith('"'):
            return ("leaf", value, n.is_negated)
        # Punctuation alone (`&`, `-`) is no word: the analyzer drops it, so it goes.
        words = [w for w in value.split() if re.search(r"\w", w)]
        if not words:
            return None
        if len(words) > 1 and (n.is_negated or any(needs_intervals(w) for w in words)):
            # A split wildcard token runs alone; and `NOT dog cat` is cat without dog,
            # as the engine reads it (core/search_negation.py).
            return ("and", [("leaf", w, n.is_negated and i == 0) for i, w in enumerate(words)], False)
        return ("leaf", " ".join(words), n.is_negated)

    try:
        tree = node(_parse_search_boolean("", cleaned))
    except (IndexError, ValueError, AttributeError, RecursionError):
        raise unreadable
    if tree is None:
        raise unreadable
    return tree


def span_boolean_has_span(tree):
    """True when a span_boolean_tree node holds an operand that needs intervals."""
    if tree[0] == "leaf":
        return needs_intervals(tree[1])
    return any(span_boolean_has_span(child) for child in tree[1])


def span_boolean_text(tree):
    """A node without a span operand written back as query_string text."""
    kind, body, negated = tree
    if kind == "leaf":
        text = f"({body})"
    else:
        text = "(" + f" {kind.upper()} ".join(span_boolean_text(c) for c in body) + ")"
    return f"NOT {text}" if negated else text


def complement_query(query):
    """Every work `query` doesn't match."""
    return Q("bool", must=[Q("match_all")], must_not=[query])


def span_boolean_query(node, build_leaf, under_not=False):
    """The ES query for one node of a span_boolean_tree (oxjob #2860): build_leaf(text,
    under_not) is the query for an operand, or for a group of plain operands written as one
    query_string text (under_not: the operand counts against a work); AND is must, OR is
    should, and NOT keeps every work the positive side doesn't match, as _build_as_typed
    negates. The works keyword search builds the same tree with its keyword rule on each
    leaf (core/keyword_search.py, oxjob #2903)."""
    kind, body, negated = node
    under_not = under_not != negated
    if kind == "leaf":
        query = build_leaf(body, under_not)
    else:
        # The arms without a span operand run as one query_string, as they did before,
        # so a 100-term Boolean with one `meta-analy*` stays two queries, not 100. A
        # negated arm stays apart: Lucene reads `a OR NOT b` as `a AND NOT b`.
        plain, rest = [], []
        for child in body:
            (rest if child[2] or span_boolean_has_span(child) else plain).append(child)
        if len(plain) > 1:
            plain = [("leaf", f" {kind.upper()} ".join(span_boolean_text(c) for c in plain), False)]
        children = [span_boolean_query(child, build_leaf, under_not) for child in rest + plain]
        if kind == "and":
            query = Q("bool", must=children)
        else:
            query = Q("bool", should=children, minimum_should_match=1)
    return complement_query(query) if negated else query


def span_boolean_leaves(tree):
    """Every operand text of a span_boolean_tree, left to right."""
    if tree[0] == "leaf":
        return [tree[1]]
    return [text for child in tree[1] for text in span_boolean_leaves(child)]


def validate_wildcard_requires_exact(param, search_terms, index):
    """#364: reject an (unquoted) wildcard on a stemmed `.search` field.

    Stemming removes the literal text the wildcard matches, so the search returns
    wrong/near-empty results. Point the user at the no-stem `.search.exact` field
    where the wildcard works. Mirrors the OQL diagnostic OQL_WILDCARD_NEEDS_EXACT
    so the raw API and OQL give identical guidance (the #337 invariant).
    """
    if not index or not index.lower().startswith("works"):
        return
    exact_param = WILDCARD_REQUIRES_EXACT.get(param)
    if not exact_param:
        return
    if _has_unquoted_wildcard(search_terms):
        raise APIQueryParamsError(
            f'Wildcards (* or ?) require the exact (no-stem) field. "{param}" is '
            "stemmed, so the literal text before the wildcard is removed when the "
            "work is indexed and the search returns wrong results. Use "
            f'"{exact_param}" instead, e.g. {exact_param}:{search_terms}.'
        )


def refuse_wildcard_on_stemmed_text(param, search_terms, entity_or_index):
    """Refuse a wildcard, quoted or not, where the entity's search text is stemmed with no
    exact variant (core.properties.UNSTEMMED_SEARCH_ENTITIES has the why), as OQL's
    OQL_WILDCARD_NEEDS_EXACT does. Text reaches here after wildcard_chars_as_punctuation,
    so each `*` or `?` left is a wildcard."""
    if not isinstance(search_terms, str) or not _has_wildcard_char(search_terms):
        return
    from core.properties import stemmed_search_entity  # core.properties imports core.fields

    entity = stemmed_search_entity(entity_or_index)
    if entity is None:
        return
    raise APIQueryParamsError(
        f'Wildcards (* or ?) need exact (no-stem) search, and "{param}" has no exact '
        f"search variant on {entity}: its text is stemmed, so the literal text before "
        "the wildcard can be missing from the index and the search returns wrong "
        "results. Remove the wildcard."
    )


def validate_top_level_search_wildcard(search_terms, index, is_exact):
    """#364: gate a wildcard on the top-level `?search=` / scoped-search path.

    The default top-level search is stemmed, so an (unquoted) wildcard there is
    silently wrong (same root cause as the filter form). Require the exact route
    (the `search.exact=` param, or the `default.search.exact` filter). `is_exact`
    is True when the caller already routes to the no-stem path (the `search.exact`
    / `search.title.exact` / `search.title_and_abstract.exact` params, which set
    search_type=exact), in which case the wildcard is fine. Works-only — other
    indices have no no-stem search path; a stemmed one refuses the wildcard outright.
    """
    refuse_wildcard_on_stemmed_text("search", search_terms, index)
    if is_exact or not index or not index.lower().startswith("works"):
        return
    if _has_unquoted_wildcard(search_terms):
        raise APIQueryParamsError(
            "Wildcards (* or ?) require exact (no-stem) search. The default search "
            "is stemmed, so the literal text before the wildcard is removed when "
            "the work is indexed and the search returns wrong results. Use the "
            "search.exact= parameter instead (or the default.search.exact filter), "
            f"e.g. search.exact={search_terms}."
        )


def _validate_wildcard_token(word):
    """Reject the wildcard shapes #337 closed; no-op for tokens without a wildcard.

    - leading `*`/`?` (e.g. `*phone`) reaches ES as a raw parse error
      ("Failed to parse query") because we pin allow_leading_wildcard=False;
    - a `*` with fewer than 3 leading characters (e.g. `ab*`) misses the wildcard
      detector and silently degrades to a literal that matches ~nothing.
    """
    if "*" not in word and "?" not in word:
        return
    # Leading wildcard attached to text (`*phone`, `?cycle`) — bare `*`/`?`
    # (length 1) is left alone; it isn't treated as a wildcard today.
    if len(word) > 1 and word[0] in "*?":
        raise APIQueryParamsError(
            f'Leading wildcards are not supported (too expensive): "{word}". '
            "Anchor the wildcard with at least 3 leading characters, e.g. cycle*."
        )
    # A `*` needs >=3 word characters immediately before it (matches the engine
    # detector). Count the run of `\w` chars directly preceding the first `*`, not
    # from the token start, so leading punctuation that query_string treats as
    # structure -- e.g. the grouping paren in `(manufactur*)` -- doesn't zero out
    # the count and wrongly trip this guard (zd#9063). star == 0 is a leading/bare
    # `*` (handled above or left alone), not a prefix.
    star = word.find("*")
    if star > 0:
        chars_before = wildcard_prefix_len(word)
        if chars_before < 3:
            # `covid-19*`: the run before the `*` is short only because the tokenizer
            # splits at the hyphen -- say so instead of "add characters" (oxjob #1260).
            split_msg = _split_short_prefix_message(word)
            if split_msg:
                raise APIQueryParamsError(split_msg)
            raise APIQueryParamsError(
                f'A * wildcard needs at least 3 leading characters: "{word}". '
                "Add characters before the *, e.g. abc*."
            )


def _validate_wildcard_budget(words):
    """Cap prefix-expansion cost inside one ES `intervals` query (oxjob #355 guard).

    Two short prefix-wildcards in a single intervals query multiply postings-list
    expansion — live on works-v33 `"pro* pro*"` ran ~265ms vs ~45ms once each prefix
    is >=4 chars. So: at most MAX_WILDCARDS_PER_INTERVALS (2) wildcard tokens per
    query, and when there are exactly two, each TRAILING-`*` prefix token (the cost
    driver; `?`/embedded wildcards are bounded) needs >=MULTI_WILDCARD_MIN_PREFIX (4)
    leading chars. A lone wildcard is untouched (keeps #337's >=3-char floor), so the
    already-shipped single-wildcard adjacency/proximity cases (Goal A, L02c) don't
    regress. `words` is every token across the intervals query (both operands, for the
    binary case).
    """
    wild = [w for w in words if "*" in w or "?" in w]
    if len(wild) <= 1:
        return
    if len(wild) > MAX_WILDCARDS_PER_INTERVALS:
        raise APIQueryParamsError(
            f"At most {MAX_WILDCARDS_PER_INTERVALS} wildcards (* or ?) are allowed in "
            f"one phrase or proximity search; this has {len(wild)}. Remove a wildcard "
            "or split it into separate searches (it gets too expensive otherwise)."
        )
    for w in wild:
        # Only a trailing-`*` prefix drives the multiplicative expansion; require a
        # longer anchor for it when a second wildcard is present.
        if w.endswith("*") and w.count("*") == 1 and "?" not in w:
            # The anchor is the run before the `*` (after any analyzer split), not the
            # whole token: `x-ray*` expands the prefix `ray`, not `x-ray` (oxjob #1260).
            if wildcard_prefix_len(w) < MULTI_WILDCARD_MIN_PREFIX:
                raise APIQueryParamsError(
                    f"With two wildcards in one phrase or proximity search, each * "
                    f"needs at least {MULTI_WILDCARD_MIN_PREFIX} leading characters "
                    f'(for performance): "{w}". Use a longer prefix (e.g. abcd*), drop '
                    "a wildcard, or split into separate searches."
                )


def validate_wildcards(search_terms):
    """Reject unsupported wildcard shapes with friendly messages (oxjob #337).

    Mirrors the OQL v2 diagnostics (OQL_LEADING_WILDCARD, OQL_SHORT_WILDCARD_PREFIX)
    so the raw API and OQL give identical guidance. The "wildcards must target the
    no-stem field" rule (#364) is enforced separately by
    validate_wildcard_requires_exact (it needs the field param, not just the terms).

    Wildcards inside quotes ARE allowed and just have their per-token shape checked
    (no leading wildcard, >=3-char prefix): a single quoted word (`"studies*"`, whose
    quotes are a no-op -- strip_singleton_wildcard_quotes unwraps it, zd#9063), a
    multi-word adjacency phrase (`"smart* phone"`), and a proximity phrase
    (`"smart phone*"~3`) -- the multi-word forms compile to ES `intervals` queries
    (#355) rather than being dropped, whole or as one operand of a Boolean (#2860).
    """
    if not search_terms or not isinstance(search_terms, str):
        return

    # A Boolean holding an intervals operand runs each operand on its own (oxjob #2860),
    # so each is checked as if it were the whole search; that admits `"smart* phone"`
    # as one arm of an OR.
    tree = span_boolean_tree(search_terms)
    if tree is not None:
        for operand in span_boolean_leaves(tree):
            validate_wildcards(operand)
        return

    # A `*`/`?` inside a MULTI-word quoted phrase is supported via intervals: an
    # adjacency phrase `"smart* phone"` (ordered, max_gaps=0) or a proximity phrase
    # `"smart phone*"~N` (#355). A single quoted word is unwrapped upstream and runs
    # as a bare wildcard on the no-stem field (#364).
    stripped = search_terms.strip()

    # Binary proximity `"A"~N~"B"` (oxjob #355 Goal B) -> intervals. Both operands and
    # their wildcards live in ONE intervals query, so validate every operand token and
    # apply the shared wildcard budget across BOTH operands. Handle it before the
    # per-phrase loop below, because that loop would see `"A"` (followed by `~N`) as a
    # proximity phrase but mis-classify the trailing `"B"` operand and wrongly reject it.
    mbin = BINARY_PROXIMITY_RE.match(stripped)
    if mbin:
        words = mbin.group(1).split() + mbin.group(3).split()
        for word in words:
            _validate_wildcard_token(word)
        _validate_wildcard_budget(words)
        return

    # K-ary list proximity `"A"~N~"B"~"C"[...]` (oxjob #514) — same one-intervals-query
    # treatment as binary: validate every operand token and apply the shared wildcard
    # budget across ALL operands (handled before the per-phrase loop for the same reason).
    if LIST_PROXIMITY_RE.match(stripped):
        words = [w for op in re.findall(r'"([^"]*)"', stripped) for w in op.split()]
        for word in words:
            _validate_wildcard_token(word)
        _validate_wildcard_budget(words)
        return

    for phrase in QUOTED_PHRASE_RE.findall(search_terms):
        if "*" not in phrase and "?" not in phrase:
            continue
        # Proximity phrase `"…"~N` -> intervals (oxjob #355, L02c/PW7).
        if re.search(re.escape(f'"{phrase}"') + r"~\d", search_terms):
            for word in phrase.split():
                _validate_wildcard_token(word)
            _validate_wildcard_budget(phrase.split())
            continue
        # Adjacency phrase: the WHOLE search is a single multi-token quoted phrase
        # containing a wildcard (`"smart* phone"`) -> intervals ordered, max_gaps=0
        # (oxjob #355, Goal A).
        if stripped == f'"{phrase}"' and len(phrase.split()) >= 2:
            for word in phrase.split():
                _validate_wildcard_token(word)
            _validate_wildcard_budget(phrase.split())
            continue
        # Single quoted word with a wildcard (`"studies*"`): the quotes are a no-op
        # (a one-token phrase is just the word; OCS quotes only constrain multi-word
        # adjacency/order -- guides/searching.mdx). strip_singleton_wildcard_quotes()
        # unwraps it upstream and it runs as an unquoted wildcard on the no-stem
        # field, so accept it here -- just enforce the per-token shape rules. This
        # matches OQL, which already routes a quoted wildcard to `.search.exact`
        # (corpus #19); the old reject (#337's OQL_WILDCARD_IN_QUOTES) was reversed
        # in #364. (#364's exact-search requirement is enforced by the field-aware
        # validators, not here.) zd#9063
        if len(phrase.split()) == 1:
            _validate_wildcard_token(phrase)
            continue
        # A multi-word quoted wildcard that span_boolean_tree didn't read as one
        # operand (a boost or other suffix on the quotes) can't route to intervals,
        # and query_string would drop the wildcard, so it stays rejected.
        raise APIQueryParamsError(
            f'Wildcards (* or ?) do not work inside this quoted phrase: "{phrase}". '
            'For a multi-word phrase use an adjacency phrase ("smart* phone") or '
            'proximity ("smart phone*"~3), as the whole search or as one operand '
            'of AND, OR or NOT.'
        )

    # Outside quotes, check each whitespace-delimited token.
    unquoted = QUOTED_PHRASE_RE.sub(" ", search_terms)
    for word in unquoted.split():
        _validate_wildcard_token(word)


def validate_search_terms(search_terms):
    """Reject queries that combine many long quoted phrases with OR.

    Phrase queries on the works fulltext field have cost roughly proportional
    to phrase token count times posting-list length. A handful of long phrases
    OR'd together multiplies that cost across all clauses, which makes these
    queries disproportionately expensive on Elasticsearch. Bulk citation
    lookups should be issued as separate requests instead.

    Also rejects unsupported wildcard shapes (oxjob #337) so leading wildcards
    don't reach ES as a raw parse error and short-prefix wildcards don't silently
    degrade to a literal.
    """
    if not search_terms:
        return
    validate_wildcards(search_terms)
    long_phrases = [
        p for p in QUOTED_PHRASE_RE.findall(search_terms)
        if len(p) > LONG_PHRASE_CHAR_THRESHOLD
    ]
    if len(long_phrases) > MAX_LONG_PHRASES_IN_OR:
        raise APIQueryParamsError(
            f"This search combines more than {MAX_LONG_PHRASES_IN_OR} long "
            f"quoted phrases (>{LONG_PHRASE_CHAR_THRESHOLD} chars each) with "
            "OR. Lots of long-phrase OR searches are not supported. Try "
            "sending each phrase as a separate request."
        )


# Visually-similar Unicode punctuation that users paste from Word/web. Without
# folding these to ASCII, query-syntax detection (phrase quotes, booleans)
# is silently bypassed and exact-phrase searches degrade to keyword searches.
_SEARCH_INPUT_TRANSLATION = {
    # double-quote variants -> "
    0x201C: '"', 0x201D: '"', 0x201E: '"', 0x201F: '"',
    # single-quote / apostrophe variants -> ' (never a phrase delimiter here,
    # so children’s etc. stay intact)
    0x2018: "'", 0x2019: "'", 0x201A: "'", 0x201B: "'",
    # whitespace lookalikes -> regular space
    0x00A0: " ", 0x2002: " ", 0x2003: " ", 0x2004: " ", 0x2005: " ",
    0x2006: " ", 0x2007: " ", 0x2008: " ", 0x2009: " ", 0x200A: " ",
    0x202F: " ", 0x205F: " ", 0x3000: " ",
    # zero-width / invisible -> removed. The joiners U+200C / U+200D are removed too, but
    # by normalize_search_input itself, so SearchOpenAlex can keep them (oxjob #2753).
    0x200B: None, 0xFEFF: None, 0x00AD: None,
}

# oxjob #2753: the zero-width non-joiner U+200C (the Persian half-space) and joiner U+200D.
# Persian, Sorani Kurdish, South Azerbaijani and Urdu write a half-space inside many words
# ("investment", "data", "becomes" all carry one); Indic scripts use both. The standard
# tokenizer keeps a joiner inside the token (_analyze on works-v42), but every search deleted
# it, so no spelling found a word written with one: 249,599 works' abstracts and 20,329
# titles (30 Nov 2026; fresh 60: 1/60 found, controls 60/60). A search that holds a joiner now
# runs each such word or quoted phrase as an OR of its spellings (half_space_spellings).
JOINER_RE = re.compile("[\u200c\u200d]")
# The Arabic-script Unicode blocks (Arabic, Supplement, Extended-B, Extended-A, presentation
# forms A and B). Block ranges, so they hold Arabic punctuation and digits too: a half-space
# beside one of those reads as a space, which changes no word.
ARABIC_BLOCKS = "\u0600-\u06ff\u0750-\u077f\u0870-\u089f\u08a0-\u08ff\ufb50-\ufdff\ufe70-\ufefc"
# A half-space between two Arabic-script characters, read as a space the way Lucene's
# PersianCharFilter (and Elasticsearch's `persian` analyzer) read it: Persian abstracts write
# these words with the half-space (72-74% of five common ones), a space (24-31%) or joined
# (1-3%).
ARABIC_HALF_SPACE_RE = re.compile(f"(?<=[{ARABIC_BLOCKS}])\u200c+(?=[{ARABIC_BLOCKS}])")
# What half_space_spellings rewrites: a quoted phrase with whatever is glued after it (`~N`), or
# a run of characters outside quotes with no space, parenthesis or quote in it.
HALF_SPACE_UNIT_RE = re.compile(r'"[^"]*"[^\s()"]*|[^\s()"]+')


def delete_joiners(text):
    return JOINER_RE.sub("", text)


def _half_space_as_space(text):
    """Each Arabic-script half-space a space, every other joiner deleted (oxjob #2753)."""
    return delete_joiners(ARABIC_HALF_SPACE_RE.sub(" ", text))


def half_space_spellings(text):
    """`text` with each word or quoted phrase that holds a joiner written as an OR of its
    spellings, or None when none does (oxjob #2753): joiners deleted (text written joined,
    what a search found before), kept (text written with the half-space), and each
    Arabic-script half-space as a space, the parts kept together as a phrase (text written
    with a space).

    `A<ZWNJ>B C` -> `(AB OR A<ZWNJ>B OR "A B") C`, where A<ZWNJ>B is a Persian word with a half-space.

    Each word is spelled on its own, so a work that writes one word one way and another
    word another way is found, across title and abstract too; and NOT, applied to the whole
    group, excludes every spelling. The cleaner's separators (`:` `/` `[` `]` `<` `>`, tags)
    become spaces first, as clean_query_string_text makes them, so a unit is a word it reads.
    A joiner that leaves nothing, an operator or no letter (`OR<ZWNJ>`, a lone joiner) is
    deleted, as before.
    shortcut: a phrase is spelled whole, so a phrase of two half-space words that a work
    spells two ways is missed (and not excluded by NOT); per-word phrase spellings would need
    intervals queries. A word with a wildcard gets the deleted and kept spellings and its
    parts ANDed (`A AND B*`, when the wildcard part keeps 3 letters); a word with `~` or a
    backslash, or a phrase with a wildcard or anything but `~N` glued after it, keeps the
    deleted spelling (as before #2753). Spellings are ORed in query_string, so a work's
    score sums its matching spellings and a rare spelling scores higher (IDF).
    """
    if not text or not JOINER_RE.search(text) or '\\"' in text:
        return None
    text = separate_and_pair_quotes(text)
    expanded = False

    def spell(m):
        nonlocal expanded
        unit = m.group(0)
        joined = delete_joiners(unit)
        if joined == unit:
            return unit
        wild = "*" in unit or "?" in unit
        if unit.startswith('"'):
            phrase = QUOTED_PHRASE_WITH_SLOP_RE.fullmatch(unit)
            if wild or phrase is None or not joined.strip('"'):
                return joined
            inner, slop = phrase.group(2), phrase.group(3) or ""
            forms = [f'"{f}"{slop}' for f in (delete_joiners(inner), inner, _half_space_as_space(inner))]
        elif "~" in unit or "\\" in unit or joined in _OPERATORS or not any(ch.isalnum() for ch in joined):
            return joined
        else:
            forms = [joined, unit]
            parts = _half_space_as_space(unit).split()
            if len(parts) > 1 and not wild:
                forms.append('"' + " ".join(parts) + '"')
            elif len(parts) > 1 and wildcard_prefix_len(parts[-1]) >= 3:
                forms.append("(" + " AND ".join(parts) + ")")
        expanded = True
        return "(" + " OR ".join(dict.fromkeys(forms)) + ")"

    spelled = HALF_SPACE_UNIT_RE.sub(spell, text)
    return spelled if expanded else None


# Lucene syntax the docs do NOT list (oxjob #633, session 8). `query_string` honors the
# whole Lucene mini-language, but help.openalex.org documents only AND/OR/NOT, quotes,
# `~N` proximity/fuzzy and `*`/`?` wildcards. The rest is live purely by inheritance on
# the boolean/phrase/wildcard branches (the plain branch is analyzed, where these chars
# are punctuation already): `-`/`+` at a token start = prohibit/require, `^N` = boost,
# `{a TO b}` = range, `&&` = AND. Prod-measured over 7d of traffic nobody uses them on
# purpose (0 deliberate boosts; 1 deliberate `-prohibit` per 30d of hand-written
# queries), while ~3,800 req/wk of pasted titles that happen to contain an uppercase
# AND/OR plus a spaced hyphen (`MARKET -LEVEL …`) silently EXCLUDE the very paper they
# look up (0 results as sent, 1 escaped), and a leading `NOT -dog` 500s. So, outside
# double quotes, they are escaped to literal text — which is what the analyzer makes of
# them on every other path (`+cancer -treatment` = `cancer treatment`; `C++` = `c`).
# Inside quotes Lucene already treats them literally. Token-leading only for `+`/`-`
# (`COVID-19`, `state-of-the-art` are single terms to the parser either way). Documented
# syntax is untouched: `~`, `*`, `?`, `"`, `(`, `)`, AND/OR/NOT.
#
# `!` joined this set with #633's negation work. A LEADING `!` on a search value is the
# classic API's own negation operator (`display_name.search:!dog`) and is stripped by
# `core/filter.py` / `core/shared_view.py` before the value ever reaches here, so it never
# sees this function. Any `!` that survives is mid-value (`dog !cat`), where ES
# query_string would read it as Lucene NOT on the boolean/phrase/wildcard branches while
# the plain analyzed branch drops it as punctuation — the same silent split-brain the rest
# of this set exists to close (measured: `dog!cat` = `dog cat` = 3,230, but `dog AND !cat`
# would have run as `dog NOT cat`). Literal is the honest reading, and the documented way
# to negate mid-query is `NOT`.
_LUCENE_ESCAPE_ANYWHERE = set("^&{}!")
_LUCENE_ESCAPE_TOKEN_LEADING = set("+-")


def escape_undocumented_lucene(text):
    """Escape the undocumented Lucene operators in `text`, outside double quotes.

    `^ & { }` anywhere; `+`/`-` only at the start of a token (start of string, or
    after whitespace / an opening paren). An already-escaped char (preceded by a
    backslash) is left alone. Quote state toggles on every `"`; an unbalanced
    trailing quote leaves the tail unescaped, which is the conservative side.
    """
    if not text:
        return text
    out = []
    in_quote = False
    prev = ""
    for ch in text:
        if ch == '"':
            in_quote = not in_quote
        elif not in_quote and prev != "\\":
            if ch in _LUCENE_ESCAPE_ANYWHERE:
                ch = "\\" + ch
            elif ch in _LUCENE_ESCAPE_TOKEN_LEADING and (
                prev == "" or prev.isspace() or prev == "("
            ):
                ch = "\\" + ch
        out.append(ch)
        prev = ch[-1]
    return "".join(out)


def _unescaped(text, i):
    """True when text[i] is not escaped by a backslash."""
    return i == 0 or text[i - 1] != "\\"


def _blank(text, positions):
    """`text` with the characters at `positions` made spaces."""
    if not positions:
        return text
    return "".join(" " if i in positions else ch for i, ch in enumerate(text))


def pair_quotes(text):
    """`text` with each double quote that has no partner made a space.

    Only an odd count is repaired, so a well-formed search is never touched. Inside a
    phrase, a quote followed by a letter or digit can't close it, so it is text: the
    `"Putting the "Visual Back"` of a title whose curly quote normalize_search_input
    made straight. A phrase still open at the end loses its opening quote.
    """
    if text.count('"') % 2 == 0 and '\\"' not in text:
        return text
    quotes = [i for i, ch in enumerate(text) if ch == '"' and _unescaped(text, i)]
    if len(quotes) % 2 == 0:
        return text
    stray, open_at = set(), None
    for i in quotes:
        if open_at is None:
            open_at = i
        elif i + 1 == len(text) or not text[i + 1].isalnum():
            open_at = None
        else:
            stray.add(i)
    if open_at is not None:
        stray.add(open_at)
    return _blank(text, stray)


def pair_parens(text):
    """`text` with each parenthesis outside quotes that has no partner made a space:
    a `)` with nothing open (truncated `..., China)`), a `(` never closed."""
    if "(" not in text and ")" not in text:
        return text
    stray, opened, in_quote = set(), [], False
    for i, ch in enumerate(text):
        if ch not in '"()' or not _unescaped(text, i):
            continue
        if ch == '"':
            in_quote = not in_quote
        elif in_quote:
            continue
        elif ch == "(":
            opened.append(i)
        elif opened:
            opened.pop()
        else:
            stray.add(i)
    stray.update(opened)
    return _blank(text, stray)


FUZZY_OR_SLOP_RE = re.compile(r"\d+(?:\.\d+)?")


def tilde_as_text(text):
    """`text` with each `~` outside quotes that is neither fuzzy (`word~`, `word~1`) nor
    proximity (`"a b"~5`) made a space. ES reads whatever follows a `~` as a fuzziness:
    `Victo~,,,S.` or `100~MHz` failed with "fuzziness cannot be" (2,295 HTTP 500s in a
    week, oxjob #1889). A word's fuzziness above 2 is a range like `1914~1918`, so text."""
    if "~" not in text:
        return text
    stray, in_quote = set(), False
    for i, ch in enumerate(text):
        if ch == '"' and _unescaped(text, i):
            in_quote = not in_quote
        if ch != "~" or in_quote or not _unescaped(text, i):
            continue
        before = text[i - 1] if i else ""
        number = FUZZY_OR_SLOP_RE.match(text, i + 1)
        end = number.end() if number else i + 1
        ends_term = end == len(text) or text[end].isspace() or text[end] == ")"
        if before == '"':
            ok = ends_term
        else:
            ok = (before.isalnum() or before in "*?") and ends_term and (
                not number or float(number.group()) <= 2
            )
        if not ok:
            stray.add(i)
    return _blank(text, stray)


# Lucene syntax the API doesn't offer, made text: HTML tags (`<i>`, `</sup>`), then
# `/` (regex), `:` (field), `[ ]` (range) and a lone `<` or `>`.
NOT_OFFERED_SYNTAX_RE = re.compile(r"</?[A-Za-z][^<>]*>|[/:\[\]<>]")
_OPERATORS = ("AND", "OR", "NOT")


def _trim_dangling(text):
    """`text` without what the parser can't end or start on: trailing AND/OR/NOT and
    backslashes, leading AND/OR. Only whole words count (`Finland` keeps its `and`); a
    trailing lowercase and/not goes too, as it always has. Inner spacing is kept:
    keyword_search adds keywords only when the cleaned text equals the typed text.
    Returns `text` as typed when nothing would be left, so ES rejects it (a JSON 400)."""
    parts = re.split(r"(\s+)", text.strip())
    while parts:
        last = parts[-1].rstrip("\\")
        if last and last not in _OPERATORS and last.lower() not in ("and", "not"):
            parts[-1] = last
            break
        del parts[-2:]
    while parts and parts[0] in ("AND", "OR"):
        del parts[:2]
    return "".join(parts) or text


def repair_structure(text):
    """The structural repairs of clean_query_string_text alone: a quote or parenthesis with
    no partner and a dangling operator go. The URL parser reads a search through it, so the
    echo and the website run the Boolean the engine runs (oxjob #3396)."""
    return _trim_dangling(pair_parens(pair_quotes(text)))


def is_boolean_text(text):
    """True when the engine reads `text` as a Boolean search. A leading NOT (multi-operand
    shapes like `NOT dog cat`; the single-operand shape is complemented in build_query) must
    reach the query_string parser: the plain `match` branch would drop `not` as a stopword
    and silently run the positive query (oxjob #857)."""
    return any(word in text for word in (" AND ", " OR ", " NOT ")) or has_leading_not(text)


def separate_and_pair_quotes(text):
    """The cleaner's first steps: syntax the API doesn't offer (`:` `/` `[` `]` `<` `>`,
    tags) becomes a space, then a quote with no partner does. half_space_spellings runs them
    too, so it reads the words the query_string will (oxjob #2753)."""
    return pair_quotes(NOT_OFFERED_SYNTAX_RE.sub(" ", text))


def repaired_query_string_text(text):
    """clean_query_string_text without its last step, the escape: syntax the API doesn't
    offer made text, unpaired quotes and parentheses and dangling operators gone, AND-groups
    beside an OR in parentheses. The keyword rule finds its keyword phrases on this text, the
    words the query_string runs (oxjob #4400): on the typed text, a `/` or `:` the cleaner
    made a space dropped every keyword from the search."""
    text = _trim_dangling(tilde_as_text(pair_parens(separate_and_pair_quotes(text))))
    # NOT > AND > OR, as the docs and the echo read it: Lucene's own parser drops the
    # terms beside an OR that sits next to an AND (oxjob #1050).
    return explicit_boolean_precedence(text)


def clean_query_string_text(text):
    """User search text made safe for ES `query_string` (oxjob #1889), keeping the
    documented syntax: AND/OR/NOT, quotes, parentheses, `~N`, `*`/`?` wildcards.

    Every query_string built from user text runs this. What the parser would read as
    syntax the API doesn't offer becomes text, as the analyzer reads it on the plain
    path; before, each of these reached ES raw and came back as HTTP 500. An AND-group
    beside an OR gets its parentheses written in (core/search_precedence.py).
    """
    # The escape last, so it sees the final token boundaries (oxjob #633).
    return escape_undocumented_lucene(repaired_query_string_text(text))


def normalize_search_input(text, keep_joiners=False):
    """keep_joiners: leave U+200C / U+200D in, for SearchOpenAlex.half_space_search
    (oxjob #2753); every other caller gets them deleted, as before."""
    if not text or not isinstance(text, str):
        return text
    text = text.translate(_SEARCH_INPUT_TRANSLATION)
    return text if keep_joiners else delete_joiners(text)


def _as_one_clause(spelled):
    """A spelling as one query_string clause: a phrase or a lone word in quotes, anything else in parentheses."""
    bare = spelled.rstrip(",;")
    if re.fullmatch(r'"[^"]*"', bare):
        return bare
    if re.fullmatch(r"[\w.'’]+", bare):
        # `A.I.` stays bare: in quotes its `A` would read as a stop word and move it to the exact fields
        return bare if phrase_needs_stop_words(bare) else f'"{bare}"'
    return f"({spelled})"


class SearchOpenAlex:
    def __init__(
        self,
        search_terms,
        primary_field=None,
        secondary_field=None,
        tertiary_field=None,
        is_author_name_query=False,
        is_semantic_query=False,
        combine_fields=False,
        citation_scaling="sqrt",
        works_text=False,
        alternate_titles=False,
        thai_words=True,
        acronyms=True,
        keep_joiners=False,
        entity_names=False,
        other_name_fields=(),
        is_works=False,
        match_only=False,
        lean_boosts=True,
    ):
        terms = normalize_search_input(search_terms, keep_joiners=True)
        # oxjob #2753: the half-space joiners U+200C / U+200D. keep_joiners is set only on the
        # search half_space_search spells (and its copies); every other search deletes them, as
        # before, and keeps the typed terms with them for half_space_search. Copies never need
        # them: build_query spells (or finds nothing to spell) before it makes any copy.
        self.keep_joiners = keep_joiners
        has_joiner = not keep_joiners and terms and JOINER_RE.search(terms)
        self.typed_with_joiners = terms if has_joiner else None
        self.search_terms = delete_joiners(terms) if has_joiner else terms
        # False on the copy thai_words_search ORs beside, so it isn't built twice (oxjob #2645).
        self.thai_words = thai_words
        # False on the copies acronym_spelling ORs together, so it isn't spelled twice (oxjob #3640).
        self.acronyms = acronyms
        # A works search whose title field also covers the work's alternate_titles
        # (oxjob #1610); see _alternate_titles_search. Set only by the works builders.
        self.alternate_titles = alternate_titles
        # A search of institution, source, publisher or funder names (oxjob #3430); see entity_name_query.
        self.entity_names = entity_names
        # The fields where a whole other name ("NASA") ranks the record up (oxjob #4083).
        self.other_name_fields = other_name_fields
        # A works search: its text fields have the `.no_stem` siblings stop-word phrases
        # use (oxjob #1883). Other indexes search display_name too, without them.
        self.works_text = works_text
        # Any works search, copies included: only the works builders set works_text or alternate_titles.
        self.is_works = is_works or works_text or alternate_titles
        # A single-field plain search without its phrase clause, which finds nothing more (oxjob #4131): the
        # alternate-titles branch of a lean search.
        self.match_only = match_only
        # False on copies: a lean search's boosts go once around all its branches, not into each (oxjob #4131).
        self.lean_boosts = lean_boosts
        # The cleaned text with its other spellings written in, once build_query decides so (oxjob #4131).
        self.folded_text = None
        self.primary_field = primary_field if primary_field else "display_name"
        self.secondary_field = secondary_field
        self.tertiary_field = tertiary_field
        self.is_author_name_query = is_author_name_query
        self.is_semantic_query = is_semantic_query
        # When True, BOTH the Boolean/phrase/wildcard branch AND the plain (non-boolean)
        # multi-word branch of primary_secondary[_tertiary]_match_query go cross-field:
        # the Boolean branch emits ONE query_string over a `fields` list, and the plain
        # branch emits a `cross_fields` multi_match (analyzed, so special-char literals
        # like `c++` are safe). Each search word then need only appear *somewhere* across
        # the fan-out fields, so `a b` == `a AND b` == two-filter. Started as the boolean
        # title_and_abstract.search fix (#191.7); extended to the plain path + the 3-field
        # default.search/fulltext.search columns (#399). Set only on works fan-out search
        # builders; the entity searches that share these functions never set it.
        self.combine_fields = combine_fields
        # Works searches pass works_citation_scaling() ("sat" since oxjob #1521);
        # every other entity keeps sqrt.
        self.citation_scaling = citation_scaling
        # A title's `?` (or a lone `*`) is punctuation, not a wildcard (oxjob #1327). The doors
        # (shared_view, SearchField) apply it before validating; this covers every other
        # caller (group_by recompute, stats, autocomplete). Idempotent.
        if not is_semantic_query:
            self.search_terms = wildcard_chars_as_punctuation(self.search_terms)
            self.typed_with_joiners = wildcard_chars_as_punctuation(self.typed_with_joiners)

    def _copy(self, **changes):
        """A copy of this search with some settings changed."""
        settings_now = dict(
            search_terms=self.search_terms,
            primary_field=self.primary_field,
            secondary_field=self.secondary_field,
            tertiary_field=self.tertiary_field,
            is_author_name_query=self.is_author_name_query,
            combine_fields=self.combine_fields,
            citation_scaling=self.citation_scaling,
            works_text=self.works_text,
            alternate_titles=self.alternate_titles,
            thai_words=self.thai_words,
            acronyms=self.acronyms,
            keep_joiners=self.keep_joiners,
            entity_names=self.entity_names,
            other_name_fields=self.other_name_fields,
            is_works=self.is_works,
            match_only=self.match_only,
            lean_boosts=False,
        )
        return SearchOpenAlex(**{**settings_now, **changes})

    def _with_terms(self, search_terms):
        """A copy of this search with other terms (same fields and settings)."""
        return self._copy(search_terms=search_terms)

    def _on_stemmed_works_text(self):
        """True when this works search reads only stemmed text fields that have a
        `.no_stem` sibling (oxjob #1883)."""
        fields = [f for f in (self.primary_field, self.secondary_field, self.tertiary_field) if f]
        return self.works_text and all(f in NO_STEM_TEXT_FIELDS for f in fields)

    def _exact_twin_suffix(self):
        """The suffix naming each searched field's unstemmed twin, where a short quoted
        phrase holding a stop word runs so its stop words count ("To be or not to be",
        "vitamin A deficiency"); None when the fields have no twins (oxjob #1883)."""
        if self._on_stemmed_works_text():
            return ".no_stem"
        # The Thai variant's stemmed sub-fields have `_exact` twins (oxjob #2645).
        fields = [f for f in (self.primary_field, self.secondary_field, self.tertiary_field) if f]
        if fields and all(f in THAI_STEMMED_FIELDS for f in fields):
            return "_exact"
        return None

    def _query_string(self, **kwargs):
        """A query_string clause of the match builders: AND between words, no leading
        wildcard, and each stop-word phrase on the exact twins (_exact_twin_suffix)."""
        query = self.folded_text or self.search_terms
        suffix = self._exact_twin_suffix()
        if suffix:
            fields = kwargs.get("fields") or [kwargs["default_field"]]
            query = stop_word_phrases_on_exact_fields(query, fields, suffix)
        return Q(
            "query_string",
            query=query,
            default_operator="AND",
            allow_leading_wildcard=False,
            **kwargs,
        )

    def _stop_words_only_search(self):
        """A plain search made only of stop words ("It", "To be") matched nothing: the
        stemmed fields drop every word. Return the same search on the `.no_stem` fields,
        else None (oxjob #1883)."""
        if (
            not self._on_stemmed_works_text()
            or self.has_phrase()
            or self.is_boolean_search()
            or not only_stop_words(self.search_terms)
        ):
            return None
        return self._copy(
            primary_field=f"{self.primary_field}.no_stem",
            secondary_field=f"{self.secondary_field}.no_stem" if self.secondary_field else None,
            tertiary_field=f"{self.tertiary_field}.no_stem" if self.tertiary_field else None,
        )

    def words_joined_by_star(self):
        """The terms with each `*` between two word characters made a space, when the
        search has one and is a plain stemmed search; else None (oxjob #1327).

        A name like `International Journal of Radiation Oncology*Biology*Physics` reads
        as one wildcard term (`oncology*biology*physics`) that no indexed token can
        match, since the tokenizer splits at the `*`: the sources search returned 0. The
        words-only reading is ORed in, so a real infix wildcard (`chem*stry`) still
        matches what it did. Not on the exact (no-stem) search, where a wildcard is the
        reason to be there (#364), nor on raw affiliation strings (their exact filter
        shares the field), nor on Boolean or quoted searches.
        """
        t = self.search_terms
        if (
            "*" not in t or not STAR_BETWEEN_WORDS_RE.search(t) or '"' in t
            or self.is_semantic_query or self._is_no_stem() or self.is_boolean_search()
            or self.primary_field == "authorships.raw_affiliation_strings"
        ):
            return None
        return STAR_BETWEEN_WORDS_RE.sub(" ", t)

    def curly_apostrophe_spelling(self):
        """The terms with each in-word `'` written `’`, when the search has one; else
        None (oxjob #1882).

        normalize_search_input makes every typed `’` a straight `'`, but the indexes keep
        a title's own glyph inside its token (standard tokenizer, no char filter):
        `Hartmann’s procedure` is indexed `hartmann’s`. So the 4.4M works whose title has
        a curly apostrophe were found by none of those words, even by their own pasted
        title. The `’` spelling is ORed in, so either glyph finds both.
        shortcut: one extra clause per apostrophe search; drop it once the works index
        maps apostrophes itself (#1882 phase 2, rebuild with a char filter).
        Not under NOT, where ORing two spellings would let the other one through; not on
        semantic search, which reads meaning, not tokens.
        """
        t = self.search_terms
        if (
            "'" not in t or self.is_semantic_query
            or not IN_WORD_APOSTROPHE_RE.search(t)
            or " NOT " in t or has_leading_not(t)
        ):
            return None
        variant = self._with_terms(t)
        # Set after construction: __init__ would normalize the `’` straight again.
        variant.search_terms = IN_WORD_APOSTROPHE_RE.sub("’", t)
        return variant

    def half_space_search(self):
        """This search with each word or phrase that holds a half-space joiner spelled every
        way (half_space_spellings), when the typed search holds one; else None (oxjob #2753).

        build_query runs it instead of the search as typed: its first spelling of each word is
        the typed one with the joiners deleted, which is all the search ran before. Its copies
        keep the joiners (keep_joiners). Not on semantic search, which reads meaning, not tokens.
        """
        t = self.typed_with_joiners
        if not t or self.is_semantic_query:
            return None
        spelled = half_space_spellings(t)
        if spelled is None:
            return None
        return self._copy(search_terms=spelled, keep_joiners=True)

    def formula_split_spelling(self):
        """The terms with each word that mixes letters and digits also read as the phrase of
        its parts (`b12` -> `"b 12"`, `BaFe2S3` -> `"BaFe 2 S 3"`), when the search has one;
        else None (oxjob #365).

        A formula's subscripts and superscripts reach the index as separate words: removing
        `B<sub>12</sub>` from a pretty-printed Crossref deposit ("CO\\n  <sub>2</sub>\\n to"),
        a landing page or the legacy abstracts snapshot left "B 12" and "CO 2", and Physical
        Review's MathML titles read "BaFe 2 S 3" and "Mn 4 N". Live 15 Nov 2026: "co 2" in
        369,848 abstracts and 62,044 titles, "b 12" in 5,452 titles; `b12` found none of
        them (ZD 8030: W1536233415; ZD 3918: W7163200644, W4413341688). The parts are ORed
        in as an adjacent phrase, so the typed word still finds what it did, and a work
        holding the split spelling is found too. Inside a quoted phrase the parts just join
        the phrase. Words with a wildcard, words that start with a digit (`3d`, `5g`) and
        words whose leading letters read as prose before a number (`no2`, `p53`, `n2`; see
        PROSE_BEFORE_NUMBER) keep their form.
        Not under NOT, where ORing two spellings would let the other one through; not on
        semantic, author-name or raw-affiliation searches; never over full text (see
        FULLTEXT_FIELDS), and not at all on a full-text-only search.
        """
        t = self.search_terms.translate(SUBSUP_DIGITS)
        if self._title_abstract_spelling_skipped(t) or t.count('"') % 2 or not any(ch.isdigit() for ch in t):
            return None

        def split(word):
            parts = FORMULA_PART_RE.findall(word)
            # Letters and digits both, nothing else between them (a `.` only inside a number).
            if not 2 <= len(parts) <= MAX_FORMULA_PARTS or "".join(parts) != word:
                return None
            # shortcut: only a word that starts with a letter (`b12`, `co2`, `Mn4N`). Split, a
            # number-first word reads as a unit: "3 d" is 3 days in 288K abstracts, "5 g" is
            # 5 grams, not the 3D or 5G typed. That also skips isotopes ("1 H NMR", "13 C");
            # a rule that tells `1H` from `3d` would be the upgrade.
            if parts[0][0].isdigit() or parts[0].lower() in PROSE_BEFORE_NUMBER:
                return None
            return " ".join(parts)

        changed = False
        out = []
        # Even segments are outside quotes, odd ones inside a quoted phrase.
        for i, segment in enumerate(t.split('"')):
            def repl(m, quoted=i % 2 == 1):
                nonlocal changed
                parts = split(m.group(0))
                if parts is None:
                    return m.group(0)
                changed = True
                return parts if quoted else f'"{parts}"'
            out.append(MIXED_WORD_RE.sub(repl, segment))
        if not changed:
            return None
        variant = self._copy_off_full_text()
        variant.search_terms = '"'.join(out)
        return variant

    def _title_abstract_spelling_skipped(self, t):
        """True when a spelling ORed in over titles and abstracts (formula_split_spelling,
        acronym_spelling) doesn't apply to the terms `t`: not under NOT, where ORing two spellings
        would let the other one through; not on semantic, author-name or raw-affiliation
        searches, nor on a full-text-only search."""
        return (
            not t or self.is_semantic_query or self.is_author_name_query
            or self.primary_field == "authorships.raw_affiliation_strings"
            or self.primary_field in FULLTEXT_FIELDS
            or " NOT " in t or has_leading_not(t)
        )

    def _copy_off_full_text(self, **changes):
        """A copy of this search that reads its titles and abstracts, never full text."""
        return self._copy(
            secondary_field=None if self.secondary_field in FULLTEXT_FIELDS else self.secondary_field,
            tertiary_field=None if self.tertiary_field in FULLTEXT_FIELDS else self.tertiary_field,
            **changes,
        )

    def acronym_spelling(self):
        """This works search with each abbreviation typed in capitals also written with periods
        (`US` -> `U.S.`, `JA` -> `J.A.`), when it has one; else None (oxjob #3640).

        The index keeps an abbreviation's periods inside its token (`U.S.` is indexed `u.s`), so
        `US Army` missed the 6,798 titles that say `U.S. Army`. build_query ORs the dotted
        spelling in. One way only: typed with periods, an abbreviation runs as typed, since its
        plain letters are often another word or abbreviation in a lowercased index (`U.S.` would
        match the pronoun `us`, `D.C.` dendritic cells: 2.7M -> 9.5M works).
        Titles and abstracts, never full text, whose reference lists are full of initials
        (`J.A.`); not on a wildcard search, whose expansion would run twice.
        shortcut: every abbreviation dotted at once, so `US and UK` finds titles written that
        way or `U.S. and U.K.`, not `U.S. and UK`; a variant per abbreviation is the upgrade if
        mixed spellings show up in the misses.
        """
        t = self.search_terms
        # Only the works builders set works_text or alternate_titles (search= sets just the latter).
        if (
            not self.acronyms or not (self.works_text or self.alternate_titles)
            or self._title_abstract_spelling_skipped(t) or self.has_wildcard()
        ):
            return None
        # Operators and stop words typed in capitals (`AND`, `THE`) stay as typed.
        spelled = PLAIN_ACRONYM_RE.sub(
            lambda m: m.group(0) if m.group(0).lower() in STOP_EN else ".".join(m.group(0)) + ".", t
        )
        if spelled == t:
            return None
        return self._copy_off_full_text(search_terms=spelled, acronyms=False)

    def _text_to_elide(self):
        """The search as cleaned query_string text, where elided forms are written in (oxjob #3960). A plain search
        ran as a match query, which reads parentheses, operators and tags as words or punctuation, so they are made
        that."""
        t = self.search_terms
        if self._is_plain():
            t = re.sub(r"\b(?:AND|OR|NOT)\b", lambda m: m.group(0).lower(), re.sub(r"[()&|<>\\]", " ", t))
        return clean_query_string_text(t)

    def elides(self):
        """Do words of this search also find their elided forms (`éducation`, "l'éducation"; oxjob #3960)? Only a
        stemmed works search, in a request filtered to languages that elide, within elided_articles.MAX_FORMS.
        shortcut: not beside a proximity phrase (`~`), as for the other folded spellings."""
        fields = [f for f in (self.primary_field, self.secondary_field, self.tertiary_field) if f]
        if (
            not self.is_works or not elided_articles.languages() or not works_elided_articles()
            or self.is_semantic_query or self.is_author_name_query or any(f not in FOLD_FIELDS for f in fields)
            or all(f in NOT_ELIDED_FIELDS for f in fields)
            or any(c in self.search_terms for c in "*?~") or (self._is_plain() and '"' in self.search_terms)
        ):
            return False
        words = [m.group(0) for m in FOLD_UNIT_RE.finditer(self._text_to_elide()) if '"' not in m.group(0)]
        return 0 < sum(len(elided_articles.forms(w.replace("\\", ""))) for w in words) <= elided_articles.MAX_FORMS

    def with_elided_forms(self, clause, fields):
        """`clause`, which asks for all this plain search's words in `fields`, asking for each word or its elided forms
        (oxjob #3960): `énergie renouvelable` -> `(énergie OR l'énergie OR d'énergie) renouvelable`, as one query_string."""
        text = self.fold_spellings(self._text_to_elide(), ("elided",), fields) if self.elides() else None
        if text is None:
            return clause
        # cross_fields, as in `clause`: the default type wants neighboring words, and the parts of `socio-économique`,
        # all in one field.
        return Q("query_string", query=text, fields=fields, type="cross_fields", default_operator="AND",
                 allow_leading_wildcard=False)

    def _alternate_titles_search(self):
        """The same search over the work's alternate_titles alone, when this works search
        reads its title (oxjob #1610), with the title field's weight; else None.

        build_query ORs it with the search as typed in one dis_max, so a work is found by
        any of its titles and a work matching by both scores as its best title, not twice.
        Only the title side is repeated: abstract and full text run once, so a search's ES
        cost barely moves (alternate_titles holds a few million works). A word in an
        alternate title and the rest in the abstract is not a cross-field match.
        A whole-query `NOT x` is left to _build_as_typed, which negates this whole
        two-title search, so `NOT x` drops a work holding x in any title.
        shortcut: a NOT inside a longer query (`a NOT b`) applies per title: a work whose
        alternate title holds `a` but no `b` is found even if its main title holds `b`.
        """
        alt_field = ALTERNATE_TITLE_FIELDS.get(self.primary_field)
        if (
            not self.alternate_titles or alt_field is None
            or self.is_semantic_query or self.is_author_name_query
            or whole_query_negation_operand(self.search_terms) is not None
        ):
            return None
        return self._copy(
            alternate_titles=False, primary_field=alt_field,
            secondary_field=None, tertiary_field=None, combine_fields=False,
            match_only=self.combine_fields and works_search_shape() == "lean",
        )

    def thai_words_search(self):
        """The same search over the `.thai` sub-fields (dictionary-cut Thai words), when this
        works search holds Thai script and reads a title, abstract or full text; else None (oxjob #2645).

        build_query ORs it with the search as typed in one dis_max, so the typed search finds
        what it did and a Thai word inside a longer run is found too. Every word of the search
        still has to match: a Thai text's sub-field keeps all its tokens (Latin words too), cut
        by the thai tokenizer and filtered like the parent field; an exact door (`.no_stem`)
        reads the `.thai_exact` twin, unstemmed. A whole-query `NOT x` gets no variant here:
        _build_as_typed negates the positive search, which carries the variant itself, so a work
        holding x in either form is dropped.
        shortcut: a NOT inside a longer query (`a NOT b`) is ORed per branch, like alternate
        titles: a work whose Thai run holds b uncut can still match as typed, as it did before
        the variant; the variant adds no work that holds b.
        """
        fields = (self.primary_field, self.secondary_field, self.tertiary_field)
        # Only the works builders set works_text or alternate_titles (search= sets just the
        # latter); other indexes have no `.thai` sub-fields.
        is_works = self.works_text or self.alternate_titles
        if (
            not self.thai_words or not is_works
            or self.is_semantic_query or self.is_author_name_query
            or not THAI_SCRIPT_RE.search(self.search_terms)
            or whole_query_negation_operand(self.search_terms) is not None
            or not any(f in THAI_WORD_FIELDS for f in fields if f)
        ):
            return None
        # The variant reads only the fields that have a `.thai` sub-field, in their order.
        mapped = [THAI_WORD_FIELDS[f] for f in fields if f in THAI_WORD_FIELDS]
        mapped += [None] * (3 - len(mapped))
        variant = self._copy(
            thai_words=False,
            primary_field=mapped[0], secondary_field=mapped[1], tertiary_field=mapped[2],
            combine_fields=self.combine_fields and mapped[1] is not None,
        )
        # Set after construction, like curly_apostrophe_spelling: a typed Thai run is one
        # spelling, so its words must stay together. Unquoted, `การศึกษา` (การ + ศึกษา) matched
        # any title holding both words anywhere: 81,591 on works-v42 vs ~50K titles that
        # contain the run.
        variant.search_terms = quote_thai_runs(self.search_terms)
        return variant

    def entity_name_query(self):
        """A plain name search as typed, ORed (dis_max) with the same search without its small
        words, a full-name match ranked up (core/name_search.py); None for any other search."""
        if not self.entity_names or self.is_boolean_search() or self.has_phrase() or self.has_wildcard():
            return None
        queries = [self._copy(entity_names=False).build_query(skip_citation_boost=True)]
        for name, weight in looser_names(self.search_terms):
            looser = self._copy(entity_names=False, search_terms=name).build_query(skip_citation_boost=True)
            queries.append(looser if weight == 1 else Q("bool", must=[looser], boost=weight))
        names = Q(
            "function_score",
            query=Q("dis_max", queries=queries) if len(queries) > 1 else queries[0],
            functions=[{"filter": full_name_query(self.search_terms), "weight": FULL_NAME_WEIGHT}],
            boost_mode="multiply",
        )
        if not self.other_name_fields:
            return names
        other_name = Q(
            "constant_score",
            filter=other_name_query(self.search_terms, self.other_name_fields),
            boost=ALTERNATE_NAME_SCORE,
        )
        return Q("dis_max", queries=[names, other_name])

    def _title_weight(self):
        """The boost the title field carries in this search's builder: 1.5 on the plain
        (match) path of a three-field search, else 1 (see the match builders)."""
        if self.tertiary_field and not (
            self.is_boolean_search() or self.has_phrase() or self.has_wildcard()
        ):
            return 1.5
        return 1

    def _is_plain(self):
        """Plain words: no Boolean, quotes or wildcard."""
        return not (self.is_boolean_search() or self.has_phrase() or self.has_wildcard())

    def _lean_boost_clauses(self):
        """The optional score boosts of a lean plain search (oxjob #4131): all its words in the title or in the
        abstract, and there as a phrase. They match nothing the search doesn't. Never on full text, where a phrase
        costs the most. Empty for any other search."""
        if (
            not self.lean_boosts or not self.combine_fields or not self.secondary_field or not self.search_terms
            or works_search_shape() != "lean" or self.half_space_search() is not None
        ):
            return []
        typed = self._with_terms(self.words_joined_by_star() or self.search_terms)
        if not typed._is_plain():
            return []
        typed = typed._stop_words_only_search() or typed
        words, title, abstract = typed.search_terms, typed.primary_field, typed.secondary_field
        boosts = [Q("match", **{field: {"query": words, "operator": "and", "boost": boost}})
                  for field, boost in ((title, 3), (abstract, 0.6))]
        if len(words.split()) > 1:
            boosts += [Q("match_phrase", **{field: {"query": words, "boost": boost}})
                       for field, boost in ((title, 3), (abstract, 0.5))]
        return boosts

    def foldable_spellings(self):
        """Which second spellings of this search ("acronym", "curly", "formula", "elided") go inside its one
        query_string instead of into a copy of it (oxjob #4131, WORKS_SEARCH_SPELLINGS=folded); () for none.

        Only a Boolean or quoted search of the stemmed works fields, without a wildcard or proximity. An acronym or
        formula spelling never reads full text, so with full text among the fields it stays a copy. Never beside a NOT,
        where both spellings in one operand would exclude more works than the copies do.

        "elided" (oxjob #3960) goes in whatever that setting says, and beside a NOT too: a word means its forms
        everywhere, so a negated search stays the complement of the positive one."""
        elided = ("elided",) if not self._is_plain() and self.elides() else ()
        fields = [f for f in (self.primary_field, self.secondary_field, self.tertiary_field) if f]
        if (
            not self.is_works or self._is_plain() or any(c in self.search_terms for c in "*?~")
            or re.search(r"\bNOT\b", self.search_terms)
            or any(f not in FOLD_FIELDS for f in fields) or works_search_spellings() != "folded"
        ):
            return elided
        off_full_text = "fulltext" not in fields
        found = {
            "acronym": off_full_text and self.acronym_spelling(),
            "curly": self.curly_apostrophe_spelling(),
            "formula": off_full_text and self.formula_split_spelling(),
        }
        return tuple(kind for kind, spelled in found.items() if spelled) + elided

    def fold_spellings(self, text, kinds, fields=None):
        """`text` (cleaned query_string text) with each word or quoted phrase that has another spelling written
        beside it: `US` -> `(US OR "U.S."^0.5)`, `"CO2 emissions"` -> `("CO2 emissions" OR "CO 2 emissions")`.
        None when it can't be done safely: an escaped word to respell, or a kind no single word or phrase shows.

        Each is spelled on its own, so a work writing one word one way and the next the other is found too.

        fields: the weighted fields `text` will search, when they aren't a Boolean search's own. With NOT_ELIDED_FIELDS
        among them an elided form asks only the others: `(éducation OR display_name:(l'éducation OR d'éducation) OR ...)`."""
        if '\\"' in text or text.count('"') % 2:
            return None
        if fields is None:  # as primary_secondary_tertiary_match_query weighs them
            own = (self.primary_field, self.secondary_field and f"{self.secondary_field}^0.5", self.tertiary_field)
            fields = [f for f in own if f]
        elided_fields = [f for f in fields if f.partition("^")[0] not in NOT_ELIDED_FIELDS]
        if len(elided_fields) == len(fields):
            elided_fields = []  # every field `text` searches: no need to name them
        found, safe = set(), True

        def beside(m):
            nonlocal safe
            unit = m.group(0)
            typed_text = unit.replace("\\", "")
            if m.group(1) or not typed_text or typed_text in _OPERATORS:
                return unit  # `keywords.id:"..."` is the API's own
            typed = self._copy(search_terms=typed_text)
            forms, bases = [], [(typed, "")]
            dotted = typed.acronym_spelling() if "acronym" in kinds else None
            if dotted is not None:
                found.add("acronym")
                bases.append((dotted, f"^{ACRONYM_SPELLING_WEIGHT}"))
                forms.append(_as_one_clause(dotted.search_terms) + bases[1][1])
            for base, weight in bases:
                for kind, spell in (("curly", base.curly_apostrophe_spelling), ("formula", base.formula_split_spelling)):
                    spelled = spell() if kind in kinds else None
                    if spelled is not None:
                        found.add(kind)
                        forms.append(_as_one_clause(spelled.search_terms) + weight)
            safe = safe and (not forms or typed_text == unit)
            if "elided" in kinds and not unit.endswith("\\"):  # a backslash there would escape the space after it
                elided = elided_articles.forms(typed_text)
                if elided:
                    found.add("elided")
                    forms += [
                        f"{name}:({' OR '.join(elided)}){boost and '^' + boost}"
                        for name, _, boost in (f.partition("^") for f in elided_fields)
                    ] or elided
            if not forms:
                return unit
            return f"({unit} OR {' OR '.join(forms)})"

        folded = FOLD_UNIT_RE.sub(beside, text)
        return folded if safe and found == set(kinds) else None

    def build_query(self, skip_citation_boost=False):
        boosts = self._lean_boost_clauses()
        if not boosts:
            return self._build_spellings(skip_citation_boost)
        raw_query = Q("bool", must=[self._build_spellings(True)], should=boosts)
        if skip_citation_boost:
            return raw_query
        return self.citation_boost_query(raw_query, scaling_type=self.citation_scaling)

    def _build_spellings(self, skip_citation_boost):
        """The search as typed, ORed with its other spellings and titles."""
        if not self.search_terms:
            return self.match_all()

        # A Boolean with an operand only `intervals` reads right: each operand is built on
        # its own, with every spelling and title variant, as the OQL executor builds each
        # leaf (oxjob #2860). Read from the typed text so a half-space word keeps its joiner.
        tree = None if self.is_semantic_query else span_boolean_tree(
            self.typed_with_joiners or self.search_terms
        )
        if tree is not None:
            raw_query = span_boolean_query(
                tree, lambda text, under_not: self._copy(
                    search_terms=text, lean_boosts=self.lean_boosts).build_query(skip_citation_boost=True))
            if skip_citation_boost:
                return raw_query
            return self.citation_boost_query(raw_query, scaling_type=self.citation_scaling)

        half_space = self.half_space_search()
        if half_space is not None:
            return half_space.build_query(skip_citation_boost=skip_citation_boost)

        thai = self.thai_words_search()
        if thai is not None:
            typed = self._copy(thai_words=False).build_query(skip_citation_boost=True)
            # dis_max: a work matching as typed and by its Thai words scores once.
            raw_query = Q("dis_max", queries=[typed, thai.build_query(skip_citation_boost=True)])
            if skip_citation_boost:
                return raw_query
            return self.citation_boost_query(raw_query, scaling_type=self.citation_scaling)

        folds = self.foldable_spellings()
        if folds:
            cleaned = clean_query_string_text(self.search_terms)
            elided = tuple(k for k in folds if k == "elided")
            # Not when cleaning cut a word up: `10.1038/nature12373` must not become the formula `nature 12373`.
            if len(FOLD_UNIT_RE.findall(cleaned)) != len(FOLD_UNIT_RE.findall(self.search_terms)):
                folds = elided
            self.folded_text = self.fold_spellings(cleaned, folds) if folds else None
            if self.folded_text is None and folds != elided:
                folds = elided  # the others can't be written into one query: copies
                self.folded_text = self.fold_spellings(cleaned, folds) if folds else None
            if self.folded_text is None:
                folds = ()

        acronyms = None if "acronym" in folds else self.acronym_spelling()
        if acronyms is not None:
            typed = self._copy(acronyms=False).build_query(skip_citation_boost=True)
            dotted = Q("bool", must=[acronyms.build_query(skip_citation_boost=True)], boost=ACRONYM_SPELLING_WEIGHT)
            # dis_max: a work holding both spellings scores as its best one, not twice.
            raw_query = Q("dis_max", queries=[typed, dotted])
            if skip_citation_boost:
                return raw_query
            return self.citation_boost_query(raw_query, scaling_type=self.citation_scaling)

        alt = self._alternate_titles_search()
        if alt is not None:
            alt_query = alt.build_query(skip_citation_boost=True)
            weight = self._title_weight()
            if weight != 1:
                alt_query = Q("bool", must=[alt_query], boost=weight)
            typed = self._copy(alternate_titles=False).build_query(skip_citation_boost=True)
            # dis_max: a work matching by its title and an alternate title scores once.
            raw_query = Q("dis_max", queries=[typed, alt_query])
            if skip_citation_boost:
                return raw_query
            return self.citation_boost_query(raw_query, scaling_type=self.citation_scaling)

        names = self.entity_name_query()
        if names is not None:
            if skip_citation_boost:
                return names
            return self.citation_boost_query(names, scaling_type=self.citation_scaling)

        stop_words_only = self._stop_words_only_search()
        if stop_words_only is not None:
            return stop_words_only.build_query(skip_citation_boost=skip_citation_boost)

        words = self.words_joined_by_star()
        curly = None if "curly" in folds else self.curly_apostrophe_spelling()
        formula = None if "formula" in folds else self.formula_split_spelling()
        if words is None and curly is None and formula is None:
            return self._build_as_typed(skip_citation_boost)
        raw_query = self._build_as_typed(True)
        if words is not None:
            raw_query = raw_query | self._with_terms(words)._build_as_typed(True)
        spellings = [s for s in (curly, formula) if s is not None]
        for s in spellings:  # built as typed, so a Boolean or quoted one gets its elided forms here (oxjob #3960)
            if not s._is_plain() and s.elides():
                s.folded_text = s.fold_spellings(clean_query_string_text(s.search_terms), ("elided",))
        if spellings:
            # dis_max: a work holding both spellings scores as its best one, not twice.
            raw_query = Q("dis_max", queries=[raw_query] + [s._build_as_typed(True) for s in spellings])
        if skip_citation_boost:
            return raw_query
        return self.citation_boost_query(raw_query, scaling_type=self.citation_scaling)

    def _build_as_typed(self, skip_citation_boost):
        # Whole-query negation `NOT <one operand>` (oxjob #857): build the
        # positive query exactly as usual and take its complement. Done here,
        # above every branch, so each door's own builder (single-field, cross-
        # field, exact/no-stem, intervals, raw-affiliation) supplies the
        # positive half — and so the negation never distributes over the
        # OR'd per-field clauses some branches emit. Semantic search has no
        # meaningful complement and keeps treating the words as text.
        negated_operand = (
            None if self.is_semantic_query
            else whole_query_negation_operand(self.search_terms)
        )
        if negated_operand is not None:
            positive = self._with_terms(negated_operand).build_query(skip_citation_boost=True)
            raw_query = complement_query(positive)
            if skip_citation_boost:
                return raw_query
            return self.citation_boost_query(raw_query, scaling_type=self.citation_scaling)

        # Wildcard inside a quoted proximity phrase (`"smart phone*"~3`) — query_string
        # silently drops the wildcard, so build an ES `intervals` query instead (#355).
        if self.has_proximity_wildcard():
            raw_query = self.proximity_wildcard_query()
            if skip_citation_boost:
                return raw_query
            return self.citation_boost_query(raw_query, scaling_type=self.citation_scaling)

        # Wildcard inside a multi-token quoted phrase WITHOUT proximity (`"smart* phone"`)
        # — adjacency; same `intervals` fix, ordered with max_gaps=0 (#355 Goal A).
        if self.has_adjacent_wildcard_phrase():
            raw_query = self.adjacent_wildcard_query()
            if skip_citation_boost:
                return raw_query
            return self.citation_boost_query(raw_query, scaling_type=self.citation_scaling)

        # A single wildcard token the analyzer splits (`e-cigarette*`, `APP/PS1*`) —
        # query_string would run a literal prefix on a term the index never contains
        # (0 hits, silently), so compile it as an adjacency `intervals` query over its
        # sub-tokens: match `e` + prefix `cigarette`, ordered, max_gaps=0 (oxjob #1260).
        if self.has_split_wildcard_token():
            raw_query = self.split_wildcard_token_query()
            if skip_citation_boost:
                return raw_query
            return self.citation_boost_query(raw_query, scaling_type=self.citation_scaling)

        # Binary proximity `"A"~N~"B"` — two separate operands NEAR each other (WoS
        # `NEAR/N`); `match_phrase`+slop can't express it (slop is whole-phrase), so it
        # builds an ES `intervals` query with one sub-interval per operand (#355 Goal B).
        # No wildcard required, but wildcards in either operand compose fine.
        if self.has_binary_proximity():
            raw_query = self.binary_proximity_query()
            if skip_citation_boost:
                return raw_query
            return self.citation_boost_query(raw_query, scaling_type=self.citation_scaling)

        # K-ary list proximity `"A"~N~"B"~"C"[...]` — the binary path generalized to K
        # operands NEAR each other in one window (oxjob #514, OQL `within N (a, b, c)`).
        # Reached only from the OQL list surface; the OXURL `~` surface tops out at binary.
        if self.has_list_proximity():
            raw_query = self.list_proximity_query()
            if skip_citation_boost:
                return raw_query
            return self.citation_boost_query(raw_query, scaling_type=self.citation_scaling)

        spelled = None
        if self.primary_field == "authorships.raw_affiliation_strings":
            # `UMR 5635` also finds `U.M.R. 5635` and `UMR5635` (oxjob #3396)
            spelled = affiliation_spellings(separate_and_pair_quotes(self.search_terms))
        if (
            self.primary_field == "authorships.raw_affiliation_strings"
            and (spelled or len(self.search_terms.strip()) > 3)
        ):
            raw_query = self.query_string_query(spelled)
        elif self.is_author_name_query:
            raw_query = self.author_name_query()
        elif self.primary_field and self.secondary_field and self.tertiary_field:
            raw_query = self.primary_secondary_tertiary_match_query()
        elif self.primary_field and self.secondary_field:
            raw_query = self.primary_secondary_match_query()
        elif self.is_semantic_query:
            raw_query = self.semantic_query()
            if skip_citation_boost:
                return raw_query
            return self.citation_boost_query(raw_query, scaling_type="log")
        else:
            raw_query = self.primary_match_query()

        if skip_citation_boost:
            return raw_query
        return self.citation_boost_query(raw_query, scaling_type=self.citation_scaling)

    @staticmethod
    def match_all():
        return Q("match_all")

    def query_string_query(self, spelled=None):
        """Raw affiliation strings: query_string on the cleaned text (`spelled`: the same
        text with every word's other spellings), or the pasted string as a phrase
        (analyzed, so it needs no cleaning)."""
        return Q(
            "query_string",
            query=clean_query_string_text(spelled or self.search_terms),
            default_operator="AND",
            default_field=self.primary_field,
            allow_leading_wildcard=False,
        ) | Q(
            "match_phrase",
            **{self.primary_field: {"query": self.search_terms, "boost": 2}},
        )

    def has_proximity_wildcard(self):
        """True for a single quoted proximity phrase containing a wildcard.

        e.g. `"smart phone*"~3` — the one shape where proximity and a wildcard compose.
        Plain proximity (`"smart phone"~3`) and plain wildcards stay on their existing
        paths; only the combination needs the `intervals` query (oxjob #355).
        """
        return _is_proximity_wildcard(self.search_terms.strip())

    def has_adjacent_wildcard_phrase(self):
        """True for a single MULTI-token quoted phrase (no `~N`) containing a wildcard.

        e.g. `"smart* phone"` — adjacency: the tokens must appear in order with no gap
        between them, one of them a wildcard. It's the `ordered=true, max_gaps=0` sibling
        of the proximity case; query_string would silently drop the wildcard, so it also
        routes to an `intervals` query (oxjob #355, Goal A). A single quoted wildcard
        token (`"studies*"`) is NOT this path — #364 runs it unquoted on the no-stem
        field — so require >=2 tokens.
        """
        return _is_adjacent_wildcard_phrase(self.search_terms.strip())

    def has_split_wildcard_token(self):
        """True for ONE bare wildcard token that the analyzer splits (oxjob #1260).

        e.g. `e-cigarette*`, `x-ray*`, `t-cell*`, `APP/PS1*` — a single token (no
        whitespace, no quotes; a singleton-quoted `"e-cigarette*"` is unwrapped upstream
        by strip_singleton_wildcard_quotes) whose analyzer sub-tokens number 2+. Left on
        query_string are: an atomic token (`smart*`), and multi-token searches (the
        quoted phrase shapes have their own intervals routes above; an unquoted
        multi-word search with a wildcard keeps its current path).
        """
        return _is_split_wildcard_token(self.search_terms.strip())

    def split_wildcard_token_query(self):
        """Build an `intervals` adjacency query for one analyzer-split wildcard token.

        `e-cigarette*` -> all_of(ordered, max_gaps=0)[match `e`, prefix `cigarette`] —
        byte-identical to what the already-working `"e cigarette*"` phrase compiles to
        (live works-v34: both 10,850 hits), so the user never has to pre-split the hyphen.
        """
        return self._intervals_over_fields(self._interval_rule(self.search_terms.strip()))

    def has_binary_proximity(self):
        """True for binary proximity `"A"~N~"B"` (oxjob #355 Goal B).

        Two separate quoted operands joined by a slop, either of which may be a
        multi-word phrase (`"machine learning"~5~"neural network"`). Unlike the other
        intervals shapes this does NOT require a wildcard — it's a capability
        `match_phrase`+slop lacks entirely (slop loosens gaps within ONE phrase; it
        can't keep two phrases intact and search for them near each other).
        """
        return _is_binary_proximity(self.search_terms.strip())

    @staticmethod
    def _interval_rule(word):
        """Map one phrase token to an ES `intervals` rule.

        Trailing `*` -> `prefix` (cheap, anchored). Any other wildcard (mid-word `?`,
        embedded `*`) -> `wildcard`. A plain token -> `match` (so it's analyzed/stemmed
        consistently with the field). Shapes are pre-validated by validate_wildcards().

        A token the analyzer splits (`e-cigarette*`, `state-of-the-art`) becomes a nested
        ordered, gap-0 `all_of` of one rule per sub-token (oxjob #1260): `prefix`/
        `wildcard` rules are never analyzed, so a literal `e-cigarette` prefix matches
        nothing; and a bare `match` on a multi-term text is unordered with unlimited
        gaps by default, so even the plain-token case needs the explicit adjacency.
        """
        parts = analyzer_subtokens(word)
        if len(parts) > 1:
            return {
                "all_of": {
                    "ordered": True,
                    "max_gaps": 0,
                    "intervals": [SearchOpenAlex._interval_rule(p) for p in parts],
                }
            }
        lower = word.lower()
        if word.endswith("*") and word.count("*") == 1 and "?" not in word:
            return {"prefix": {"prefix": lower[:-1]}}
        if "*" in word or "?" in word:
            return {"wildcard": {"pattern": lower}}
        return {"match": {"query": word}}

    def _intervals_over_fields(self, rule):
        """OR one `intervals` rule across primary (+secondary/+tertiary) fields.

        Mirrors the boost weights of the match-path branches. Shared by every
        intervals entry point (proximity, adjacency, binary proximity — oxjob #355).
        """
        fields = [(self.primary_field, None)]
        if self.secondary_field:
            fields.append((self.secondary_field, 0.10))
        if self.tertiary_field:
            fields.append((self.tertiary_field, 0.05))

        query = None
        for field, boost in fields:
            body = dict(rule)
            if boost is not None:
                body["boost"] = boost
            clause = Q("intervals", **{field: body})
            query = clause if query is None else (query | clause)
        return query

    def _intervals_query(self, phrase, ordered, max_gaps):
        """Build an ES `intervals` query for a single quoted wildcard phrase (#355).

        Each token becomes a match/prefix/wildcard rule; they are combined with
        `all_of` under the given `ordered`/`max_gaps`. Shared by the proximity
        (`"…"~N`, ordered=false) and adjacency (`"smart* phone"`,
        ordered=true/max_gaps=0) entry points.
        """
        rules = [self._interval_rule(w) for w in phrase.split()]
        rule = {"all_of": {"ordered": ordered, "max_gaps": max_gaps, "intervals": rules}}
        return self._intervals_over_fields(rule)

    def _operand_rule(self, phrase):
        """One binary-proximity operand -> an `intervals` rule (oxjob #355 Goal B).

        A single-word operand is just its match/prefix/wildcard rule; a multi-word
        operand (`"machine learning"`) becomes an ordered, gap-0 adjacency
        sub-interval so the phrase stays intact as a unit before the two operands are
        combined NEAR each other.
        """
        words = phrase.split()
        if len(words) == 1:
            return self._interval_rule(words[0])
        return {
            "all_of": {
                "ordered": True,
                "max_gaps": 0,
                "intervals": [self._interval_rule(w) for w in words],
            }
        }

    def proximity_wildcard_query(self):
        """Build an `intervals` query for `"phrase with wildcard*"~N` (oxjob #355).

        `ordered=false` + `max_gaps=N` reproduces OQL "within N words" (= WoS `W/n`,
        unordered NEAR); the spike pinned max_gaps==slop with no off-by-one.
        """
        m = PROXIMITY_PHRASE_RE.match(self.search_terms.strip())
        phrase, slop = m.group(1), int(m.group(2))
        return self._intervals_query(phrase, ordered=False, max_gaps=slop)

    def adjacent_wildcard_query(self):
        """Build an `intervals` query for `"smart* phone"` adjacency (oxjob #355 Goal A).

        `ordered=true` + `max_gaps=0` reproduces a quoted (exact/no-stem) phrase whose
        tokens are adjacent in order, one of them a wildcard — the no-`~N` analogue of a
        proximity phrase. Verified live on works-v33 (`"smart* phone"` = 4,986 hits vs
        plain `"smart phone"` = 4,975).
        """
        m = ADJACENT_PHRASE_RE.match(self.search_terms.strip())
        return self._intervals_query(m.group(1), ordered=True, max_gaps=0)

    def binary_proximity_query(self):
        """Build an `intervals` query for `"A"~N~"B"` binary proximity (#355 Goal B).

        Each operand is its own (possibly multi-word, adjacent) sub-interval; the two
        are combined `ordered=false` + `max_gaps=N` — unordered NEAR, matching OQL
        "within N words of" (= WoS `NEAR/N`) and consistent with the single-phrase
        proximity path's max_gaps==slop mapping (oxjob #355, pinned live on works-v33).
        """
        m = BINARY_PROXIMITY_RE.match(self.search_terms.strip())
        left, slop, right = m.group(1), int(m.group(2)), m.group(3)
        rule = {
            "all_of": {
                "ordered": False,
                "max_gaps": slop,
                "intervals": [self._operand_rule(left), self._operand_rule(right)],
            }
        }
        return self._intervals_over_fields(rule)

    def has_list_proximity(self):
        """True for K-ary list proximity `"A"~N~"B"~"C"[...]` (3+ operands, oxjob #514).

        The OQL `within N (a, b, c)` surface generalizes binary NEAR to any number of
        operands sharing one window. Binary (2 operands) stays on `has_binary_proximity`
        so the OXURL `~` execution path is untouched; this only fires for 3+ operands,
        which only the OQL list surface can produce.
        """
        return _is_list_proximity(self.search_terms.strip())

    def list_proximity_query(self):
        """Build an `intervals` query for K-ary list proximity (oxjob #514).

        Each operand is its own (possibly multi-word, adjacent) sub-interval; all K are
        combined `ordered=false` + `max_gaps=N` — the same shape as `binary_proximity_query`
        with the operand list extended from 2 to K. The slop `N` is the single window the
        operands share. The `~`-string is the canonical value; the column carries
        stem-vs-exact (set by the OQL parser), so execution doesn't branch on stemming.
        """
        terms = self.search_terms.strip()
        slop = int(re.search(r'"~(\d+)~"', terms).group(1))
        operands = re.findall(r'"([^"]*)"', terms)
        rule = {
            "all_of": {
                "ordered": False,
                "max_gaps": slop,
                "intervals": [self._operand_rule(op) for op in operands],
            }
        }
        return self._intervals_over_fields(rule)

    def primary_match_query(self):
        """Searches with 'and' and phrase queries, with phrase boosted by 2."""
        if self.is_boolean_search() or self.has_phrase() or self.has_wildcard():
            self.clean_search_terms()
            return self._query_string(
                default_field=self.primary_field,
            )
        else:
            match = self.with_elided_forms(Q(
                "match",
                **{self.primary_field: {"query": self.search_terms, "operator": "and"}},
            ), [self.primary_field])
            if self.match_only:
                return match
            # A text holding the phrase holds every word, so the phrase finds nothing the
            # words don't: it only adds to the score (oxjob #4131). As a `should` beside the
            # required words, Elasticsearch checks it only on works it already found.
            phrase = Q(
                "match_phrase",
                **{self.primary_field: {"query": self.search_terms, "boost": 2}},
            )
            return Q("bool", must=[match], should=[phrase])

    def primary_secondary_match_query(self):
        """Searches primary and secondary fields."""
        if self.is_boolean_search() or self.has_phrase() or self.has_wildcard():
            self.clean_search_terms()
            if self.combine_fields:
                # One query_string over both fields: ES expands each Boolean operand
                # (term or phrase) into a disjunction across the fields, so a Boolean
                # whose halves split across title↔abstract still matches. Preserves the
                # full query_string parser (phrases, wildcards, leading-wildcard disallow).
                # The `^0.1` keeps the secondary field's original 0.10 boost weight.
                return self._query_string(
                    fields=[self.primary_field, f"{self.secondary_field}^0.1"],
                )
            return self._query_string(
                default_field=self.primary_field,
            ) | self._query_string(
                default_field=self.secondary_field,
                boost=0.10,
            )
        else:
            fields = [self.primary_field, f"{self.secondary_field}^0.1"]
            cross_fields = self.with_elided_forms(Q(
                "multi_match",
                query=self.search_terms,
                fields=fields,
                type="cross_fields",
                operator="and",
            ), fields)
            if self.combine_fields and works_search_shape() == "lean":
                # every same-field clause below matches a subset of this one (oxjob #4131);
                # their score comes from _lean_boost_clauses
                return cross_fields
            same_field = (
                Q(
                    "match",
                    **{
                        self.primary_field: {
                            "query": self.search_terms,
                            "operator": "and",
                            "boost": 1,
                        }
                    },
                )
                | Q(
                    "match_phrase",
                    **{self.primary_field: {"query": self.search_terms, "boost": 2}},
                )
                | Q(
                    "match",
                    **{
                        self.secondary_field: {
                            "query": self.search_terms,
                            "operator": "and",
                            "boost": 0.10,
                        }
                    },
                )
                | Q(
                    "match_phrase",
                    **{
                        self.secondary_field: {
                            "query": self.search_terms,
                            "boost": 0.15,
                        }
                    },
                )
            )
            if self.combine_fields:
                # Plain (non-boolean) multi-word cross-field: ADD a clause that lets each
                # word appear *somewhere* across primary∪secondary (not both in one
                # field). `cross_fields`+`operator=and` analyzes the input (so special-char
                # literals like `c++` are safe — unlike query_string, which the plain path
                # must not use). It's OR'd ON TOP of the same-field clauses, so same-field
                # docs keep their ranking and cross-field-only matches join the tail; recall
                # then == boolean == two-filter (oxjob #399). same_field ⊆ cross_fields, so
                # the union's recall is exactly the cross-field count.
                same_field = same_field | cross_fields
            return same_field

    def primary_secondary_tertiary_match_query(self):
        """Searches primary, secondary, tertiary fields."""
        if self.tertiary_field == "display_name_acronyms":
            tertiary_match_boost = 2
            tertiary_phrase_boost = 2
        else:
            tertiary_match_boost = 0.05
            tertiary_phrase_boost = 0.1

        if self.is_boolean_search() or self.has_phrase() or self.has_wildcard():
            self.clean_search_terms()
            if self.combine_fields:
                # One query_string over all three fields: ES expands each Boolean
                # operand (term or phrase) into a disjunction across the fields, so a
                # Boolean whose halves split across title↔abstract↔fulltext still
                # matches (cross-field). Mirrors #191.7's 2-field boolean fix and the
                # plain-path cross_fields shape below so `a b` == `a AND b` ==
                # two-filter on default.search/fulltext.search (oxjob #399). Per-field
                # `^` boosts keep the original secondary/tertiary weights.
                return self._query_string(
                    fields=[
                        self.primary_field,
                        f"{self.secondary_field}^0.5",
                        f"{self.tertiary_field}^{tertiary_match_boost}",
                    ],
                )
            return (
                self._query_string(
                    default_field=self.primary_field,
                )
                | self._query_string(
                    default_field=self.secondary_field,
                    boost=0.5,
                )
                | self._query_string(
                    default_field=self.tertiary_field,
                    boost=tertiary_match_boost,
                )
            )
        else:
            fields = [
                f"{self.primary_field}^1.5",
                f"{self.secondary_field}^0.3",
                f"{self.tertiary_field}^{tertiary_match_boost}",
            ]
            cross_fields = self.with_elided_forms(Q(
                "multi_match",
                query=self.search_terms,
                fields=fields,
                type="cross_fields",
                operator="and",
            ), fields)
            if self.combine_fields and works_search_shape() == "lean":
                # every same-field clause below matches a subset of this one (oxjob #4131);
                # their score comes from _lean_boost_clauses
                return cross_fields
            same_field = (
                Q(
                    "match",
                    **{
                        self.primary_field: {
                            "query": self.search_terms,
                            "operator": "and",
                            "boost": 1.5,
                        }
                    },
                )
                | Q(
                    "match_phrase",
                    **{self.primary_field: {"query": self.search_terms, "boost": 3}},
                )
                | Q(
                    "match",
                    **{
                        self.secondary_field: {
                            "query": self.search_terms,
                            "operator": "and",
                            "boost": 0.3,
                        }
                    },
                )
                | Q(
                    "match_phrase",
                    **{
                        self.secondary_field: {
                            "query": self.search_terms,
                            "boost": 0.5,
                        }
                    },
                )
                | Q(
                    "match",
                    **{
                        self.tertiary_field: {
                            "query": self.search_terms,
                            "operator": "and",
                            "boost": tertiary_match_boost,
                        }
                    },
                )
                | Q(
                    "match_phrase",
                    **{
                        self.tertiary_field: {
                            "query": self.search_terms,
                            "boost": tertiary_phrase_boost,
                        }
                    },
                )
            )
            if self.combine_fields:
                # Plain (non-boolean) multi-word cross-field across all three fields: ADD
                # a clause letting each word appear *somewhere* in title∪abstract∪fulltext.
                # `cross_fields`+`operator=and` (analyzed, special-char-safe) is OR'd ON TOP
                # of the same-field clauses, so same-field docs keep their ranking and
                # cross-field-only matches join the tail; recall == boolean == two-filter
                # (oxjob #399). same_field ⊆ cross_fields, so the union's recall is exactly
                # the cross-field count.
                same_field = same_field | cross_fields
            return same_field

    def author_name_query(self):
        """Search display_name and display_name.folded in order to ignore diacritics."""
        fields = [self.primary_field, self.primary_field + ".folded"]

        if self.secondary_field:
            fields.extend([self.secondary_field, self.secondary_field + ".folded"])

        # A wildcard runs on the unstemmed names as typed (oxjob #2606); multi_match
        # would analyze the `*` away.
        if _has_wildcard_char(self.search_terms):
            self.clean_search_terms()
            return self._query_string(fields=fields)

        typed = self._author_name_match(self.search_terms, fields)
        if not self._is_plain():
            return typed
        # oxjob #4051: `Montine TJ` also finds the profiles that hold `T. J. Montine`, and `Carlos L. Arteaga, MD`
        # the name without the degree. Initials must stand beside the surname: as loose words, `L`, `J` and
        # `Costa` are spread over the names of João A. C. Lima. dis_max: a profile scores by its best spelling.
        name, spellings = author_name_spellings(self.search_terms)
        queries = [typed]
        if name != " ".join(self.search_terms.split()):
            queries.append(self._author_name_match(name, fields))
        queries += [self._author_name_match(spelling, fields, whole=True) for spelling in spellings]
        return Q("dis_max", queries=queries) if len(queries) > 1 else typed

    @staticmethod
    def _author_name_match(name, fields, whole=False):
        """Every word of the name in one of the fields, higher where they stand together; `whole`: only there."""
        words = Q("multi_match", query=name, fields=fields, operator="and", type="most_fields")
        phrase = Q("multi_match", query=name, fields=fields, type="phrase", boost=2)
        return Q("bool", must=[phrase], should=[words]) if whole else words | phrase

    def semantic_query(self):
        query_vector = get_vector(self.search_terms)
        knn_query = KNNQuery("vector_embedding", query_vector, 100, similarity=0.5)
        return knn_query

    @staticmethod
    def citation_boost_query(query, scaling_type="sqrt"):
        """Uses cited_by_count to boost query results with a conditional script.
        Scaling: 'sqrt' (square root; non-works entities), 'sat' (saturation; works since
        oxjob #1521, switchable by CITATION_SCALING), 'log' (semantic search).
        """
        if scaling_type == "sqrt":
            # containsKey: link-types and author-types have no cited_by_count in their index, and reading an
            # unmapped field throws, a 500 on every search there (oxjob #2481).
            script_source = """
            if (!doc.containsKey('cited_by_count') || doc['cited_by_count'].size() == 0 || doc['cited_by_count'].value == 0) {
                return 0.5;
            } else {
                return 1 + Math.sqrt(doc['cited_by_count'].value);
            }
            """
        elif scaling_type == "sat":
            # Saturation (oxjob #1258 lever 1, shipped by #1521): 1 + max * c / (c + pivot).
            # A 5,000-citation paper gets ~1.5x instead of sqrt's ~72x. Same constants as
            # the semantic search's citation prior (core/vector_index.py).
            script_source = (
                "double c = doc['cited_by_count'].size() == 0 ? 0 : doc['cited_by_count'].value; "
                f"return 1 + {float(getattr(settings, 'CITATION_MAX_BOOST', 0.5))} * c / (c + {float(getattr(settings, 'CITATION_PIVOT', 100))});"
            )
        elif scaling_type == "log":
            script_source = """
            if (doc['cited_by_count'].size() == 0 || doc['cited_by_count'].value <= 1) {
                return 0.5;
            } else {
                return 1 + Math.log(doc['cited_by_count'].value);
            }
            """
        else:
            raise ValueError("Invalid scaling_type. Choose 'sqrt', 'sat' or 'log'.")

        return Q(
            "function_score",
            functions=[{"script_score": {"script": {"source": script_source}}}],
            query=query,
            boost_mode="multiply",
        )

    def has_phrase(self):
        # search term contains two or more quotes
        return self.search_terms.count('"') >= 2

    def is_boolean_search(self):
        return is_boolean_text(self.search_terms)

    def has_wildcard(self):
        """Detect intentional wildcard/fuzzy patterns in search terms.

        Matches (with minimum 3-character prefix to prevent expensive expansions):
        - * after 3+ word characters: machin*, chem*stry (but NOT a*, th*)
        - * before 3+ word characters: *machine (blocked by ES, but detected)
        - ? (or ??) between two word characters only: wom?n, wo??n (avoids 'therapy?'
          false positive; wildcard_chars_as_punctuation already dropped a title's `?`)
        - ~ after 3+ word characters: term~2, machine~1 (but NOT a~2)
        - ~ after closing quote: "phrase"~5 (proximity search)

        On the no-stem (exact) path, `?` detection is broader (#570): any `?`
        preceded by a word character, which adds trailing `?` (`psoriati?`) and
        adjacent `??` (`wo??n`) — shapes the narrow `\\w\\?\\w` rule misses, which
        then silently degrade to a plain match with the `?` analyzed away (live:
        `wo??n` = 12,408 = the token search `wo n`, vs ~5.8M as a wildcard). The
        narrow rule exists so a pasted natural question ("…therapy?") on a stemmed
        or non-works search isn't misread as a wildcard; on `.search.exact` a
        wildcard is the sanctioned reason to be there (#364), and the quoted
        multi-word intervals paths (#355) already honor any `?`, so this aligns
        the single-token path with them.
        """
        if re.search(r'\w{3,}\*|\*\w{3,}|\w\?+\w|\w{3,}~|"~', self.search_terms):
            return True
        return self._is_no_stem() and bool(re.search(r"\w\?", self.search_terms))

    def _is_no_stem(self):
        """True when this search targets the works no-stem (exact) subfields."""
        return any(
            f.endswith(".no_stem")
            for f in (self.primary_field, self.secondary_field, self.tertiary_field)
            if f
        )

    def clean_search_terms(self):
        # Only the query_string branches call this method, so the analyzed plain branch
        # and the #355 intervals builders are untouched by construction (oxjob #633).
        self.search_terms = clean_query_string_text(self.search_terms)


def full_search_query(index_name, search_terms, skip_citation_boost=False):
    # oxjob #2753: SearchOpenAlex gets the joiners (it spells a half-space word); every raw read
    # here (SPAN, the funder-search query_string) gets the text without them, as before.
    typed = normalize_search_input(search_terms, keep_joiners=True)
    search_terms = delete_joiners(typed)
    if index_name.lower().startswith("authors"):
        search_oa = SearchOpenAlex(
            search_terms=typed,
            secondary_field="display_name_alternatives",
            is_author_name_query=True,
        )
    elif index_name.lower().startswith("concepts"):
        search_oa = SearchOpenAlex(
            search_terms=typed, secondary_field="description"
        )
    elif index_name.lower().startswith("funders"):
        search_oa = SearchOpenAlex(
            search_terms=typed,
            entity_names=True,
            other_name_fields=alternate_name_fields(index_name),
            secondary_field="alternate_titles",
            tertiary_field="description",
        )
    elif index_name.lower().startswith("clinical-trials"):
        # titles, acronym, registry numbers, conditions, interventions, outcomes (oxjob #3262); no citation boost,
        # as for awards
        from clinical_trials.search import trial_search_query
        return trial_search_query(typed)
    elif index_name.lower().startswith("awards"):
        search_oa = SearchOpenAlex(
            search_terms=typed,
            primary_field="display_name",
            secondary_field="description",
        )
        # Skip citation boost for awards since it doesn't have cited_by_count
        return search_oa.primary_secondary_match_query()
    elif index_name.lower().startswith("institutions"):
        search_oa = SearchOpenAlex(
            search_terms=typed,
            entity_names=True,
            other_name_fields=alternate_name_fields(index_name),
            secondary_field="display_name_alternatives",
            tertiary_field="display_name_acronyms",
        )
    elif index_name.lower().startswith("keywords"):
        # A keyword's display_name_alternatives are its synonyms, so
        # "antibacterial resistance" finds the keyword whose alternatives hold it
        # (oxjob #1464). One secondary field, like publishers below (topics adds a
        # tertiary); a name match still outranks an alternative-only match.
        search_oa = SearchOpenAlex(
            search_terms=typed,
            secondary_field="display_name_alternatives",
        )
    elif index_name.lower().startswith("publishers"):
        search_oa = SearchOpenAlex(
            search_terms=typed,
            entity_names=True,
            other_name_fields=alternate_name_fields(index_name),
            secondary_field="alternate_titles",
        )
    elif index_name.lower().startswith("topics"):
        search_oa = SearchOpenAlex(
            search_terms=typed,
            secondary_field="description",
            tertiary_field="keywords.display_name",
        )
    elif index_name.lower().startswith("sources"):
        search_oa = SearchOpenAlex(
            search_terms=typed,
            entity_names=True,
            other_name_fields=alternate_name_fields(index_name),
            secondary_field="alternate_titles",
            tertiary_field="abbreviated_title",
        )
    elif index_name.lower().startswith("works"):
        # Check if this is a span query for fulltext
        has_span = search_terms.upper().startswith('SPAN(')

        if has_span:
            # Parse and build span query for fulltext field
            import re
            match = re.match(r'SPAN\s*\(\s*"([^"]+)"\s*,\s*"([^"]+)"\s*,\s*(\d+)\s*\)', search_terms, re.IGNORECASE)
            if match:
                phrase1, phrase2, distance = match.groups()
                distance = int(distance)

                def build_span_clause(text):
                    words = text.split()
                    if len(words) == 1:
                        return {"span_term": {"fulltext": words[0].lower()}}
                    else:
                        return {
                            "span_near": {
                                "clauses": [{"span_term": {"fulltext": word.lower()}} for word in words],
                                "slop": 0,
                                "in_order": True
                            }
                        }

                return Q(
                    "span_near",
                    clauses=[
                        build_span_clause(phrase1),
                        build_span_clause(phrase2)
                    ],
                    slop=distance,
                    in_order=True
                )

        search_oa = SearchOpenAlex(
            search_terms=typed,
            secondary_field="abstract",
            tertiary_field="fulltext",
            combine_fields=True,  # cross-field: a b == a AND b == two-filter (#399)
            citation_scaling=works_citation_scaling(),
            alternate_titles=True,  # oxjob #1610
        )
    elif index_name.lower().startswith("locations"):
        # Locations (oxjob #850): docs carry `title` (keyword) + an analyzed
        # `title.text` subfield (since locations-v3) — no display_name, no
        # cited_by_count. Primary-only match, no citation boost. Before this
        # branch, locations fell into the generic else and searched the
        # nonexistent display_name — search= was a silent count-0 no-op.
        search_oa = SearchOpenAlex(
            search_terms=typed,
            primary_field="title.text",
        )
        return search_oa.primary_match_query()
    elif index_name.lower().startswith("funder-search"):
        # Support wildcards, proximity search, and span queries for funder-search
        # Proximity: "term1 term2"~5 finds terms within 5 words
        # Wildcards: fund* support*
        # Span: SPAN("phrase1", "term2", 10) finds phrase1 within 10 words of term2

        has_proximity = '~' in search_terms and '"' in search_terms
        has_wildcard = '*' in search_terms or '?' in search_terms
        has_span = search_terms.upper().startswith('SPAN(')

        if has_span:
            # Parse span query: SPAN("phrase1", "term2", distance)
            import re
            match = re.match(r'SPAN\s*\(\s*"([^"]+)"\s*,\s*"([^"]+)"\s*,\s*(\d+)\s*\)', search_terms, re.IGNORECASE)
            if match:
                phrase1, phrase2, distance = match.groups()
                distance = int(distance)

                # Helper function to build span clause for a phrase or term
                def build_span_clause(text):
                    words = text.split()
                    if len(words) == 1:
                        # Single term
                        return {"span_term": {"html": words[0].lower()}}
                    else:
                        # Multiple words - use span_near for the phrase
                        return {
                            "span_near": {
                                "clauses": [{"span_term": {"html": word.lower()}} for word in words],
                                "slop": 0,
                                "in_order": True
                            }
                        }

                # Build span near query
                return Q(
                    "span_near",
                    clauses=[
                        build_span_clause(phrase1),
                        build_span_clause(phrase2)
                    ],
                    slop=distance,
                    in_order=True
                )

        if has_proximity or has_wildcard:
            # Use query_string for advanced query support
            return Q(
                "query_string",
                query=clean_query_string_text(search_terms),
                default_field="html",
                default_operator="AND",
            )
        else:
            search_oa = SearchOpenAlex(
                search_terms=typed,
                primary_field="html",
            )
            # Skip citation boost for funder-search since it doesn't have cited_by_count
            return search_oa.primary_match_query()
    else:
        search_oa = SearchOpenAlex(search_terms=typed)
    search_query = search_oa.build_query(skip_citation_boost=skip_citation_boost)
    return search_query


def full_search_query_exact(search_terms, skip_citation_boost=False):
    """Full search query for works using no_stem fields (no stemming)."""
    search_oa = SearchOpenAlex(
        search_terms=search_terms,
        primary_field="display_name.no_stem",
        secondary_field="abstract.no_stem",
        tertiary_field="fulltext.no_stem",
        combine_fields=True,  # cross-field: a b == a AND b == two-filter (#399)
        citation_scaling=works_citation_scaling(),
        alternate_titles=True,  # oxjob #1610
    )
    return search_oa.build_query(skip_citation_boost=skip_citation_boost)


def works_citation_scaling():
    """The citation boost every works search uses: "sat" (oxjob #1521) unless the
    CITATION_SCALING env var says "sqrt" (the one-minute revert)."""
    return "sqrt" if getattr(settings, "CITATION_SCALING", "sat") == "sqrt" else "sat"


def works_keyword_search_query(search_terms, search_type="default", with_fulltext=False,
                               skip_citation_boost=False):
    """Title + abstract (+ fulltext) + keywords, oxjob #1521: the text rule ORed with
    its keyword version (core/keyword_search.py), plus the keyword bonus, then the
    works citation boost. with_fulltext=False is `title_abstract_keywords.search`;
    True is the top-level `search=` / `default.search`."""
    from core.keyword_search import keyword_search_query

    def build_base(terms):
        if with_fulltext:
            return (
                full_search_query_exact(terms, skip_citation_boost=True)
                if search_type == "exact"
                else full_search_query("works", terms, skip_citation_boost=True)
            )
        return scoped_search_query(terms, "title_and_abstract", search_type, skip_citation_boost=True)

    return keyword_search_query(
        search_terms, build_base(search_terms), search_type=search_type, with_fulltext=with_fulltext,
        skip_citation_boost=skip_citation_boost, build_base=build_base,
    )


def scoped_search_query(search_terms, scope, search_type, skip_citation_boost=False):
    """Build a search query scoped to specific fields.

    scope: "title", "title_and_abstract" or "title_abstract_keywords" (oxjob #1521)
    search_type: "default" (stemmed) or "exact" (no stemming)
    """
    is_exact = search_type == "exact"

    if scope == "title_abstract_keywords":
        return works_keyword_search_query(
            search_terms, search_type, with_fulltext=False, skip_citation_boost=skip_citation_boost,
        )
    if scope == "title":
        field = "display_name.no_stem" if is_exact else "display_name"
        search_oa = SearchOpenAlex(
            search_terms=search_terms,
            primary_field=field,
            citation_scaling=works_citation_scaling(),
            works_text=True,
            alternate_titles=True,  # oxjob #1610
        )
    elif scope == "title_and_abstract":
        primary = "display_name.no_stem" if is_exact else "display_name"
        secondary = "abstract.no_stem" if is_exact else "abstract"
        search_oa = SearchOpenAlex(
            search_terms=search_terms,
            primary_field=primary,
            secondary_field=secondary,
            # Cross-field so search.title_and_abstract= agrees with the
            # title_and_abstract.search filter (#191.7 boolean + #399 plain).
            combine_fields=True,
            citation_scaling=works_citation_scaling(),
            works_text=True,
            alternate_titles=True,  # oxjob #1610
        )
    else:
        raise ValueError(f"Unknown search scope: {scope}")

    return search_oa.build_query(skip_citation_boost=skip_citation_boost)


def check_is_search_query(filter_params, search):
    search_keys = [
        "abstract.search",
        "abstract.search.exact",
        "default.search",
        "default.search.exact",
        "display_name.search",
        "display_name.search.exact",
        "fulltext.search",
        "fulltext.search.exact",
        "keyword.search",
        "raw_affiliation_strings.search",
        "raw_affiliation_strings.search.exact",
        "raw_author_name.search",
        "semantic.search",
        "text.search",
        "title.search",
        "title.search.exact",
        "title_and_abstract.search",
        "title_and_abstract.search.exact",
        "title_abstract_keywords.search",
        "title_abstract_keywords.search.exact",
    ]

    if search and search != '""':
        return True

    if filter_params:
        for filter in filter_params:
            for key in search_keys:
                if filter.get(key, "") != "":
                    return True

    return False


def get_vector(text):
    """
    Use the minilm-l12-v2 model to get embeddings.
    """
    url = f"{ES_URL_WALDEN}/_ml/trained_models/sentence-transformers__all-minilm-l12-v2/_infer"
    data = {"docs": [{"text_field": text}]}
    response = requests.post(url, json=data)
    result = response.json()["inference_results"][0]["predicted_value"]
    return result
