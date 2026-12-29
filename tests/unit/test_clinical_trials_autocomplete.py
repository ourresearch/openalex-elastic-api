"""What trial autocomplete asks Elasticsearch for (oxjob #3326): RECOVERY, SPRINT and "ARISTOTLE apixaban" were missing."""
from clinical_trials.search import TYPED_WORDS_MAX, trial_typed_query


def clauses(typed):
    body = trial_typed_query(typed).to_dict()["function_score"]
    assert body["functions"] == [{"field_value_factor": {"field": "cited_by_count", "modifier": "ln2p", "missing": 0}}]
    assert body["query"]["bool"]["minimum_should_match"] == 1
    return body["query"]["bool"]["should"]


def test_whole_acronym_lifts_its_trial():
    lift = [c["function_score"]["query"]["term"] for c in clauses("RECOVERY") if "function_score" in c]
    assert [t["acronym.lower"]["value"] for t in lift] == ["recovery"]


def test_each_word_may_match_another_field_and_the_last_is_unfinished():
    words = [c["bool"] for c in clauses("ARISTOTLE apix") if "bool" in c]
    assert [(m["multi_match"]["query"], m["multi_match"]["type"]) for m in words[0]["must"]] == [
        ("ARISTOTLE", "best_fields"), ("apix", "phrase_prefix")]
    assert words[0]["boost"] < 1   # a title typed as printed stays ahead


def test_a_long_paste_asks_only_for_the_phrase():
    assert [c for c in clauses("word " * (TYPED_WORDS_MAX + 1)) if "bool" in c] == []


def test_a_partial_registry_number_still_matches():
    assert {"prefix": {"registration_number.lower": {"value": "nct0113", "boost": 5}}} in clauses("NCT0113")
