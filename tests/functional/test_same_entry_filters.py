"""Two filters on fields of one list match only when ONE entry has both (clinical trials SCHEMA § 10, oxjob #3262).

The index maps the trials' lists and works' clinical_trials as nested with include_in_root. A filter alone reads the
root copies, as before; two or more fields of one list, in a URL's filter= or an OQL "and", become one nested query.
`matches` below reads a query the way Elasticsearch does, so the false match the root copies gave is pinned on a doc.
"""
import pytest
from elasticsearch_dsl import Search

from clinical_trials.fields import fields_dict as trial_fields
from core import release_gate
from core.filter import filter_records
from core.group_by.buckets import ENTRY_KEY, create_group_by_buckets, scope_bucket_key
from core.group_by.utils import get_bucket_keys
from core.utils import map_filter_params
from query_translation.oqo import OQO, BranchFilter, GroupBy, LeafFilter
from query_translation.oqo_to_es import filters_on_lists, oqo_to_q
from works.fields import fields_dict as work_fields

A = "https://openalex.org/A5060633277"
R1, R2 = "https://openalex.org/R1000112421", "https://openalex.org/R1000169660"
PI = "https://openalex.org/contributor-roles/principal-investigator"
CHAIR = "https://openalex.org/contributor-roles/study-chair"


@pytest.fixture(autouse=True)
def works_side_public(monkeypatch):
    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_WORKS_PUBLIC", True)


def url_query(fields_dict, filters):
    return filter_records(fields_dict, map_filter_params(filters), Search()).to_dict()["query"]["bool"]["filter"]


def oql_query(get_rows, fields_dict, *rows):
    return oqo_to_q(OQO(get_rows=get_rows, filter_rows=list(rows)), fields_dict).to_dict()


def nested(path, *clauses):
    return {"nested": {"path": path, "query": {"bool": {"filter": list(clauses)}}}}


def term(field, value):
    return {"term": {f"{field}.lower": value}}


def reports(value):
    return {"term": {"clinical_trials.reports_results": value}}


def matches(q, doc, entry=None):
    """Does `q` match `doc` (the root, with every list's fields copied up) or, inside a nested query, one entry?"""
    (kind, body), = q.items()
    if kind == "nested":
        return any(matches(body["query"], doc, e) for e in doc[body["path"]])
    if kind == "bool":
        return (all(matches(c, doc, entry) for c in body.get("filter", []) + body.get("must", []))
                and not any(matches(c, doc, entry) for c in body.get("must_not", []))
                and (not body.get("should") or any(matches(c, doc, entry) for c in body["should"])))
    field, value = (body["field"], None) if kind == "exists" else next(iter(body.items()))
    path, rest = field.removesuffix(".lower").split(".", 1)
    rows = [entry] if entry else doc[path]
    if kind == "exists":
        return any(r.get(rest) is not None for r in rows)
    held = {str(r.get(rest)) for r in rows}
    return bool(held & {str(v) for v in (value if kind == "terms" else [value])})


# --- works: the results papers of one trial ------------------------------------------------------------------------

CITES_R1_REPORTS_R2 = {"clinical_trials": [{"id": R1, "reports_results": "false", "registration_numbers": "NCT01131676"},
                                           {"id": R2, "reports_results": "true"}]}
REPORTS_R1 = {"clinical_trials": [{"id": R1, "reports_results": "true"}]}


def test_a_trial_and_its_results_match_within_one_entry():
    q = url_query(work_fields, "clinical_trials.id:R1000112421,clinical_trials.reports_results:true")
    assert q == [nested("clinical_trials", term("clinical_trials.id", R1), reports("true"))]
    assert not matches(q[0], CITES_R1_REPORTS_R2)   # the root copies match it: it cites R1, and reports a trial's results
    assert matches(q[0], REPORTS_R1)
    root = {"bool": {"filter": [term("clinical_trials.id", R1), reports("true")]}}
    assert matches(root, CITES_R1_REPORTS_R2)        # what the same filters would read on the root copies
    (cites,) = url_query(work_fields, "clinical_trials.id:R1000112421,clinical_trials.reports_results:false")
    assert matches(cites, CITES_R1_REPORTS_R2) and not matches(cites, REPORTS_R1)


