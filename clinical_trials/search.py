"""Clinical-trials search (oxjob #3262, SCHEMA § 10): titles, acronym, registry numbers, conditions, interventions and
outcome measures. Each named field is searched as works search a title (every word, the phrase boosted); a registry
number typed whole finds its trial first."""
from elasticsearch_dsl import Q

from clinical_trials.contract import registry_lookup
from core.search import SearchOpenAlex

# The broad search (search=, text.search): each field with its weight. A title or acronym match outranks a match in
# a condition, an intervention or an outcome measure.
BROAD_FIELDS = [
    ("display_name", 3), ("acronym", 3), ("scientific_title", 1.5), ("alternate_titles", 1.5),
    ("conditions", 0.5), ("interventions.display_name", 0.5), ("interventions.other_names", 0.5),
    ("primary_outcomes.measure", 0.2), ("secondary_outcomes.measure", 0.1), ("other_outcomes.measure", 0.1),
]


def trial_text_query(terms, fields):
    """Any of `fields` [(es field, weight)] matches `terms`, scored by the best-weighted field that does."""
    clauses = []
    for field, weight in fields:
        q = SearchOpenAlex(search_terms=terms, primary_field=field).primary_match_query()
        clauses.append(Q("bool", must=[q], boost=weight))
    return Q("dis_max", queries=clauses, tie_breaker=0.1)


def registry_term(key, number, boost=None):
    """The term query for one registry number in `ids.<key>` (case-insensitive)."""
    value = number.lower() if boost is None else {"value": number.lower(), "boost": boost}
    return Q("term", **{f"ids.{key}.lower": value})


def registry_number_query(terms):
    """The trial a registry number names (`NCT01131676`, `nct:NCT01131676`), or None when the text isn't one."""
    found = registry_lookup(terms)
    if not found:
        return None
    key, number = found
    return registry_term(key, number, boost=100) | Q(
        "term", **{"registration_number.lower": {"value": number.lower(), "boost": 100}})


# The broad search's words may match in different fields (oxjob #3255, 22 Dec 2026, from #3860's check before launch):
# asking for every word inside ONE field found 43% of the trials ClinicalTrials.gov finds for 12 ordinary drug +
# condition searches ("semaglutide obesity"), and `ARISTOTLE apixaban` found nothing. Now each word must match some
# broad field (MeSH terms too), all of a hyphenated word's parts in the same field, so "SURMOUNT-1" stays narrow.
# A trial whose one field holds every word, the phrase boosted, still ranks first (the old query, as a should), and a
# query that is a trial's whole acronym lifts it by its citations, so RECOVERY or SPRINT comes first ("ARISTOTLE
# apixaban" wins by matching every word). Phrases, quotes,
# Booleans and wildcards keep the old query.
WORD_FIELDS = [f"{field}^{weight}" for field, weight in BROAD_FIELDS + [("mesh.descriptor_name", 0.5)]]
ACRONYM_BOOST = 60


def _acronym_boosts(terms):
    out = []
    for word in [terms]:   # the whole query only: per word, ATTACK led "heart attack" (#3860, 22 Dec)
        exact = Q("term", **{"acronym.lower": {"value": word.lower(), "boost": ACRONYM_BOOST}})
        out.append(Q("function_score", query=exact, boost_mode="multiply", functions=[
            {"field_value_factor": {"field": "cited_by_count", "modifier": "log1p", "missing": 0}}]))
    return out


def broad_text_query(terms):
    """search= and text.search on trials: every word somewhere in the broad fields (see WORD_FIELDS above)."""
    plain = SearchOpenAlex(search_terms=terms)
    words = terms.split()
    if plain.is_boolean_search() or plain.has_phrase() or plain.has_wildcard() or not words:
        return trial_text_query(terms, BROAD_FIELDS)
    must = [Q("multi_match", query=w, fields=WORD_FIELDS, type="best_fields", operator="and", tie_breaker=0.1)
            for w in words]
    return Q("bool", must=must, should=[trial_text_query(terms, BROAD_FIELDS), *_acronym_boosts(terms)])


# Autocomplete (oxjob #3326, 29 Dec 2026). Phrase prefixes scored by text alone ranked short titles first: RECOVERY, SPRINT
# and "ARISTOTLE apixaban" weren't in the ten. Now a whole-query acronym lifts its trial as in search, every typed word (the
# last one unfinished) may match in a different title field, at a low weight so a title typed as printed stays ahead, and
# citations multiply the score. Of 300 cited trials, their acronym's first 5 letters show 210 (was 126).
TYPED_FIELDS = ["display_name^3", "acronym^3", "scientific_title", "alternate_titles"]
TYPED_WORDS_MAX = 20


def trial_typed_query(typed):
    """Trials for what a person has typed so far: title, acronym or the start of a registry number."""
    should = [
        Q("match_phrase_prefix", display_name={"query": typed, "boost": 3}),
        Q("match_phrase_prefix", acronym={"query": typed, "boost": 3}),
        Q("match_phrase_prefix", scientific_title={"query": typed}),
        Q("prefix", **{"registration_number.lower": {"value": typed.lower(), "boost": 5}}),
        *_acronym_boosts(typed),
    ]
    *whole, last = typed.split()
    if len(whole) < TYPED_WORDS_MAX:
        must = [Q("multi_match", query=w, fields=TYPED_FIELDS, type="best_fields", operator="and") for w in whole]
        must.append(Q("multi_match", query=last, fields=TYPED_FIELDS, type="phrase_prefix"))
        should.append(Q("bool", must=must, boost=0.1))
    return Q("function_score", query=Q("bool", should=should, minimum_should_match=1), boost_mode="multiply", functions=[
        {"field_value_factor": {"field": "cited_by_count", "modifier": "ln2p", "missing": 0}}])


def trial_search_query(terms):
    q = broad_text_query(terms)
    by_number = registry_number_query(terms)
    return q | by_number if by_number is not None else q
