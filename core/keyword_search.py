"""Title + abstract + keywords search (oxjob #1521).

A work matches when the query's words are in its text, as today, OR when a phrase
in the query names one of the work's keywords (by the keyword's display name or one
of its synonyms on the keywords index). Each keyword phrase is satisfied by the text
or by the keyword; every other word must still be in the text; all parts are ANDed,
and the whole rule is ORed with the plain text rule, so a search never returns fewer
works than the text rule alone. Boolean / quoted searches get the same treatment per
term or quoted phrase: `(term OR keywords.id:"…")`.

Works carrying the query's keywords also get a small fixed bonus (KEYWORD_BONUS split
over the query's keyword phrases). Measured in oxjobs #1521 EXPLORE §§ 5-6
(scratch/p1.py `kseg_body`, scratch/p2.py `kw_boost`); this module is that code.

Query-time only: works already carry `keywords.id`; synonyms live on keywords-v1.
"""
import functools
import json
import re
import time
import unicodedata

from elasticsearch_dsl import Q
from elasticsearch_dsl.connections import connections

import settings

KEYWORD_BONUS = 10.0
MAX_SPAN_WORDS = 6
MAX_LOOKUP_TOKENS = 40  # longer plain queries (pasted abstracts) skip the lookup
LOOKUP_TIMEOUT_S = 2
LOOKUP_SIZE = 10000  # the keywords index's max_result_window
LOOKUP_PAUSE_S = 30  # after a failed lookup, searches skip keywords this long (per process)

STOP = set(
    "a an and are as at be by for from has have in into is it its of on or that the their this to was were with "
    "vs versus via among between within without about after before during".split()
)
# Lucene's English stop set: the works analyzers drop these, so a span made only of
# them has no text side and must never become a keyword phrase ("NO", "I", "will").
STOP_EN = set(
    "a an and are as at be but by for if in into is it no not of on or such that the their then there these "
    "they this to was will with".split()
)
STOP |= STOP_EN

QS_CHARS = re.compile(r'["()*?~:]|\b(AND|OR|NOT)\b|^\s*-|\s-\w|\+')
QS_LEAF = re.compile(r'"([^"]+)"(~\d+)?|([^\s()"]+)')

# Case-blind lookup (oxjob #2903): the keywords index's `.lower` subfields hold each name
# lower-cased, so a phrase reaches "Lepidoptera", "Escherichia coli" or "World War II"
# typed in any case. The query side also drops accents and reads a hyphen, a dash and a
# space between words as the same.
DASH_RE = re.compile("[‐‑‒–—―−]")
APOSTROPHES = str.maketrans({"‘": "'", "’": "'", "ʼ": "'"})
# Latin letters NFD doesn't split into a base letter and an accent.
UNSPLIT_LETTERS = str.maketrans({"ł": "l", "Ł": "L", "ø": "o", "Ø": "O", "đ": "d",
                                 "Đ": "D", "ß": "ss", "æ": "ae", "Æ": "AE", "œ": "oe",
                                 "Œ": "OE", "ı": "i"})
FOLD_HYPHEN_MAX_WORDS = 4  # a 2-4 word span is also looked up with a hyphen in each gap
FOLD_MIN_LETTERS = 4  # a one-word name shorter than this is reached only as typed
FOLD_INNER_CAPITAL_MAX_LETTERS = 5  # SAMe, mRNA, iPad: a short name with an inner capital is reached only as typed
NAME_WORD_RE = re.compile(r"[^\W_]+")
_lookup_paused_until = 0.0


class LookupFailed(Exception):
    """The keywords index didn't answer: the search runs without keywords, uncached."""


def norm(s):
    s = unicodedata.normalize("NFKC", s).lower()
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s\-]", " ", s)).strip()


def strip_accents(s):
    if s.isascii():
        return s
    decomposed = unicodedata.normalize("NFD", s.translate(UNSPLIT_LETTERS))
    return unicodedata.normalize("NFC", "".join(c for c in decomposed if unicodedata.category(c) != "Mn"))