def test_negations_and_registration_numbers_hold_within_the_entry():
    q = url_query(work_fields, "clinical_trials.id:!R1000112421,clinical_trials.reports_results:true,"
                               "clinical_trials.registration_numbers:NCT01131676,publication_year:2015")
    assert q[0] == {"term": {"publication_year": "2015"}}   # other filters stay where they were
    assert q[1] == nested("clinical_trials", {"bool": {"must_not": [term("clinical_trials.id", R1)]}}, reports("true"),
                          term("clinical_trials.registration_numbers", "NCT01131676"))
    assert not matches(q[1], CITES_R1_REPORTS_R2)


def test_one_field_of_a_list_reads_the_root_copies_as_before():
    assert url_query(work_fields, "clinical_trials.id:R1000112421") == [term("clinical_trials.id", R1)]
    # the same field twice: a work that reports one trial and only cites another (an entry says yes or no, never both)
    both = url_query(work_fields, "clinical_trials.reports_results:true,clinical_trials.reports_results:false")
    assert both == [reports("true"), reports("false")] and all(matches(q, CITES_R1_REPORTS_R2) for q in both)
    # a yes/no about the whole list is never grouped
    assert url_query(work_fields, "has_clinical_trials:true,clinical_trials.reports_results:true") == [
        {"exists": {"field": "clinical_trials.reports_results"}}, reports("true")]


# --- trials: one investigator in one role ---------------------------------------------------------------------------

PI_NOT_CHAIR = {"investigators": [{"author.id": A, "contributor_roles.id": PI},
                                  {"author.id": "https://openalex.org/A1", "contributor_roles.id": CHAIR}]}


@pytest.mark.parametrize("author", ["investigators.author.id", "author.id"])   # the works-style alias too
def test_an_investigator_and_a_role_match_within_one_investigator(author):
    q = url_query(trial_fields, f"{author}:A5060633277,investigators.contributor_roles.id:study-chair")
    assert q == [nested("investigators", term("investigators.author.id", A), term("investigators.contributor_roles.id", CHAIR))]
    assert not matches(q[0], PI_NOT_CHAIR)   # live 11 Dec: 15 trials by the root copies, 0 within one investigator


def test_two_names_of_one_field_are_one_field():
    # author.id is investigators.author.id: trials with both people, on the root copies, not one investigator who is both
    q = url_query(trial_fields, "author.id:A5060633277,investigators.author.id:A5000000001")
    assert len(q) == 2 and "nested" not in str(q)   # (a merged-away id may widen to terms: merged_ids)


def test_each_list_is_its_own_entry_and_or_values_stay_inside():
    q = url_query(trial_fields, "investigators.institutions.id:I136199984|I27837315,investigators.author.id:A5060633277,"
                                "sites.country_code:US")
    assert q == [nested("investigators", {"terms": {"investigators.institutions.id.lower": [
        "https://openalex.org/I136199984", "https://openalex.org/I27837315"]}}, term("investigators.author.id", A)),
        term("sites.country_code", "US")]


def test_every_nested_list_the_contract_marks_groups():
    for path, a, b in [("sites", "sites.institution.country_code:US", "sites.institution.type:education"),
                       ("institutions", "institutions.country_code:US", "institutions.type:company"),
                       ("registrations", "registrations.registration_number:NCT01131676", "registrations.status.id:completed"),
                       ("investigators", "investigators.countries:US", "investigators.contributor_roles.id:study-chair")]:
        (q,) = url_query(trial_fields, f"{a},{b}")
        assert q["nested"]["path"] == path


# --- OQL: the same within an "and", never across an "or" ------------------------------------------------------------

def test_oql_and_matches_within_one_entry():
    rows = [LeafFilter("clinical_trials.id", R1), LeafFilter("clinical_trials.reports_results", True)]
    want = nested("clinical_trials", term("clinical_trials.id", R1), reports("true"))
    assert oql_query("works", work_fields, *rows) == want
    assert oql_query("works", work_fields, BranchFilter("and", rows)) == want
    negated = oql_query("works", work_fields, BranchFilter("and", rows, is_negated=True))
    assert negated == {"bool": {"must_not": [want]}}
    either = oql_query("works", work_fields, BranchFilter("or", rows))
    assert "nested" not in str(either)


