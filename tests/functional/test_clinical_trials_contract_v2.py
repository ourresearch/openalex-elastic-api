"""Clinical trials, schema contract v2 (oxjob #3262; SCHEMA §§ 1, 3, 10, 12, 14).

v2 has no fixed lists of words: phases and masking are numbers 0-4, secondary_ids plain strings, and the sponsors are
one list with the lead labelled is_lead (no lead_sponsor field, as works have no first-author field). The lead's
filters read the sponsors entry with is_lead; a removed registry-copy work names the trial it became.
"""
import pytest
from elasticsearch_dsl import AttrDict

from clinical_trials.fields import fields_dict
from core import release_gate
from core.exceptions import APIQueryParamsError
from core.group_by.buckets import ENTRY_KEY, scope_bucket_key
from query_translation.oqo import LeafFilter
from tests.functional.test_clinical_trials_gate import NOT_RECOGNIZED, hidden  # noqa: F401 (a fixture)
from tests.functional.test_same_entry_filters import group_aggs, matches, nested, oql_query, term, url_query

I1, I2 = "https://openalex.org/I4210143934", "https://openalex.org/I27837315"
LEAD = {"term": {"sponsors.is_lead": True}}
# I1 leads; I2, a company, collaborates
I1_LEADS = {"sponsors": [{"institution.id": I1, "institution.type": "education", "institution.country_code": "DE",
                          "is_lead": True},
                         {"institution.id": I2, "institution.type": "company", "institution.country_code": "US",
                          "is_lead": False}]}


def test_lead_sponsor_id_reads_the_lead_entry_alone():
    q = url_query(fields_dict, "lead_sponsor.id:I4210143934")
    assert q == [{"nested": {"path": "sponsors", "query": {"bool": {"filter": [
        LEAD, {"term": {"sponsors.institution.id.lower": I1}}]}}}}]
    assert matches(q[0], I1_LEADS)
    assert not matches(url_query(fields_dict, "lead_sponsor.id:I27837315")[0], I1_LEADS)   # a collaborator, not the lead
    assert matches(url_query(fields_dict, "sponsors.institution.id:I27837315")[0], I1_LEADS)   # any sponsor


def test_lead_sponsor_type_is_industry_led():
    q = url_query(fields_dict, "lead_sponsor.type:company")
    assert q == [nested("sponsors", LEAD, term("sponsors.institution.type", "company"))]
    assert not matches(q[0], I1_LEADS)
    assert matches(url_query(fields_dict, "lead_sponsor.type:education")[0], I1_LEADS)
    either = url_query(fields_dict, "lead_sponsor.type:company|education")[0]
    assert either["nested"]["path"] == "sponsors" and LEAD in either["nested"]["query"]["bool"]["filter"]
    assert matches(either, I1_LEADS)
    assert matches(url_query(fields_dict, "lead_sponsor.type:!company")[0], I1_LEADS)   # the lead isn't one


@pytest.mark.parametrize("value", ["!company", "null"])
def test_a_not_is_of_the_lead(value):
    """The complement of the positive filter, as OQL's "is not" reads: a trial with no lead sponsor isn't
    industry-led, and has no lead type."""
    positive = {"!company": "lead_sponsor.type:company", "null": "lead_sponsor.type:!null"}[value]
    q = url_query(fields_dict, f"lead_sponsor.type:{value}")[0]
    assert q == {"bool": {"must_not": url_query(fields_dict, positive)}}
    assert matches(q, {"sponsors": []})


def test_a_sponsor_with_no_lead_stated_is_never_the_lead():
    """is_lead is null when a registry lists sponsors without saying which leads (contract v2.1): never by position."""
    unstated = {"sponsors": [{"institution.id": I1, "institution.type": "company", "is_lead": None}]}
    assert not matches(url_query(fields_dict, "lead_sponsor.type:company")[0], unstated)
    assert not matches(url_query(fields_dict, f"lead_sponsor.id:{I1}")[0], unstated)
    assert matches(url_query(fields_dict, "lead_sponsor.type:!company")[0], unstated)   # not industry-led as stated
    assert matches(url_query(fields_dict, "sponsors.institution.type:company")[0], unstated)