def variants(span):
    """The spellings a span is looked up under: case-folded, as typed, upper-case
    (acronyms), and singular/plural of the last word."""
    lo = norm(span)
    vs = {lo, span.strip(), span.strip().upper()}
    words = lo.split()
    if words:
        last = words[-1]
        alts = {last + "s", last + "es"}
        if last.endswith("ies"):
            alts.add(last[:-3] + "y")
        if last.endswith("es"):
            alts.add(last[:-2])
        if last.endswith("s") and not last.endswith("ss"):
            alts.add(last[:-1])
        if last.endswith("y"):
            alts.add(last[:-1] + "ies")
        for a in alts:
            vs.add(" ".join(words[:-1] + [a]))
    return {v for v in vs if v}


def folded_variants(span):
    """The lower-case spellings a span is looked up under on the names' `.lower`
    subfields: each of variants() lower-cased, with and without accents, curly
    apostrophes straight, any dash a hyphen; a hyphen also as a space and as an en dash
    ("C–H activation"); and a 2-4 word span with a hyphen in each gap and in all of them
    ("e learning" -> "e-learning", "state of the art" -> "state-of-the-art").
    shortcut: accents are dropped on the typed side only, so a name stored only with
    its accents ("Łódź", 1,552 keywords) is reached typed with them; folding them on
    the index side needs a new normalizer, so a new keywords index."""
    out = set()
    for v in variants(span):
        out.add(v.lower())
        f = unicodedata.normalize("NFKC", v).translate(APOSTROPHES)
        f = re.sub(r"\s+", " ", DASH_RE.sub("-", f)).strip().lower()
        for g in {f, strip_accents(f)}:
            out.add(g)
            if "'" in g:
                out.add(g.replace("'", "’"))
            if "-" in g:
                out.add(re.sub(r"(?:\s*-\s*)+", " ", g).strip())
                out.add(g.replace("-", "–"))
            words = g.split(" ")
            if 2 <= len(words) <= FOLD_HYPHEN_MAX_WORDS:
                for i in range(1, len(words)):
                    out.add(" ".join(words[:i - 1] + [words[i - 1] + "-" + words[i]] + words[i + 1:]))
                out.add("-".join(words))
    return {v for v in out if v}


def may_fold(span, standalone=()):
    """False for a span no case-blind spelling may take to a keyword: one that starts or
    ends on a stop word ("a System", "Internet of"), one word under FOLD_MIN_LETTERS, or
    one word that doesn't stand alone. A word inside a longer run of words is too often a
    surname in a list of authors, or a plural of another language's word: it
    reaches a capitalised keyword only typed so. It stands alone as the whole search or a
    whole Boolean operand ("lepidoptera", `Lepidoptera AND "host plant*"`)."""
    words = NAME_WORD_RE.findall(span.lower())
    if not words or words[0] in STOP or words[-1] in STOP:
        return False
    if len(span.split()) == 1 and span not in standalone:
        return False
    return not (len(words) == 1 and len(words[0]) < FOLD_MIN_LETTERS)


def fold_reaches(name, synonym=False):
    """May a case-blind spelling reach the keyword named `name`? Only when no keyword
    has the span's exact spelling (lookup() checks that), and the name, read as words
    (hyphens and punctuation break words, so `same-` or `jobs` can't slip past):
    - doesn't start or end on a stop word ("A system"), and
    - if one word, is the keyword's display name, not a synonym ("reconstruction" must not
      reach "Reconstruction era" by its synonym "Reconstruction"), has at least
      FOLD_MIN_LETTERS letters ("Job") and, up to FOLD_INNER_CAPITAL_MAX_LETTERS letters, no
      capital after its first ("SAMe", "mRNA").
    Capitals typed as stored still reach such names, as before (variants() also tries a
    word in capitals, so "des" reaches "DES" as it always did)."""
    words = NAME_WORD_RE.findall(name)
    if not words or words[0].lower() in STOP or words[-1].lower() in STOP:
        return False
    if len(words) == 1:
        w = words[0]
        if synonym or len(w) < FOLD_MIN_LETTERS:
            return False
        if len(w) <= FOLD_INNER_CAPITAL_MAX_LETTERS and any(c.isupper() for c in w[1:]):
            return False
    return True