def test_oql_trials_investigator_in_a_role():
    q = oql_query("clinical-trials", trial_fields, LeafFilter("investigators.author.id", A),
                  LeafFilter("investigators.contributor_roles.id", "study-chair"), LeafFilter("phases", 3))
    assert q["bool"]["must"][1] == nested("investigators", term("investigators.author.id", A),
                                          term("investigators.contributor_roles.id", CHAIR))
    assert "nested" not in str(q["bool"]["must"][0])


def test_an_oql_or_of_values_on_a_list_is_one_piece_of_it():
    # "institution is I1 or I2" is one filter, as the URL's I1|I2 is: the investigator must have one of them
    either = BranchFilter("or", [LeafFilter("investigators.institutions.id", "I136199984"),
                                 LeafFilter("investigators.institutions.id", "I27837315")])
    q = oql_query("clinical-trials", trial_fields, either, LeafFilter("investigators.author.id", A))
    assert q["nested"]["path"] == "investigators"
    assert len(q["nested"]["query"]["bool"]["filter"]) == 2 and "should" in str(q["nested"]["query"]["bool"]["filter"][0])


# --- group_by: a group on a list the request filters counts the entries the filters match ---------------------------

GROUP_KEY = get_bucket_keys("investigators.contributor_roles.id")["default"]


def group_aggs(fields_dict, group_by, filters, sort=None, include_unknown=False, cursor=None):
    params = {"per_page": 200, "cursor": cursor, "q": None, "sort": sort, "filters": map_filter_params(filters)}
    return create_group_by_buckets(fields_dict, group_by, include_unknown, Search(), params).to_dict()["aggs"]


def role_groups(aggs, docs):
    """The group_by this aggregation answers on `docs`, as Elasticsearch does: {role: trials}."""
    within = aggs[scope_bucket_key("investigators.contributor_roles.id")]
    entry_q = within["aggs"][ENTRY_KEY]["filter"]
    counts = {}
    for doc in docs:
        roles = {e["contributor_roles.id"] for e in doc["investigators"] if matches(entry_q, doc, e)}
        for role in roles:
            counts[role] = counts.get(role, 0) + 1
    return counts


def test_a_group_counts_only_the_entries_the_filters_match():
    aggs = group_aggs(trial_fields, "investigators.contributor_roles.id", "investigators.author.id:A5060633277")
    within = aggs[scope_bucket_key("investigators.contributor_roles.id")]
    assert within["nested"] == {"path": "investigators"}
    assert within["aggs"][ENTRY_KEY]["filter"] == {"bool": {"filter": [term("investigators.author.id", A)]}}
    terms = within["aggs"][ENTRY_KEY]["aggs"][GROUP_KEY]
    assert terms["aggs"] == {"inner": {"reverse_nested": {}}}   # trials, not investigators
    assert terms["terms"]["order"] == [{"inner": "desc"}, {"_key": "asc"}]
    # live 11 Dec: "study-chair 15" before, while clicking it gave 0 trials; now no study-chair group
    assert role_groups(aggs, [PI_NOT_CHAIR] * 15) == {PI: 15}


def test_groups_read_back_as_records():
    from elasticsearch_dsl.response import Response
    from core.group_by.results import get_default_group_by_results
    s = Search()
    key = scope_bucket_key("investigators.contributor_roles.id")
    raw = {"hits": {"total": {"value": 20, "relation": "eq"}, "hits": []}, "took": 1, "aggregations": {key: {
        "doc_count": 31, ENTRY_KEY: {"doc_count": 25, GROUP_KEY: {"buckets": [
            {"key": PI, "doc_count": 25, "inner": {"doc_count": 20}}]}}}}}
    got = get_default_group_by_results("investigators.contributor_roles.id", Response(s, raw), "clinical-trials")
    assert [(g["key"], g["count"] if "count" in g else g["doc_count"]) for g in got] == [(PI, 20)]