def test_lead_filters_never_join_other_sponsor_filters():
    """One lead a trial: lead_sponsor.* stays its own nested query; sponsors.* means any sponsor, as before."""
    q = url_query(fields_dict, "lead_sponsor.type:education,sponsors.institution.country_code:US")
    assert len(q) == 2 and {"nested"} == set(q[0]) and "nested" not in str(q[1])
    assert all(matches(piece, I1_LEADS) for piece in q)


def test_two_sponsor_fields_match_within_one_sponsor():
    """sponsors is nested: the lead flag and an institution match in one entry, as investigators' do."""
    q = url_query(fields_dict, "sponsors.is_lead:true,sponsors.institution.id:I27837315")
    assert len(q) == 1 and q[0]["nested"]["path"] == "sponsors"
    assert not matches(q[0], I1_LEADS)


def test_oql_reads_the_lead_sponsor():
    q = oql_query("clinical-trials", fields_dict, LeafFilter("lead_sponsor.type", "company"))
    assert q == nested("sponsors", LEAD, term("sponsors.institution.type", "company"))


def test_a_group_by_lead_sponsor_counts_the_lead_alone():
    for group_by in ("lead_sponsor.type", "lead_sponsor.id"):
        within = group_aggs(fields_dict, group_by, "sponsors.institution.country_code:US")[scope_bucket_key(group_by)]
        assert within["nested"] == {"path": "sponsors"}
        assert within["aggs"][ENTRY_KEY]["filter"] == LEAD        # the lead entry, whatever else is filtered
        terms = within["aggs"][ENTRY_KEY]["aggs"]
        field = {"lead_sponsor.type": "sponsors.institution.type", "lead_sponsor.id": "sponsors.institution.id"}
        assert next(iter(terms.values()))["terms"]["field"] == field[group_by]
        assert "inner" in next(iter(terms.values()))["aggs"]      # counts trials, not entries


def test_a_group_by_lead_sponsor_refuses_what_it_cant_count():
    with pytest.raises(APIQueryParamsError):
        group_aggs(fields_dict, "lead_sponsor.type", None, cursor="*")
    from core.group_by.buckets import _reject_unsupported_nested_field
    with pytest.raises(APIQueryParamsError):           # group_by=lead_sponsor.type,phases would count every sponsor
        _reject_unsupported_nested_field(fields_dict["lead_sponsor.type"])


@pytest.mark.parametrize("param", ["phases", "masking"])
def test_phase_and_masking_are_numbers(param):
    assert url_query(fields_dict, f"{param}:3") == [{"term": {param: "3"}}]
    assert url_query(fields_dict, f"{param}:>1") == [{"range": {param: {"gt": 1.0}}}]
    from core.validate import group_by_rejection
    assert not group_by_rejection(fields_dict[param])


def test_is_masked_is_the_yes_no_blinding_filter():
    """is_masked (v2.2): any blinding, across registries that count masked parties differently; null when unstated."""
    from core.fields import BooleanField

    field = fields_dict["is_masked"]
    assert isinstance(field, BooleanField) and field.nested_path is None
    assert url_query(fields_dict, "is_masked:true")[0] == {"term": {"is_masked": "true"}}


def test_v1_words_are_gone():
    gone = {"phases.id", "design_details.masking", "lead_sponsor.institution.id", "collaborators.institution.id",
            "registration_works", "registration_works_count", "institutions.roles", "arms.type", "secondary_ids.id",
            "lead_sponsor.raw_institution_name.search", "collaborators.raw_institution_name.search"}
    assert gone & set(fields_dict) == set()
    assert {"secondary_ids", "secondary_ids.search", "sponsors.raw_institution_name.search", "has_content.markdown",
            "registrations.license", "sponsors.institution.id", "lead_sponsor.id", "lead_sponsor.type"} <= set(fields_dict)