def lookup(spans, standalone=()):
    """{span: [keyword ids]}: the keywords one of a span's spellings (variants()) names
    exactly, by display name or synonym; for a span no keyword names exactly, those a
    case-blind spelling (folded_variants()) names, where fold_reaches() allows it. One
    terms query on the keywords index. Raises LookupFailed when the index doesn't answer
    in full, and for LOOKUP_PAUSE_S after that without asking it."""
    global _lookup_paused_until
    allv, allf = {}, {}
    for s in spans:
        for v in variants(s):
            allv.setdefault(v, set()).add(s)
        if may_fold(s, standalone):
            for f in folded_variants(s):
                allf.setdefault(f, set()).add(s)
    out = {s: [] for s in spans}
    if not allv:
        return out
    if time.time() < _lookup_paused_until:
        raise LookupFailed("keywords lookup paused after a failure")
    terms, folded = sorted(allv), sorted(allf)
    body = {
        "size": LOOKUP_SIZE,
        "track_total_hits": LOOKUP_SIZE + 1,
        "_source": ["id", "display_name", "display_name_alternatives"],
        "query": {
            "bool": {
                "should": [
                    {"terms": {"display_name.keyword": terms}},
                    {"terms": {"display_name_alternatives.keyword": terms}},
                    {"terms": {"display_name.lower": folded}},
                    {"terms": {"display_name_alternatives.lower": folded}},
                ]
            }
        },
    }
    try:
        es = connections.get_connection("walden")
        js = es.search(index=getattr(settings, "KEYWORDS_INDEX", "keywords-v1"), body=body, request_timeout=LOOKUP_TIMEOUT_S)
        # A partial answer could hide an exact hit and let a case-blind one stand in.
        if js.get("timed_out") or (js.get("_shards") or {}).get("failed"):
            raise RuntimeError("partial answer from the keywords index")
        total = js["hits"].get("total") or {}
        if total.get("value", 0) > len(js["hits"]["hits"]):
            raise RuntimeError(f"keywords lookup matched {total.get('value')} names, over {LOOKUP_SIZE}")
    except Exception as e:
        _lookup_paused_until = time.time() + LOOKUP_PAUSE_S
        raise LookupFailed(str(e)) from e
    fold = {s: [] for s in spans}
    for h in js["hits"]["hits"]:
        src = h["_source"]
        kid = src["id"]
        names = [(src.get("display_name") or "", False)]
        names += [(n, True) for n in src.get("display_name_alternatives") or []]
        for name, synonym in names:
            for s in allv.get(name, ()):
                if kid not in out[s]:
                    out[s].append(kid)
            for s in allf.get(name.lower(), ()):
                if kid not in fold[s] and fold_reaches(name, synonym):
                    fold[s].append(kid)
    for s in spans:
        if not out[s]:
            out[s] = fold[s]
    return out


def is_query_string(q):
    return bool(QS_CHARS.search(q))


def builder_reads_as_plain(q, exact=False):
    """True when the works search builder runs `q` as plain words (a match query), though
    is_query_string(q) sees syntax in it: a + or - before a word, or a parenthesis, with no
    AND/OR/NOT, quotes or wildcard (`lepidoptera -butterfly`; the minus is no operator).
    The same tests SearchOpenAlex routes on."""
    from core.search import SearchOpenAlex

    s = SearchOpenAlex(search_terms=q, primary_field="display_name.no_stem" if exact else "display_name")
    return not (s.is_boolean_search() or s.has_phrase() or s.has_wildcard())


def plain_tokens(q):
    return [t for t in (w.strip(".,;!?\"'()[]{}") for w in q.split()) if t]


def segment(tokens, found):
    """found: {(i, j): [ids]}. Non-overlapping keyword spans, longest first."""
    cands = []
    for (i, j), ids in found.items():
        if not ids:
            continue
        if all(t.lower() in STOP_EN for t in tokens[i:j]):
            continue
        if j - i == 1 and tokens[i].lower() in STOP:
            continue
        cands.append((j - i, i, j))
    cands.sort(key=lambda t: (-t[0], t[1]))
    used, segs = set(), []
    for _, i, j in cands:
        if any(p in used for p in range(i, j)):
            continue
        used.update(range(i, j))
        segs.append((i, j))
    return sorted(segs), used


