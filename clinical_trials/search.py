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


def trial_search_query(terms):
    q = trial_text_query(terms, BROAD_FIELDS)
    by_number = registry_number_query(terms)
    return q | by_number if by_number is not None else q