def test_groups_stay_as_before_without_another_field_of_the_list():
    for filters in (None, "phases:3", "investigators.contributor_roles.id:study-chair", "sites.country_code:FR"):
        aggs = group_aggs(trial_fields, "investigators.contributor_roles.id", filters)
        assert list(aggs) == [GROUP_KEY], filters
    # a metric of the records (a mean of cited_by_count) is not one of the entries: as before
    aggs = group_aggs(trial_fields, "investigators.contributor_roles.id", "investigators.countries:FR",
                      sort={"cited_by_count.mean": "desc"})
    assert list(aggs) == [GROUP_KEY]


def test_key_sorts_and_unknown_keep_their_shape_within_entries():
    aggs = group_aggs(trial_fields, "investigators.contributor_roles.id", "investigators.countries:FR",
                      sort={"key": "asc"}, include_unknown=True)
    terms = aggs[scope_bucket_key("investigators.contributor_roles.id")]["aggs"][ENTRY_KEY]["aggs"][
        GROUP_KEY]
    assert terms["terms"]["order"] == {"_key": "asc"} and "missing" in terms["terms"]


# --- group_by a yes/no of the entry: among the works that cite R1, the ones that report R1's results ----------------

YES_NO = "clinical_trials.reports_results"


def yes_no_groups(aggs, docs):
    (agg,) = aggs.values()
    return {key: sum(matches(q, doc) for doc in docs) for key, q in agg["filters"]["filters"].items()}


def test_reports_results_groups_are_its_two_filters():
    aggs = group_aggs(work_fields, YES_NO, "publication_year:2015")
    assert aggs == {"groupby_clinical_trials_reports_results": {"filters": {"filters": {
        "true": reports("true"), "false": reports("false")}}}}
    assert yes_no_groups(aggs, [CITES_R1_REPORTS_R2, REPORTS_R1]) == {"true": 2, "false": 1}   # one work is in both


@pytest.mark.parametrize("sort", [None, {"cited_by_count.mean": "desc"}])
def test_reports_results_groups_split_one_trials_papers(sort):
    aggs = group_aggs(work_fields, YES_NO, "clinical_trials.id:R1000112421", sort=sort)
    # on the root copies the first paper was also in "true", for the other trial it reports
    assert yes_no_groups(aggs, [CITES_R1_REPORTS_R2, REPORTS_R1]) == {"true": 1, "false": 1}
    for value in ("true", "false"):   # a group is what clicking it filters to
        (clicked,) = url_query(work_fields, f"clinical_trials.id:R1000112421,{YES_NO}:{value}")
        assert [matches(clicked, d) for d in (CITES_R1_REPORTS_R2, REPORTS_R1)] == [
            matches(aggs["groupby_clinical_trials_reports_results"]["filters"]["filters"][value], d)
            for d in (CITES_R1_REPORTS_R2, REPORTS_R1)]


# --- OQL groups read the entry its own filters match, as the URL's do ----------------------------------------------

def oql_group_aggs(get_rows, fields_dict, group_by, *rows):
    oqo = OQO(get_rows=get_rows, filter_rows=list(rows))
    params = {"per_page": 200, "cursor": None, "q": None, "sort": None, "filters": None,
              "_oqo_on_lists": filters_on_lists(oqo, fields_dict)}
    return create_group_by_buckets(fields_dict, group_by, False, Search(), params).to_dict()["aggs"]


def test_an_oql_group_counts_within_the_entry_too():
    """Live 13 Dec: one investigator's trials grouped by role said 17 as study chair in OQL, 0 as a URL."""
    role = "investigators.contributor_roles.id"
    leaf = LeafFilter("investigators.author.id", A)
    want = group_aggs(trial_fields, role, "investigators.author.id:A5060633277")
    for rows in ([leaf], [leaf, LeafFilter("phases", 3)], [BranchFilter("and", [leaf, LeafFilter("phases", 3)])]):
        assert oql_group_aggs("clinical-trials", trial_fields, role, *rows) == want
    assert list(oql_group_aggs("clinical-trials", trial_fields, role, LeafFilter("phases", 3))) == [GROUP_KEY]
    assert oql_group_aggs("works", work_fields, YES_NO, LeafFilter("clinical_trials.id", R1)) == group_aggs(
        work_fields, YES_NO, "clinical_trials.id:R1000112421")