OPERATOR_BEFORE = re.compile(r"(?:^|[\s(])(AND|OR|NOT|&&|\|\||!)$")
OPERATOR_AFTER = re.compile(r"(AND|OR|&&|\|\|)(?:[\s(]|$)")


def operand_stands_alone(q, a, b):
    """Is the leaf at q[a:b] a whole Boolean operand: the query's edge, a parenthesis or an
    AND/OR/NOT on each side, not another word (`lepidoptera AND x`, `(a OR lepidoptera)`)?
    shortcut: reads operators off the text, as query_string does, not off the
    url_parser tokenizer span_boolean_tree uses."""
    before, after = q[:a].rstrip(), q[b:].lstrip()
    left = not before or before.endswith("(") or OPERATOR_BEFORE.search(before, max(0, len(before) - 5))
    right = not after or after.startswith(")") or OPERATOR_AFTER.match(after)
    return bool(left and right)


def query_string_leaves(q):
    """(start, end, text) for each plain term or quoted phrase in a Boolean query.
    Proximity phrases, wildcards, field-qualified terms and stopwords are left alone.
    So is a leaf with no letter or digit (`,` `×` `°` `=`): the analyzers drop it from the
    text, but the keywords index lists symbols as synonyms ('comma', 'multiplication'), so
    `"climate change", "public health"` became `(, OR keywords.id:"comma")` and matched
    nothing (oxjob #2201)."""
    leaves = []
    for m in QS_LEAF.finditer(q):
        if not norm(m.group(1) if m.group(1) is not None else m.group(3)).strip("-_ "):
            continue
        if m.group(1) is not None:
            if m.group(2):
                continue
            start = m.start()
            if start and q[start - 1] in "+-" and (start == 1 or q[start - 2] in " (\t\n"):
                start -= 1  # a signed phrase, `+"host plant"`: the sign goes with it
            leaves.append((start, m.end(), m.group(1)))
        else:
            w = m.group(3)
            # A leading + or - is text the analyzer drops (escape_undocumented_lucene), so
            # `+lepidoptera` is the term `lepidoptera`; with_keywords writes it without the
            # sign, inside its group, so `a OR +b` stays an OR (oxjob #2903).
            if w[:1] in "+-":
                w = w[1:]
            if w in ("AND", "OR", "NOT") or any(c in w for c in "*?:~^+") or w.startswith("-"):
                continue
            if w.lower() in STOP:
                continue
            leaves.append((m.start(), m.end(), w))
    return leaves


@functools.lru_cache(maxsize=20000)
def keyword_record(q, plain=False):
    """The keyword phrases in a query, as a JSON string (cached per process; a failed
    lookup raises LookupFailed and is not cached).

    plain: {"mode": "plain", "segments": [[span, [ids]], ...], "leftover": [words]}
    Boolean: {"mode": "qs", "leaves": [[start, end, text, [ids]], ...]}
    plain=True reads a query with Boolean characters as plain words: the builder ran it
    as plain text (`lepidoptera -butterfly`; the minus is no operator).
    """
    if is_query_string(q) and not plain:
        leaves = query_string_leaves(q)
        # shortcut: a word that stands alone anywhere in the query folds everywhere in it
        alone = {t for a, b, t in leaves if " " not in t and operand_stands_alone(q, a, b)}
        lk = lookup(sorted({t for _, _, t in leaves}), alone) if leaves else {}
        return json.dumps({"mode": "qs", "leaves": [[a, b, t, lk[t]] for a, b, t in leaves if lk.get(t)]})
    toks = plain_tokens(q)
    if not toks or len(toks) > MAX_LOOKUP_TOKENS:
        return json.dumps({"mode": "plain", "segments": [], "leftover": toks})
    spans = {
        (i, j): " ".join(toks[i:j])
        for i in range(len(toks))
        for j in range(i + 1, min(len(toks), i + MAX_SPAN_WORDS) + 1)
    }
    lk = lookup(sorted(set(spans.values())), set(toks) if len(toks) == 1 else ())
    found = {ij: lk.get(s) or [] for ij, s in spans.items()}
    segs, used = segment(toks, found)
    return json.dumps({
        "mode": "plain",
        "segments": [[spans[(i, j)], found[(i, j)]] for i, j in segs],
        "leftover": [t for k, t in enumerate(toks) if k not in used],
    })


