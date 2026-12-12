"""
Shared OQL/OQO diagnostics vocabulary — the one registry of every diagnostic the
OQL stack can emit (oxjob #363; charter decision 5: "codes are the language-agnostic
contract, prose localizes").

Before this module the diagnostic vocabulary was scattered: ~30 ``OQL_*`` codes were
constructed inline at their raise sites in ``oql_lang.py`` (the parser), the OQO
validator (``validator.py``) emitted a *separate* ``invalid_*`` namespace with no
fix-it and no position, and the editor walker (``oql_context.py``) re-derived a few
more. Three surfaces, two vocabularies, no single place a consumer (the #357 editor,
the #344 NL eval, a future client) could read "what are all the codes, and what does
each mean?".

This module is that single place. It enumerates **every** code — both the parser/lexer
``OQL_*`` layer and the OQO-validator ``invalid_*`` layer — each with a stable
``severity``, a one-line human ``summary``, and a ``default_fixit`` used when a raise
site doesn't supply richer per-instance prose. The error/hint carriers (``OQLError``,
``OQLHint``) live here too so the vocabulary and the things that carry it can't drift.

Pure leaf module: standard library only, imports nothing from the rest of
``query_translation`` — so the Flask-free engine (``oql_lang``), the validator, and the
editor routes can all depend on it without an import cycle. ``oql_lang`` re-exports
``OQLError``/``OQLHint`` for backwards compatibility (``from ...oql_lang import OQLError``
still works, and ``oql_v2``'s ``import *`` still re-exports the engine).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional


# --- severities & layers ------------------------------------------------------
ERROR = "error"
WARNING = "warning"

# Which stage of the OQL pipeline raises the code. ``parse`` codes carry a byte
# position into the OQL string; ``validate`` codes carry an OQO JSON-path location.
PARSE = "parse"
VALIDATE = "validate"


# --- carriers -----------------------------------------------------------------
class OQLError(Exception):
    """A fatal parse/lex diagnostic: a named ``code`` plus human ``message``, an
    actionable ``fixit``, and the byte ``position`` in the OQL string (when known).

    The parser is fail-fast — it raises the first of these it hits. The code is the
    stable contract (registered in ``DIAGNOSTICS``); the message/fixit prose localizes.
    """

    def __init__(self, code: str, message: str, fixit: str = "",
                 position: Optional[int] = None):
        self.code = code
        self.message = message
        self.fixit = fixit
        self.position = position
        super().__init__(f"[{code}] {message}" + (f"  Fix: {fixit}" if fixit else ""))


@dataclass
class OQLHint:
    """A non-fatal diagnostic: collected on the parse (in ``_Parser.hints``), never
    raised. Same ``code``/``message``/``fixit`` contract as ``OQLError``."""

    code: str
    message: str
    fixit: str = ""


# --- the registry -------------------------------------------------------------
@dataclass(frozen=True)
class DiagnosticSpec:
    """The stable, language-agnostic facts about a diagnostic code.

    ``summary`` is a short, instance-independent description of the code (for docs /
    the editor's "what does this mean" hover). ``default_fixit`` is the canonical
    remedy, used whenever a raise site / validation check doesn't supply a more
    specific one.
    """

    code: str
    severity: str
    layer: str
    summary: str
    default_fixit: str = ""


def _spec(code, severity, layer, summary, default_fixit=""):
    return DiagnosticSpec(code, severity, layer, summary, default_fixit)


# Every diagnostic the OQL stack can emit. PARSE codes are raised by the lexer/parser
# in oql_lang.py; VALIDATE codes are emitted by the OQO validator in validator.py.
# Keep this list in lockstep with those two modules — `test_diagnostics.py` asserts
# the registry and the raise sites agree (no code raised that isn't registered, and
# every registered PARSE/VALIDATE code carries a non-empty fix-it).
DIAGNOSTICS: Dict[str, DiagnosticSpec] = {
    s.code: s
    for s in [
        # -- lexer ----------------------------------------------------------------
        _spec("OQL_UNTERMINATED_STRING", ERROR, PARSE,
              "a double-quoted string was opened but never closed",
              'add a closing double-quote (")'),
        _spec("OQL_UNTERMINATED_ANNOTATION", ERROR, PARSE,
              "a [...] annotation was opened but never closed",
              "add a closing bracket (])"),
        # -- top-level structure --------------------------------------------------
        _spec("OQL_EMPTY", ERROR, PARSE,
              "the query (or a where-condition) is empty",
              'add a condition, e.g. "works where year >= (2020)"'),
        _spec("OQL_MISSING_ENTITY", ERROR, PARSE,
              "the query does not start with an entity type",
              'start with an entity, e.g. "works where ..."'),
        _spec("OQL_UNKNOWN_ENTITY", ERROR, PARSE,
              "the leading word is not a known entity type",
              "use one of: works, authors, institutions, sources, ..."),
        _spec("OQL_BAD_CORPUS", ERROR, PARSE,
              "the corpus parenthetical after the entity is not a known corpus",
              "use (core corpus), (expansion corpus), or (all corpora), "
              "e.g. works (all corpora) where ..."),
        _spec("OQL_TRAILING_TOKENS", ERROR, PARSE,
              "unexpected text after the query's clauses",
              "a query reads like `get works about kelp since 2020, most cited first` or "
              "`get the count of works about kelp by year`; other conditions go after `where`"),
        # -- boolean structure ----------------------------------------------------
        _spec("OQL_IMPLICIT_ADJACENCY", ERROR, PARSE,
              "two conditions sit side by side with no AND/OR between them",
              "insert an explicit AND or OR"),
        # OQL_MIXED_BOOL_NEEDS_PARENS retired (#506): mixed and/or at one level is
        # no longer an error — it resolves by the standard precedence AND > OR
        # (the canonical render re-parenthesizes the grouping).
        _spec("OQL_UNBALANCED_PARENS", ERROR, PARSE,
              "a closing parenthesis is missing",
              "add a )"),
        # -- field / operator -----------------------------------------------------
        _spec("OQL_UNKNOWN_FIELD", ERROR, PARSE,
              "the field name is not in the properties registry",
              "check the field name against the properties registry"),
        _spec("OQL_MISSING_OPERATOR", ERROR, PARSE,
              "an operator is expected after the field",
              "add an operator, e.g. is / has / >="),
        _spec("OQL_BAD_OPERATOR_FOR_FIELD", ERROR, PARSE,
              "the operator does not fit the field's kind",
              'use an operator that matches the field (e.g. "has" for search, '
              '"is"/comparison for values)'),
        _spec("OQL_CONTAINS_RENAMED", ERROR, PARSE,
              "the `contains` operator was renamed to `has` (#363 decision 27)",
              "use `has`, e.g. title has (machine learning)"),
        _spec("OQL_BAD_VERB_PHRASE", ERROR, PARSE,
              "after the row subject `it`, a relation verb phrase is expected",
              "use: it cites (W…), it's cited by (W…), or it's related to (W…)"),
        _spec("OQL_BAD_BOOL_VALUE", ERROR, PARSE,
              "a yes/no (boolean) property takes only `true` or `false`",
              "e.g. retracted is (true), open access is (false)"),
        # -- values ---------------------------------------------------------------
        _spec("OQL_MISSING_VALUE", ERROR, PARSE,
              "a value is expected after the operator",
              "supply a value for the field"),
        _spec("OQL_MISSING_ENTITY_ID", ERROR, PARSE,
              "an entity value has a display name but no authoritative ID",
              "write it as a link, the ID in parentheses after the name, for example "
              "institution is [Harvard University](I136199984) or funder is "
              "[National Institutes of Health](F4320332161); look the ID up first"),
        _spec("OQL_BAD_SET_PHRASE", ERROR, PARSE,
              "a set in parentheses doesn't name works or things of works",
              "e.g. in the set (authors of works where title has (kelp))"),
        _spec("OQL_BAD_ENTITY_LINK", ERROR, PARSE,
              "an entity link's parentheses don't hold exactly one ID",
              "e.g. institution is [Harvard University](I136199984)"),
        _spec("OQL_BAD_NUMBER", ERROR, PARSE,
              "a numeric field was given a non-numeric value",
              "use a number, e.g. year is 2020 or citation count is above 100"),
        _spec("OQL_BAD_DATE", ERROR, PARSE,
              "a date field was given a value that is not a full ISO date",
              "use YYYY-MM-DD, e.g. date is (2020-05-17)"),
        _spec("OQL_RANGE_LITERAL_REMOVED", ERROR, PARSE,
              "the dash range literal (year is 2019-2023) was removed; "
              "write explicit endpoint clauses",
              "use the endpoints, e.g. year >= (2019) and year <= (2023)"),
        _spec("OQL_BAD_COLLECTION_REF", ERROR, PARSE,
              '"is in collection" needs a collection id (col_…)',
              "e.g. work is in collection (col_abc123)"),
        _spec("OQL_UNDELIMITED_TERM_LIST", ERROR, PARSE,
              "two or more bare terms/values follow an operator without "
              "parentheses (a reserved word could be silently swallowed)",
              "wrap the terms in parentheses, e.g. has (a or b), "
              "or quote a phrase, e.g. has \"a b\""),
        _spec("OQL_COMMA_IN_GROUP", ERROR, PARSE,
              "items in a (…) group are separated by 'or'/'and', not commas",
              "separate items with 'or'/'and', e.g. (a or b)"),
        _spec("OQL_GROUP_VALUES_NEED_CONNECTIVE", ERROR, PARSE,
              "two values in a (…) group with no connective between them "
              "(space-adjacency is never a silent join between values)",
              "add 'or' between the values (or 'and' if you mean both)"),
        _spec("OQL_GROUP_NEEDS_ONE_VALUE", ERROR, PARSE,
              "this operator takes exactly one value in its (…) group",
              "keep one value in the parens, e.g. year >= (2019); "
              "combine several with or-clauses"),
        # (OQL_BARE_NOT removed in decision 23 — `not` is now a bare prefix
        # keyword, so a bare `not foo` is valid, not an error.)
        _spec("OQL_BANG_NOT_SUPPORTED", ERROR, PARSE,
              "`!` is not an OQL operator — it is Web of Science / classic-URL "
              "syntax; OQL negates with not(…). (The compact `term!\"phrase\"` "
              "form is accepted only on the classic OXURL surface.)",
              'use not(…), e.g. (England and not("New England"))'),
        _spec("OQL_SEMANTIC_NEEDS_TEXT", ERROR, PARSE,
              '"is similar to" needs a quoted text passage',
              'e.g. abstract is similar to ("...")'),
        # -- search: proximity & wildcards ----------------------------------------
        _spec("OQL_BAD_PROXIMITY", ERROR, PARSE,
              'malformed "within N (...)" proximity syntax',
              'e.g. title has (within 5 ("machine learning", "health"))'),
        _spec("OQL_PROXIMITY_SUFFIX_REMOVED", ERROR, PARSE,
              'proximity is written `within N (a, b, ...)` before the terms, not after',
              'e.g. within 3 ("smart", "phone")'),
        _spec("OQL_PROXIMITY_NEEDS_OPERANDS", ERROR, PARSE,
              "proximity needs at least two operands",
              'e.g. within 3 ("smart", "phone")'),
        _spec("OQL_PROXIMITY_MIXED_OPERANDS", ERROR, PARSE,
              "proximity operands must be all bare (stemmed) or all quoted (exact)",
              'quote every operand or none, e.g. within 3 ("smart", "phone")'),
        # (The legacy suffix-form proximity codes — OQL_BINARY_PROXIMITY_NEEDS_PHRASES,
        # OQL_PROXIMITY_NEEDS_PHRASE, OQL_WILDCARD_IN_PROXIMITY — were removed with the
        # `within N words` / `of` surface in oxjob #514; the no-orphan-codes gate requires
        # every registered PARSE code to be raised, so they are not kept as dead specs.)
        # -- search: engine syntax OQL does not expose (oxjob #865) ----------------
        # OQL is explicit pseudo-English; search-engine operator characters typed
        # inside a value must never reach Lucene with their engine meaning. `~`
        # (fuzzy `term~N`, slop `"phrase"~N`) has no OQL surface; `|` is the classic
        # URL's OR; `\` is Lucene's escape character. All three are rejected with a
        # fix-it rather than silently escaped (Jason, 2026-08-22: option b).
        _spec("OQL_NO_FUZZY", ERROR, PARSE,
              "`~` is not an OQL operator — fuzzy matching (term~N) and phrase slop "
              "(\"phrase\"~N) are search-engine syntax that OQL does not expose",
              'for words near each other use within N (…), e.g. within 3 ("smart", '
              '"phone"); fuzzy matching is not available in OQL yet — remove the ~'),
        # -- an exact run of words that also looks up keywords has no OQL words (oxjob #3110) --
        _spec("OQL_NO_EXACT_KEYWORD_RUN", ERROR, PARSE,
              "an exact search of several words on the title, abstract and keywords (or the "
              "broad search) also finds the keywords a phrase of it names; OQL has no words "
              "for that search yet, and one search per word finds fewer works",
              'use the url form, or write the words as separate terms, e.g. ("climate" AND '
              '"change"), which finds the keywords each word names'),
        # -- one authorship's conditions (oxjob #2537) say themselves only as a phrase --
        _spec("OQL_NO_KEY_VALUE_FORM", ERROR, PARSE,
              "conditions on one author's place on a work have no key-value form",
              "write them as a phrase: get works with [Jane Smith](A5023888391) in the role "
              "[Software](software)"),
        _spec("OQL_CHAR_NOT_OPERATOR", ERROR, PARSE,
              "this character is not an OQL operator (`|` is classic-URL OR syntax; "
              "`\\` is a search-engine escape character)",
              "write alternatives with or, e.g. (dog or cat); remove a backslash"),
        _spec("OQL_WILDCARD_NEEDS_EXACT", ERROR, PARSE,
              "a bare wildcard term needs exact (non-stemmed) matching",
              'quote it, or use "exactly", so the wildcard is not stemmed'),
        _spec("OQL_LEADING_WILDCARD", ERROR, PARSE,
              "a wildcard at the start of a term is not supported (too expensive)",
              "anchor the wildcard with leading characters, e.g. cycle*"),
        _spec("OQL_SHORT_WILDCARD_PREFIX", ERROR, PARSE,
              "a prefix wildcard needs at least 3 leading characters",
              "add characters before the *, e.g. abc*"),
        _spec("OQL_TOO_MANY_WILDCARDS", ERROR, PARSE,
              "too many wildcards in one phrase or proximity search",
              "remove a wildcard, or split into separate searches"),
        _spec("OQL_MULTI_WILDCARD_SHORT_PREFIX", ERROR, PARSE,
              "with two wildcards in one phrase, each needs a longer prefix",
              "use a longer prefix (e.g. abcd*) or drop a wildcard"),
        # -- directives -----------------------------------------------------------
        _spec("OQL_BAD_SAMPLE", ERROR, PARSE,
              '"sample" is missing a positive integer',
              "give a count, e.g. sample 100"),
        # -- generic catch-all (editor only; non-OQLError engine failures) --------
        _spec("OQL_PARSE_ERROR", ERROR, PARSE,
              "an unexpected parser failure",
              "simplify the query and try again"),

        # -- OQO validator (post-parse, against the live property catalog) --------
        _spec("invalid_entity", ERROR, VALIDATE,
              "the entity (get_rows) is not a queryable entity",
              "use a valid entity, e.g. works / authors / institutions"),
        _spec("invalid_column", ERROR, VALIDATE,
              "a referenced column is not a property of this entity",
              "check the column against /properties for this entity"),
        _spec("invalid_operator", ERROR, VALIDATE,
              "the operator is not a recognized OQO operator",
              "use a recognized operator (is / is not / has / >= …)"),
        _spec("invalid_operator_for_column", ERROR, VALIDATE,
              "the operator does not fit the column's type",
              "use an operator that matches the column's type"),
        _spec("invalid_value_type", ERROR, VALIDATE,
              "the value's type does not match the column's type",
              "supply a value of the column's expected type"),
        _spec("invalid_value", ERROR, VALIDATE,
              "the value is not a member of the column's closed vocabulary",
              "use a valid code (e.g. a country code like 'us', not 'Canada')"),
        _spec("invalid_join", ERROR, VALIDATE,
              'a branch join is not "and" or "or"',
              'use "and" or "or" to join conditions'),
        _spec("empty_branch", ERROR, VALIDATE,
              "a boolean branch has no conditions",
              "add at least one condition to the group, or remove it"),
        _spec("invalid_sample", ERROR, VALIDATE,
              "sample must be a positive integer",
              "give a positive count, e.g. sample 100"),
        _spec("invalid_corpus", ERROR, VALIDATE,
              "the corpus is not one of core / expansion / all",
              "use core, expansion, or all (e.g. works (all corpora))"),
        _spec("corpus_ignored", WARNING, VALIDATE,
              "a non-core corpus was set on an entity other than works",
              "corpus only affects works; drop it for other entities"),
        _spec("invalid_group_by", ERROR, VALIDATE,
              "a group_by dimension is malformed or not groupable",
              "group by a groupable column"),
        _spec("invalid_select_column", ERROR, VALIDATE,
              "a selected field is not a valid result field",
              "select a field that exists on this entity"),
        _spec("invalid_pagination", ERROR, VALIDATE,
              "page and cursor are mutually exclusive",
              "use either page or cursor pagination, not both"),
        _spec("invalid_per_page", ERROR, VALIDATE,
              "per_page is outside the allowed range",
              "use a per_page between 1 and 200"),
        _spec("invalid_page", ERROR, VALIDATE,
              "page must be a positive integer",
              "use a page number of 1 or more"),
        _spec("invalid_sort_order", ERROR, VALIDATE,
              "the sort order is not allowed for this column",
              "use a permitted sort order (relevance_score sorts desc only)"),
        _spec("invalid_sort_aggregate", ERROR, VALIDATE,
              "the sort aggregate is not a recognized aggregate",
              "use a recognized aggregate (count / sum(...) / mean(...) …)"),
        _spec("invalid_sort_aggregate_column", ERROR, VALIDATE,
              "the aggregate's column is not valid for this group_by",
              "aggregate over a groupable/metric column"),
        _spec("relevance_sort_requires_search", ERROR, VALIDATE,
              "sorting by relevance_score requires a search clause",
              "add a search condition, or sort by another field"),
        _spec("aggregate_sort_requires_group_by", ERROR, VALIDATE,
              "sorting by an aggregate requires a group_by",
              "add a group_by, or sort by a plain column"),
        _spec("seed_without_sample", WARNING, VALIDATE,
              "a seed has no effect without a sample",
              "add a sample N, or drop the seed"),
        # -- the pipeline language (oxjob #1530) -----------------------------------
        _spec("too_many_splits", ERROR, VALIDATE,
              "a query splits its works more than three times",
              "drop a split, or run one query per value of the outer split"),
        _spec("invalid_list_length", ERROR, VALIDATE,
              "a split's list is empty or holds more than 100 items",
              "keep each list to 1-100 items; use a collection for more"),
        _spec("invalid_bins", ERROR, VALIDATE,
              "bins need a number column and increasing edges (or a width above 0)",
              'e.g. {"column_id": "cited_by_count", "bins": {"at": [1, 10, 100]}}'),
        _spec("invalid_same_authorship", ERROR, VALIDATE,
              "conditions on one author's place on a work name the person, an institution "
              "listed on it, or contributor roles, on works",
              "get works with [Jane Smith](A5023888391) in the role [Software](software)"),
        _spec("invalid_group_filter", ERROR, VALIDATE,
              "a group filter tests something these groups don't have",
              "filter by a calculation (count of those works > (10)), or by the "
              "group's own fields when the groups are entities"),
        _spec("invalid_measure", ERROR, VALIDATE,
              "a calculation names an unknown measure or a column of the wrong type",
              "count; mean/median/sum/min/max of a number column; percent of a "
              "yes/no column; percent of those works (needs a split)"),
        _spec("OQL_UNKNOWN_STEP", ERROR, PARSE,
              "a step after `; then` doesn't start with a known verb",
              "a table is one sentence: `get the count of works about kelp by year`"),
        # walks and sets (oxjob #1535)
        _spec("invalid_walk", ERROR, VALIDATE,
              "a walk doesn't fit where it is",
              "walk out from works once (get each author of those works), back once "
              "(get all that author's works), then split and summarize"),
        _spec("invalid_query_set", ERROR, VALIDATE,
              "a query used as a set is the wrong kind",
              "the query in parentheses must return the things the field takes, and "
              "end at them (no splits or calculations)"),
        _spec("OQL_EACH_WORK", ERROR, PARSE,
              "a query about works starts with `get works where ...`",
              "drop `each`"),
        _spec("OQL_BAD_WALK_NOUN", ERROR, PARSE,
              "a walk goes to related things: authors, institutions, sources, ...",
              "get each author of those works; or get authors of those works"),
        _spec("OQL_WALK_AFTER_SPLIT", ERROR, PARSE,
              "walk before splitting",
              "move `get ... of those works` before `group those works by ...`"),
        _spec("OQL_WALK_FROM_THINGS", ERROR, PARSE,
              "a walk out starts from works",
              "walk back to their works first: get all that author's works"),
        _spec("OQL_ONE_WALK_OUT", ERROR, PARSE,
              "a query walks out once (for now)",
              "save the first walk's result as a collection and start a new query"),
        _spec("OQL_NOTHING_TO_WALK_BACK", ERROR, PARSE,
              "`get all ...'s works` walks back from authors, sources or other things",
              "walk out first: get each author of those works"),
        _spec("OQL_ONE_WALK_BACK", ERROR, PARSE,
              "a query walks back once", "start a new query from these works"),
        _spec("OQL_BAD_WALK_BACK", ERROR, PARSE,
              "a walk back reads `get all that <thing>'s works`",
              "get all that author's works, or get all those authors' works"),
        _spec("OQL_WALK_WHERE_NOT_AVAILABLE", ERROR, PARSE,
              "these things have no fields of their own to filter on",
              "filter the works before the walk"),
        _spec("OQL_SPLIT_NEEDS_WORKS", ERROR, PARSE,
              "splits divide works; this query holds other things now",
              "walk back to their works first: get all that author's works"),
        _spec("OQL_SAMPLE_AFTER_WALK", ERROR, PARSE,
              "sample the starting works, before any walk",
              "move `sample (...)` to right after the first step"),
        _spec("OQL_UNCLOSED_QUERY", ERROR, PARSE,
              "the query in parentheses isn't closed", "add the closing )"),
        _spec("OQL_QUERY_SET_RETURNS_NUMBERS", ERROR, PARSE,
              "a query in parentheses must return things, not numbers or groups",
              "drop its `group ...`, `compare ...` and `summarize using ...` steps"),
        _spec("OQL_NESTED_QUERY_DEPTH", ERROR, PARSE,
              "a query in parentheses can't hold another one (for now)",
              "save the inner set as a collection and use it by name"),
        _spec("OQL_QUERY_SET_TYPE", ERROR, PARSE,
              "the query in parentheses returns a different kind of thing than this takes",
              "end it with a walk to the right things: ; then get authors of those works"),
        _spec("OQL_WRONG_SET", ERROR, PARSE,
              "a step names a different kind of thing than the query holds",
              "name the current things, e.g. group those works by year"),
        _spec("OQL_STEP_AFTER_SUMMARY", ERROR, PARSE,
              "the summary must be the last step",
              "move `summarize using ...` to the end"),
        _spec("OQL_TOO_MANY_SPLITS", ERROR, PARSE,
              "a query can split its works at most three times",
              "drop a split, or run several queries"),
        _spec("OQL_BAD_SPLIT", ERROR, PARSE,
              "this field can't split works into groups that way",
              "group those works by <field>, by <field> in (...), or into <field> "
              "bins at (...)"),
        _spec("OQL_BAD_LIST", ERROR, PARSE,
              "a listed set is malformed",
              "write the items in parentheses, separated by commas: in (A, B, C)"),
        _spec("OQL_UNMATCHED_BRACKET", ERROR, PARSE,
              'a "]" has no "[" before it',
              "remove it, or put text with brackets inside double quotes"),
        _spec("OQL_UNEXPECTED_CHARACTER", ERROR, PARSE,
              "a character the language doesn't use",
              "remove it, or put it inside double quotes"),
        _spec("OQL_AMBIGUOUS_DATE", ERROR, PARSE,
              '"after" a date is ambiguous: it may or may not include that day',
              "published since 2021-06-02"),
        _spec("OQL_BAD_RANGE", ERROR, PARSE,
              "a range needs both ends",
              "published from 2015 through 2024"),
        # thing-first (oxjob #1555): `get authors at [UBC] since 2022 who published works where ...`
        _spec("OQL_THING_VERB", ERROR, PARSE,
              "a query that starts with authors, institutions ... says what they did with the works",
              "get authors who published works where ..."),
        _spec("OQL_THING_PLACE", ERROR, PARSE,
              "only authors are at an institution, and only some things are in a country",
              "get authors at [UBC](I141945490) since 2022 who published works where ..., or "
              "get institutions in [Asia](Q48) that published works where ..."),
        _spec("OQL_BAD_COUNT", ERROR, PARSE,
              "a count of works is a whole number",
              "get authors who published more than 5 works where ..."),
        _spec("OQL_SUMMARY_SCOPE", ERROR, PARSE,
              "the summary names something the query doesn't hold",
              "summarize each author using ... after `get authors ... who published works where "
              "...`; summarize all those works using ... on works"),
        _spec("OQL_NO_KEEP", ERROR, PARSE,
              "`keep` isn't a step",
              "filter on a count in the start: get authors who published more than 5 works where "
              "...; for any other calculation, download the table and filter it"),
        _spec("OQL_COMPARE_NEEDS_TWO", ERROR, PARSE,
              "a comparison needs two or more things, separated by versus",
              "compare institution A versus B"),
        _spec("OQL_COMPARE_AFTER_SPLIT", ERROR, PARSE,
              "a comparison comes before any other split",
              "put the comparison first and add the split as a breakdown: compare A "
              "versus B by year"),
        _spec("OQL_BAD_COMPARE", ERROR, PARSE,
              "this comparison is malformed",
              "compare <field> A versus B [using <measures>] [by <field>], or compare each "
              "<thing> in the collection [name](col_x)"),
        _spec("OQL_LIST_TOO_LONG", ERROR, PARSE,
              "a list holds more than 100 items",
              "keep each list to 100 items; use a collection or several queries "
              "for more"),
        _spec("OQL_SEARCH_TOO_COMPLEX", ERROR, PARSE,
              "a search in a list uses more than 5 AND/OR/NOT",
              "keep each listed search to 5 operators, or split it into two items"),
        _spec("OQL_BAD_BINS", ERROR, PARSE,
              "bins need a numeric field and increasing edges (or a positive width)",
              "e.g. group those works into citation count bins at (1, 10, 100)"),
        _spec("OQL_DECIMAL_NEEDS_BINS", ERROR, PARSE,
              "a decimal field can't split by value",
              "split it into bins, e.g. group those works into FWCI bins at "
              "(0.5, 1, 2)"),
        _spec("OQL_BAD_MEASURE", ERROR, PARSE,
              "a calculation names an unknown measure or a field of the wrong type",
              "measures: count; mean, median, sum, min, max of a number field; "
              "percent of a yes/no field; percent of those works"),
        _spec("OQL_BAD_GROUP_FILTER", ERROR, PARSE,
              "a group filter tests something the groups don't have",
              "filter groups by a calculation (count of those works > (10)) or by "
              "the group's own fields (h-index > (20))"),
    ]
}


# --- accessors ----------------------------------------------------------------
def is_registered(code: str) -> bool:
    return code in DIAGNOSTICS


def spec_for(code: str) -> Optional[DiagnosticSpec]:
    return DIAGNOSTICS.get(code)


def default_fixit(code: str) -> str:
    """The canonical fix-it for ``code`` (``""`` if the code is unregistered)."""
    s = DIAGNOSTICS.get(code)
    return s.default_fixit if s else ""


def severity_of(code: str, default: str = ERROR) -> str:
    s = DIAGNOSTICS.get(code)
    return s.severity if s else default


# --- unified editor diagnostic ------------------------------------------------
@dataclass
class Diagnostic:
    """One normalized diagnostic for the editor surface (#357), spanning both the
    parse layer (``OQL_*`` with a byte ``start``/``end``) and the validate layer
    (``invalid_*`` with an OQO JSON-path ``location``). Built through the helpers
    below so every surface emits the same shape AND every diagnostic — including
    validation ones, which historically had none — carries a registry fix-it.
    """

    code: str
    message: str
    fixit: str
    severity: str
    start: Optional[int] = None
    end: Optional[int] = None
    location: Optional[str] = None
    # The offending node's decimal address as a list of ints, GraphQL
    # `errors[].path` style (oxjob #474) — set for validation diagnostics on a
    # filter node, None for parse errors (no tree yet) and non-filter locations.
    path: Optional[List[int]] = None

    def to_dict(self) -> Dict[str, object]:
        return {
            "code": self.code, "message": self.message, "fixit": self.fixit,
            "severity": self.severity, "start": self.start, "end": self.end,
            "location": self.location, "path": self.path,
        }


def parse_diagnostic(e: OQLError) -> Diagnostic:
    """Normalize a parser ``OQLError`` (its byte position spans start==end)."""
    return Diagnostic(
        code=e.code, message=e.message,
        fixit=e.fixit or default_fixit(e.code),
        severity=severity_of(e.code),
        start=e.position, end=e.position, location=None,
    )


def validation_diagnostic(code: str, message: str,
                          location: Optional[str] = None,
                          path: Optional[List[int]] = None) -> Diagnostic:
    """Normalize an OQO ``ValidationError`` — supplying the fix-it and severity the
    validator's own (``type``, ``message``, ``location``) shape never carried.

    ``path`` (oxjob #474) is the offending node's decimal address (list of ints),
    resolved from ``location`` by the caller; None for non-filter locations."""
    return Diagnostic(
        code=code, message=message,
        fixit=default_fixit(code), severity=severity_of(code),
        start=None, end=None, location=location, path=path,
    )


def oql_error(code: str, message: Optional[str] = None, fixit: Optional[str] = None,
              position: Optional[int] = None) -> OQLError:
    """Construct an :class:`OQLError` through the registry.

    Validates that ``code`` is registered (a dev-time guard against typos and ghost
    codes — historically e.g. ``OQL_WILDCARD_IN_QUOTES`` lingered in comments). When
    ``message``/``fixit`` are omitted, falls back to the spec's ``summary`` /
    ``default_fixit`` so every diagnostic carries an actionable fix-it even at the
    raise sites that previously passed an empty string.
    """
    spec = DIAGNOSTICS.get(code)
    assert spec is not None, f"unregistered OQL diagnostic code: {code!r}"
    msg = message if message is not None else spec.summary
    fix = fixit if fixit else spec.default_fixit
    return OQLError(code, msg, fix, position)