def test_secondary_ids_filter_exactly_and_search_as_text():
    assert url_query(fields_dict, "secondary_ids:1245.25") == [{"term": {"secondary_ids.lower": "1245.25"}}]
    from core.validate import group_by_rejection
    assert group_by_rejection(fields_dict["secondary_ids"])      # text as well as keyword: no groups


# --- /trial-phases and the registration link type are retired (SCHEMA § 14) ---------------------------------------

@pytest.mark.parametrize("public", [False, True])
@pytest.mark.parametrize("path", ["/trial-phases", "/trial-phases/phase-3"])
def test_trial_phases_answer_as_an_unknown_path_for_everyone(client, hidden, monkeypatch, path, public):
    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_PUBLIC", public)
    r = client.get(path, headers={"Authorization": "Bearer admin-key"})
    assert r.status_code == 404 and r.get_json() == NOT_RECOGNIZED


def test_a_work_lists_a_trial_once_and_says_whether_it_reports_its_results():
    """v3 dropped the link types: no kind of link to a trial is a value of /link-types (SCHEMA § 5.1)."""
    from clinical_trials.contract import CONTRACT
    from core.entities import get_entity_type

    works_side = {r["path"]: r for r in CONTRACT["works_side"]}
    assert [p.split(".")[-1] for p in works_side if p.startswith("works.clinical_trials[]")] == [
        "id", "registration_numbers", "reports_results"]
    yes_no = works_side["works.clinical_trials[].reports_results"]
    assert (yes_no["type"], yes_no["nullable"], yes_no["filter"], yes_no["group_by"]) == ("boolean", False, True, True)
    assert set(release_gate.HIDDEN_VALUES) == {"contributor-roles"}
    assert not {"results", "protocol"} & {v["id"].split("/")[-1] for v in get_entity_type("link-types").values}
    assert {"protocol_works", "protocol_works_count"} & set(fields_dict) == set()
    assert {"results_works", "referenced_works"} <= {p for p, f in fields_dict.items()
                                                    if getattr(f, "entity_type", None) == "works"}


# --- v3: the two lists are ClinicalTrials.gov's own ----------------------------------------------------------------

def test_the_lists_serve_the_contracts_values(client, monkeypatch):
    from clinical_trials import vocabularies

    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_PUBLIC", True)
    monkeypatch.setattr(vocabularies, "_counts", lambda vocab: {"https://openalex.org/intervention-types/biological": 7})
    statuses = client.get("/trial-statuses").get_json()
    assert [r["id"].rsplit("/", 1)[-1] for r in statuses["results"]] == [
        "not-yet-recruiting", "recruiting", "enrolling-by-invitation", "active-not-recruiting", "suspended",
        "terminated", "completed", "withdrawn"]
    types = client.get("/intervention-types").get_json()["results"]
    assert len(types) == 11
    assert {"Biological/Vaccine", "Procedure/Surgery", "Dietary Supplement", "Combination Product",
            "Diagnostic Test"} <= {r["display_name"] for r in types}
    biological = client.get("/intervention-types/biological").get_json()
    assert biological["clinical_trials_count"] == 7
    levels = {"exact", "close", "broad", "narrow", "related"}
    for row in statuses["results"] + types:
        assert row["description"] and row["standard_terms"]
        for t in row["standard_terms"]:
            assert set(t) == {"vocabulary", "term", "url", "match"} and t["match"] in levels


def test_no_treatment_has_a_type():
    """interventions.type.id:null is the trials where NO treatment has a type, trials with no treatments included
    (contract v3): never one typed and one untyped treatment."""
    q = url_query(fields_dict, "interventions.type.id:null")
    assert q == [{"bool": {"must_not": [{"exists": {"field": "interventions.type.id.lower"}}]}}]
    drug = {"type.id": "https://openalex.org/intervention-types/drug"}
    assert matches(q[0], {"interventions": []})
    assert matches(q[0], {"interventions": [{"type.id": None}]})
    assert not matches(q[0], {"interventions": [drug, {"type.id": None}]})
    assert oql_query("clinical-trials", fields_dict, LeafFilter("interventions.type.id", None)) == q[0]
    # a trial is in a type's filter when any of its treatments has it
    assert matches(url_query(fields_dict, "interventions.type.id:drug")[0], {"interventions": [{"type.id": None}, drug]})