def keyword_groups(rec):
    if rec["mode"] == "qs":
        return [ids for _, _, _, ids in rec["leaves"] if ids]
    return [ids for _, ids in rec["segments"] if ids]


def _find_query_string(node):
    if isinstance(node, dict):
        if "query_string" in node:
            return node["query_string"]
        for v in node.values():
            r = _find_query_string(v)
            if r is not None:
                return r
    elif isinstance(node, list):
        for v in node:
            r = _find_query_string(v)
            if r is not None:
                return r
    return None


def _how_the_builder_wrote(q, qsn):
    """The function that turned the typed text `q` into the query_string `qsn`'s text: as
    typed, with a leading + or - escaped into text (escape_undocumented_lucene, oxjob
    #2903), and/or with its stop-word phrases on the fields' exact twins (oxjob #2302);
    None when the builder changed it some other way."""
    from core.search import SearchOpenAlex, escape_undocumented_lucene, stop_word_phrases_on_exact_fields

    fields = qsn.get("fields") or [qsn.get("default_field")]
    escapes = [lambda text: text, escape_undocumented_lucene]
    if all(fields) and len(fields) <= 3:
        # or with its other spellings written in (oxjob #4131), which go in again beside the keywords
        names = [f.partition("^")[0] for f in fields] + [None, None]
        builder = SearchOpenAlex(q, primary_field=names[0], secondary_field=names[1], tertiary_field=names[2],
                                 works_text=True)
        kinds = builder.foldable_spellings()
        if kinds:
            # None when the spellings can't be written into a text: the builder's own query then stands
            # the elided forms go in alone where the others can't (oxjob #3960)
            tries = [kinds] + ([("elided",)] if "elided" in kinds[1:] else [])
            escapes += [lambda text, escape=escape, kinds=kinds: builder.fold_spellings(escape(text), kinds)
                        for kinds in tries for escape in escapes]

    def on_twins(escape, suffix):
        def write(text):
            written = escape(text)
            return written and stop_word_phrases_on_exact_fields(written, fields, suffix)
        return write

    for escape in escapes:
        if escape(q) == qsn.get("query"):
            return escape
        if not all(fields):
            continue
        for suffix in (".no_stem", "_exact"):
            if on_twins(escape, suffix)(q) == qsn.get("query"):
                return on_twins(escape, suffix)
    return None


def _is_lean_plain_text(base):
    """Is `base` a lean plain search and nothing else (oxjob #4131): the cross-field clause, alone or beside its
    alternate-titles branch, with its boosts? A base with one more spelling ORed in is not."""
    b = base.get("bool", {})
    if set(b) != {"must", "should"} or len(b["must"]) != 1:
        return False
    queries = b["must"][0].get("dis_max", {}).get("queries") or b["must"]
    # a query_string: its words with their elided forms (oxjob #3960)
    if not {"multi_match", "query_string"} & set(queries[0]) or len(queries) > 2:
        return False
    return all({"match", "query_string"} & set(q.get("bool", {}).get("must", [q])[0]) for q in queries[1:])


def _rule_weights_without_base(base, text_fields):
    """The rule's `text_fields`, each weighted as today's base and rule together weigh it (`display_name^2.5`). The two
    scores add up, so dropping the base alone would halve the text score beside the keyword bonus: on 319 real searches
    the first ten then kept 86% of today's works, and 94% with these weights (oxjob #4131). Full text counts twice in the
    base: in its cross-field clause and in the full-text match a lean base leaves out."""
    queries = base["bool"]["must"][0].get("dis_max", {}).get("queries") or base["bool"]["must"]

    def weights(fields):
        return {name: float(boost or 1) for name, _, boost in (f.partition("^") for f in fields)}

    in_base, title = weights(next(iter(queries[0].values()))["fields"]), text_fields[0].partition("^")[0]
    out = []
    for name, weight in weights(text_fields).items():
        added = in_base.get(title if name.startswith("alternate_titles") else name, 0)
        out.append(f"{name}^{round(weight + added * (2 if name.startswith('fulltext') else 1), 3):g}")
    return out