def test_an_oql_calculation_splits_one_trials_papers():
    from query_translation.analytics import build_level
    oqo = OQO(get_rows="works", filter_rows=[LeafFilter("clinical_trials.id", R1)], group_by=[GroupBy(YES_NO)])
    level = build_level(0, oqo.group_by[0], oqo, work_fields, "works-v43")
    assert level.agg == group_aggs(work_fields, YES_NO, "clinical_trials.id:R1000112421")[
        "groupby_clinical_trials_reports_results"]


def test_conditions_inside_an_entry_hold_no_nested_query_on_its_list():
    """Elasticsearch doesn't match a nested query inside one on the same path: "(a and b) or (c and d)" beside a third
    condition on the list counted 1 trial where the same conditions as a URL give 0 (live 13 Dec)."""
    def one(role):
        return BranchFilter("and", [LeafFilter("investigators.contributor_roles.id", role),
                                    LeafFilter("investigators.author.id", A)])
    either = BranchFilter("or", [one("study-chair"), one("principal-investigator")])
    alone = oql_query("clinical-trials", trial_fields, either)
    assert str(alone).count("'nested'") == 2                      # two entries may each satisfy a side
    q = oql_query("clinical-trials", trial_fields, LeafFilter("investigators.countries", "US"), either)
    assert str(q).count("'nested'") == 1 and q["nested"]["path"] == "investigators"
    assert str(q).count("must_not") == 0 and str(q).count(A) == 2


def test_not_both_stays_about_the_whole_record_beside_another_filter():
    """"not (trial R1 and reports results)" leaves out a paper that reports R1's results. Adding "and trial R2" must not
    let it back in through its R2 entry."""
    both = BranchFilter("and", [LeafFilter("clinical_trials.id", R1), LeafFilter(YES_NO, True)], is_negated=True)
    reports_r1_cites_r2 = {"clinical_trials": [{"id": R1, "reports_results": "true"}, {"id": R2, "reports_results": "false"}]}
    cites_both = {"clinical_trials": [{"id": R1, "reports_results": "false"}, {"id": R2, "reports_results": "false"}]}
    r2, r3 = (LeafFilter("clinical_trials.id", r) for r in (R2, R2.replace("169660", "169661")))
    for rows in ([both], [both, r2], [BranchFilter("or", [both, r3]), r2]):
        q = oql_query("works", work_fields, *rows)
        assert [matches(q, d) for d in (reports_r1_cites_r2, cites_both)] == [False, True], rows


ROLE = "investigators.contributor_roles.id"


@pytest.mark.parametrize("entity, fields_dict, rows, columns, ok", [
    ("clinical-trials", trial_fields, [LeafFilter("phases", 3)], [ROLE], True),
    ("clinical-trials", trial_fields, [LeafFilter("investigators.author.id", A)], ["status.id"], True),
    ("clinical-trials", trial_fields, [LeafFilter("investigators.author.id", A)], [ROLE], False),
    ("clinical-trials", trial_fields, [], [ROLE, "investigators.countries"], False),
    ("clinical-trials", trial_fields, [], [ROLE, "status.id"], True),
    ("clinical-trials", trial_fields, [], ["lead_sponsor.id"], False),
    ("works", work_fields, [LeafFilter(YES_NO, True)], ["clinical_trials.id"], False),
    ("works", work_fields, [], ["clinical_trials.id", YES_NO], False),
    ("works", work_fields, [LeafFilter("clinical_trials.id", R1)], [YES_NO, "publication_year"], True),
])
def test_a_calculation_never_splits_across_entries(entity, fields_dict, rows, columns, ok):
    from query_translation.analytics import AnalyticsError, build_level
    oqo = OQO(get_rows=entity, filter_rows=rows, group_by=[GroupBy(c) for c in columns])
    build = lambda: [build_level(i, g, oqo, fields_dict, entity) for i, g in enumerate(oqo.group_by)]  # noqa: E731
    if ok:
        assert len(build()) == len(columns)
    else:
        with pytest.raises(AnalyticsError, match="isn't available"):
            build()