@pytest.mark.parametrize("count", ["primary_outcomes_count", "secondary_outcomes_count", "other_outcomes_count"])
def test_outcomes_nobody_read_are_unknown_never_zero(count):
    """Null when the primary registration isn't ClinicalTrials.gov's, whose outcomes are the only ones read (contract
    v3): the record says null, :null finds it, and neither :0 nor a range does (Elasticsearch matches no null)."""
    from clinical_trials.schemas import ClinicalTrialsSchema
    schema = ClinicalTrialsSchema(context={"display_relevance": False})
    for held in ({count: None}, {}):
        assert schema.dump(AttrDict({"id": "https://openalex.org/R1", "meta": {"score": None}, **held}))[count] is None
    assert url_query(fields_dict, f"{count}:null") == [{"bool": {"must_not": [{"exists": {"field": count}}]}}]
    assert url_query(fields_dict, f"{count}:!null") == [{"exists": {"field": count}}]
    assert url_query(fields_dict, f"{count}:0") == [{"term": {count: "0"}}]
    assert url_query(fields_dict, f"{count}:<1") == [{"range": {count: {"lt": 1.0}}}]
    assert oql_query("clinical-trials", fields_dict, LeafFilter(count, None)) == {"bool": {"must_not": [{"exists": {"field": count}}]}}


# --- a removed registry-copy work names its trial (SCHEMA § 1) ----------------------------------------------------

@pytest.fixture
def copy_became(monkeypatch):
    from clinical_trials import views
    from ids import views as ids_views

    monkeypatch.setattr(views, "trial_of_registry_copy", {"https://openalex.org/W4211063877": "R1000112421",
                                                           "https://doi.org/10.31525/ct1-nct01131676": "R1000112421",
                                                           }.get)
    monkeypatch.setattr(ids_views, "Search", FakeSearch)
    monkeypatch.setattr(ids_views, "redirect_if_merged", lambda *a: None)
    monkeypatch.setattr(ids_views.lakebase, "should_route", lambda request: False)


class FakeSearch:
    """A Search that finds nothing (a removed work), or fails as a missing index does."""
    error = None

    def __init__(self, *args, **kwargs):
        pass

    def filter(self, *args, **kwargs):
        return self

    query = sort = filter

    def params(self, **kwargs):
        return self

    def execute(self):
        if self.error:
            raise self.error
        return []


@pytest.mark.parametrize("path", ["/works/W4211063877", "/entities/works/W4211063877"])
def test_a_removed_registry_copy_names_its_trial(client, monkeypatch, copy_became, path):
    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_PUBLIC", True)
    r = client.get(path)
    assert r.status_code == 404
    body = r.get_json()
    assert body["clinical_trial_id"] == "https://openalex.org/R1000112421"
    assert "is now the clinical trial R1000112421" in body["message"]
    assert "https://api.openalex.org/clinical-trials/R1000112421" in body["message"]


@pytest.mark.parametrize("form", ["doi:10.31525/ct1-nct01131676", "https://doi.org/10.31525/CT1-NCT01131676",
                                  "10.31525/ct1-nct01131676", "doi:10.31525/ct1-nct01131676,"])
def test_a_registry_copys_doi_names_its_trial(client, monkeypatch, copy_became, form):
    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_PUBLIC", True)
    r = client.get(f"/works/{form}")
    assert r.status_code == 404
    body = r.get_json()
    assert body["clinical_trial_id"] == "https://openalex.org/R1000112421"
    assert body["message"].startswith("10.31525/ct1-nct01131676 isn't a work")


@pytest.mark.parametrize("form", ["W1", "doi:10.1186/isrctn00000000", "pmid:123", "arxiv:2305.18290"])
def test_a_work_never_copied_is_the_plain_404(client, monkeypatch, copy_became, form):
    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_PUBLIC", True)
    r = client.get(f"/works/{form}")
    assert r.status_code == 404 and "clinical_trial_id" not in r.get_json()