def _has_indexed_word(text):
    """Is the analyzer sure to keep some of `text`? It drops `&`, `and/or` and `it's` whole, and a clause on nothing
    matches nothing. Only a word standing alone, letters and digits, counts: a wrong yes would lose works, a wrong no
    only keeps today's wider query."""
    words = unicodedata.normalize("NFD", text.lower()).split()
    words = ["".join(c for c in w if not unicodedata.combining(c)) for w in words]
    return any(w not in STOP_EN and w.isalnum() and any(c.isalpha() or c.isdecimal() for c in w) for w in words)


def with_keywords(q, rec, base, text_fields):
    """The keyword rule for query `q` around the text query `base` (an ES dict, no
    citation boost). text_fields: the fields a keyword phrase's text side searches."""
    if rec["mode"] == "qs":
        leaves = rec["leaves"]
        if not leaves:
            return base
        qsn = _find_query_string(base)
        # Leaves were found on the raw query: the keyword ORs go into the typed text, which
        # then gets the builder's own rewrite again.
        rewrite = _how_the_builder_wrote(q, qsn) if qsn is not None else None
        if rewrite is None:
            return base
        out, pos = [], 0
        for a, b, _, ids in sorted(leaves):
            out.append(q[pos:a])
            term = q[a + 1:b] if q[a] in "+-" else q[a:b]  # the sign is text the analyzer drops
            out.append("(" + term + " OR " + " OR ".join(f'keywords.id:"{k}"' for k in ids) + ")")
            pos = b
        out.append(q[pos:])
        body = json.loads(json.dumps(base))
        written = rewrite("".join(out))
        if written is None:
            return base
        _find_query_string(body)["query"] = written
        return body
    if not rec["segments"]:
        return base
    from core.elided_articles import languages  # both read this module's word lists
    from core.search import SearchOpenAlex

    def works_search(words):
        return SearchOpenAlex(words, primary_field=text_fields[0].partition("^")[0], is_works=True)

    elides = bool(languages()) and works_search(q).elides()  # oxjob #3960: all of the text, or none of it

    def text(words, fields):
        clause = {"multi_match": {"query": words, "fields": fields, "type": "cross_fields", "operator": "and"}}
        return works_search(words).with_elided_forms(Q(clause), fields).to_dict() if elides else clause

    left = [t for t in rec["leftover"] if t.lower() not in STOP]

    def rule(fields):
        must = [
            {"bool": {"should": [text(span, fields), {"terms": {"keywords.id": ids}}], "minimum_should_match": 1}}
            for span, ids in rec["segments"]
        ]
        return must + ([text(" ".join(left), fields)] if left else [])

    # oxjob #4131: each part asks for its words in the same fields or for a keyword, so the rule alone finds all a
    # lean plain base finds. Not when a part is text the analyzer drops ("research & development", whose `&` is left
    # over): the rule then finds less, and only the base has those works.
    parts = [span for span, _ in rec["segments"]] + ([" ".join(left)] if left else [])
    if _is_lean_plain_text(base) and all(_has_indexed_word(part) for part in parts):
        return {"bool": {"must": rule(_rule_weights_without_base(base, text_fields)), "should": base["bool"]["should"]}}
    return {"bool": {"should": [base, {"bool": {"must": rule(text_fields)}}], "minimum_should_match": 1}}


def keyword_bonus(query, rec, weight=KEYWORD_BONUS):
    return keyword_bonus_for_groups(query, keyword_groups(rec), weight)


def keyword_bonus_for_groups(query, groups, weight=KEYWORD_BONUS):
    if not groups:
        return query
    bonus = [
        {"constant_score": {"filter": {"terms": {"keywords.id": g}}, "boost": weight / len(groups)}}
        for g in groups
    ]
    if set(query) == {"bool"} and set(query["bool"]) == {"must", "should"}:
        # a lean search (oxjob #4131): the bonus joins its other optional boosts, the same sum with one level less
        return {"bool": {"must": query["bool"]["must"], "should": query["bool"]["should"] + bonus}}
    return {"bool": {"must": [query], "should": bonus}}


def text_fields_for(search_type, with_fulltext):
    exact = search_type == "exact"
    # alternate_titles (oxjob #1610): the work's other titles weigh as its title.
    fields = (
        ["display_name.no_stem", "alternate_titles.no_stem", "abstract.no_stem^0.1"] if exact
        else ["display_name", "alternate_titles", "abstract^0.1"]
    )
    if with_fulltext:
        fields.append("fulltext.no_stem^0.05" if exact else "fulltext^0.05")
    return fields


def _keyword_rule(search_terms, base, text_fields, exact):
    """(the keyword rule around `base`, its record) for one search text."""
    from core.search import normalize_search_input, repaired_query_string_text
    from core.search_precedence import explicit_boolean_precedence

    # The same parentheses clean_query_string_text writes in (oxjob #1050), so the
    # keyword leaves are found on the text the query_string runs.
    # Trimmed, as the builder trims a query_string (_trim_dangling): a pasted search ending in a
    # line break otherwise differed from the text it ran and lost its keywords (oxjob #4395).
    typed = (normalize_search_input(search_terms) or "").strip()
    q = explicit_boolean_precedence(typed)
    if not q:
        return base, {"mode": "plain", "segments": [], "leftover": []}
    plain = is_query_string(q) and builder_reads_as_plain(q, exact)
    if is_query_string(q) and not plain:
        # A query_string runs the cleaner's text, so its leaves are found there too: a `/`, `:`,
        # `[ ]`, `< >`, unpaired quote or parenthesis or dangling AND/OR the cleaner repaired made
        # the typed text differ from the text it ran, and every keyword was dropped (oxjob #4400:
        # `... OR "zzqx/zzqy interface"` counted 69, and 76 with the slash as a space).
        q = repaired_query_string_text(typed)
    rec = json.loads(keyword_record(q, plain=plain))
    return with_keywords(q, rec, base, text_fields), rec


def keyword_search_query(search_terms, base_query, search_type="default", with_fulltext=False,
                         skip_citation_boost=False, build_base=None):
    """Wrap a works text query (built with skip_citation_boost=True) in the keyword
    rule + keyword bonus, then the works citation boost.

    build_base(text): the text query for other terms, as base_query was built. A Boolean
    the builder splits around a wildcard or proximity operand (span_boolean_tree, oxjob
    #2860) runs no single query_string, so it is rebuilt the builder's way, each operand
    or group of plain operands with its own keyword rule (oxjob #2903)."""
    from core.search import (
        SearchOpenAlex, needs_intervals, normalize_search_input, span_boolean_query, span_boolean_tree,
    )

    base = base_query.to_dict() if hasattr(base_query, "to_dict") else base_query
    fields = text_fields_for(search_type, with_fulltext)
    groups = []
    try:
        tree = span_boolean_tree(normalize_search_input(search_terms)) if build_base else None
        if tree is None:
            body, rec = _keyword_rule(search_terms, base, fields, search_type == "exact")
            groups = keyword_groups(rec)
        else:
            def leaf(text, under_not):
                leaf_base = build_base(text)
                if needs_intervals(text):
                    return leaf_base
                leaf_body, rec = _keyword_rule(text, leaf_base.to_dict(), fields, search_type == "exact")
                if not under_not:  # a keyword the search excludes earns no bonus
                    groups.extend(keyword_groups(rec))
                return Q(leaf_body)

            body = span_boolean_query(tree, leaf).to_dict()
    except LookupFailed:
        body, groups = base, []
    query = Q(keyword_bonus_for_groups(body, groups))
    if skip_citation_boost:
        return query
    from core.search import works_citation_scaling

    return SearchOpenAlex.citation_boost_query(query, scaling_type=works_citation_scaling())