def test_before_launch_only_admins_see_where_it_went(client, hidden, copy_became, monkeypatch):
    from clinical_trials import views

    asked = []
    monkeypatch.setattr(views, "trial_of_registry_copy", lambda w: asked.append(w) or "R1000112421")
    r = client.get("/works/W4211063877")              # no key: never asks the index
    assert r.status_code == 404 and "clinical_trial_id" not in r.get_json() and not asked
    r = client.get("/works/W4211063877", headers={"Authorization": "Bearer viewer-key"})
    assert r.status_code == 404 and "clinical_trial_id" not in r.get_json()
    r = client.get("/works/W4211063877", headers={"Authorization": "Bearer admin-key"})
    assert r.get_json()["clinical_trial_id"] == "https://openalex.org/R1000112421"
    assert r.headers["Cache-Control"] == "private, no-store"


def test_the_lookup_fails_to_the_plain_404(monkeypatch):
    """No removal yet (no index), or Elasticsearch down: the trial lookup answers None."""
    from clinical_trials import views

    monkeypatch.setattr(views, "Search", type("Broken", (FakeSearch,), {"error": RuntimeError("index_not_found")}))
    monkeypatch.setattr(views, "_copies_breaker", views.Breaker(failures=3, window_s=30, open_s=60))
    for _ in range(3):
        assert views.trial_of_registry_copy("https://openalex.org/W4211063877") is None
    assert not views._copies_breaker.allow()            # then a minute without asking


# --- a registry number OpenAlex holds no registration for (SCHEMA § 3.1, contract v2.1) ---------------------------

def answering(by_index):
    """A Search whose hits depend on the index asked and on the fields its query reads: {index: [(field, hit)]}."""

    class Answering(FakeSearch):
        def __init__(self, index=None, **kwargs):
            self.index, self.query = index, None

        def filter(self, query):
            self.query = str(query.to_dict())
            return self

        def source(self, *args, **kwargs):
            return self

        def extra(self, **kwargs):
            return self

        def execute(self):
            hits = [AttrDict(hit) for field, hit in by_index.get(self.index, []) if field in self.query]
            return type("Response", (list,), {"hits": AttrDict({"total": {"value": len(hits)}})})(hits)

    return Answering


EMPA = {"id": "https://openalex.org/R1000112421", "display_name": "EMPA-REG OUTCOME"}


@pytest.fixture
def lookups(client, monkeypatch):
    from clinical_trials import views

    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_PUBLIC", True)

    def answer(by_index):
        monkeypatch.setattr(views, "Search", answering(by_index))
    return answer


def test_a_registrys_own_alias_redirects_to_the_trial(client, lookups):
    lookups({"merge-clinical-trials": [("nct:NCT00000123", {"id": "nct:NCT00000123", "merge_into_id": EMPA["id"]})]})
    for path in ("/clinical-trials/nct:NCT00000123", "/clinical-trials/nct00000123"):
        r = client.get(path)
        assert r.status_code == 302 and r.headers["Location"].endswith("/clinical-trials/R1000112421")


def test_a_number_trials_only_cite_answers_candidates_never_a_redirect(client, lookups):
    lookups({release_gate.settings.CLINICAL_TRIALS_INDEX: [("secondary_ids", EMPA)]})
    r = client.get("/clinical-trials/eudract:2009-016178-33")
    assert r.status_code == 404
    body = r.get_json()
    assert body["candidates"] == [EMPA]
    assert "1 clinical trial cites it: candidates, not a match" in body["message"]
    assert "/clinical-trials?filter=secondary_ids.search:2009-016178-33" in body["message"]


def test_a_number_nobody_holds_or_cites_is_the_plain_404(client, lookups):
    lookups({})
    r = client.get("/clinical-trials/NCT09999999")
    assert r.status_code == 404 and "candidates" not in r.get_json()
