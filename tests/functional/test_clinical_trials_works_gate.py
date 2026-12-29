"""The works side of clinical trials before its launch (oxjob #3262, Launch B): until CLINICAL_TRIALS_WORKS_PUBLIC, a
work's `clinical_trials` and `cited_by_clinical_trial_count` and their filters answer everyone but an admin key exactly
as fields that don't exist, whatever ES works docs hold; a plain works request never asks users-api; an admin who
names one sees both, uncached. Once public, every work carries both ([] and 0 when it has none). ES and users-api are
never reached.

    PYTHONPATH=. venv/bin/python -m pytest tests/functional/test_clinical_trials_works_gate.py -q
"""
import copy
import json
import os
import subprocess
import sys

import pytest
from flask import Response

from core import release_gate
from core.properties import ENTITY_PROPERTIES, get_selectable_fields
from core.utils import process_only_fields
from works.fields import clinical_trial_fields, fields_dict
from elasticsearch_dsl.utils import AttrDict
from works.lakebase import LakebaseHit
from works.schemas import WorksSchema

W = "https://openalex.org/W2741809807"
R = "https://openalex.org/R1000112421"
TRIAL_FIELDS = release_gate.WORKS_TRIAL_FIELDS
TRIAL_PARAMS = [f.param for f in clinical_trial_fields]
LINKS = [{"id": R, "registration_numbers": ["NCT01131676"], "reports_results": True},
         {"id": None, "registration_numbers": ["ISRCTN50189673"], "reports_results": False}]


def linked_doc(**extra):
    """A work as ES or Lakebase would hold it once walden sends the trial fields (Launch B), as a hit."""
    return LakebaseHit({"id": W, "display_name": "x", "clinical_trials": LINKS, "cited_by_clinical_trial_count": 3, **extra})


def dump(doc):
    return WorksSchema(context={"display_relevance": False}).dump(doc)


@pytest.fixture
def hidden(monkeypatch):
    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_WORKS_PUBLIC", False)
    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_PUBLIC", True)   # Launch A done: this gate still holds
    asked = []
    monkeypatch.setattr(release_gate, "_is_admin", lambda key: asked.append(key) or key == "admin-key")
    return asked


@pytest.fixture
def public(monkeypatch):
    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_WORKS_PUBLIC", True)

    def no_lookup(key):
        raise AssertionError("a public gate never asks users-api")
    monkeypatch.setattr(release_gate, "_is_admin", no_lookup)


@pytest.fixture
def app(client):
    return client.application


# --- the serializer: what ES holds never shows unless the schema declares it and the gate lets it -------------------

def test_the_works_serializer_never_passes_through_unknown_source_fields(hidden):
    """Marshmallow dumps only declared fields; a field ES gains before the API knows it is invisible (LAUNCH.md § 3)."""
    out = dump(linked_doc(some_new_field=1, clinical_trials_v2=[1]))
    assert out["id"] == W
    assert not {"some_new_field", "clinical_trials_v2", *TRIAL_FIELDS} & set(out)


def test_hidden_trial_fields_stay_out_of_every_works_answer(app, hidden):
    for path, headers in (("/works", {}), ("/works", {"Authorization": "Bearer viewer-key"}),
                          ("/works", {"Authorization": "Bearer admin-key"})):   # an admin who names neither
        with app.test_request_context(path, headers=headers):
            out = WorksSchema(context={"display_relevance": False, "single_record": True}).dump(linked_doc())
            assert not set(TRIAL_FIELDS) & set(out)
            assert release_gate.no_store_when_gated(Response("{}")).headers.get("Cache-Control") is None
    assert hidden == []   # none of them named a trial field, so none asked users-api


def test_hidden_trial_fields_are_listed_nowhere(app, hidden):
    assert not set(TRIAL_FIELDS) & get_selectable_fields("works")
    assert not set(TRIAL_PARAMS) & set(fields_dict)
    assert not set(TRIAL_PARAMS) & set(ENTITY_PROPERTIES["works"])
    with app.test_request_context("/works/valid_fields"):
        assert not set(TRIAL_PARAMS) & set(app.view_functions["works.works_valid_fields"]().get_json())
    assert hidden == []


# --- a caller who may not see them gets the 400 of a field that doesn't exist ---------------------------------------

def _unknown_answer(client, template, name, headers):
    """The answer the same request gets naming a field that never existed, with that name put back."""
    r = client.get(template.format("no_such_field"), headers=headers)
    return r.status_code, r.get_json()["message"].replace("no_such_field", name)


@pytest.mark.parametrize("template, name", [
    ("/works?select=id,{}", "clinical_trials"),
    ("/works?select={}", "cited_by_clinical_trial_count"),
    ("/works/W2741809807?select=id,{}", "clinical_trials"),
    ("/works?filter={}:R1000112421", "clinical_trials.id"),
    ("/works?filter={}:true", "clinical_trials.reports_results"),
    ("/works?filter={}:NCT01131676", "clinical_trials.registration_numbers"),
    ("/works?filter={}:true", "has_clinical_trials"),
    ("/works?filter={}:>0", "cited_by_clinical_trial_count"),
    ("/works?filter={}:R1000112421", "cited_by_clinical_trial"),
    ("/works?group_by={}", "clinical_trials.reports_results"),
    ("/works?group_by={}", "clinical_trials.id"),
    ("/works?sort={}:desc", "cited_by_clinical_trial_count"),
    ("/works/filters/{}:true", "clinical_trials.reports_results"),
])
def test_a_trial_name_answers_non_admins_as_an_unknown_field(client, hidden, template, name):
    for headers in ({}, {"Authorization": "Bearer viewer-key"}):
        r = client.get(template.format(name), headers=headers)
        assert (r.status_code, r.get_json()["message"]) == _unknown_answer(client, template, name, headers)
        assert r.status_code == 400
        assert "no-store" not in r.headers.get("Cache-Control", "")
    assert [key for key in hidden if key] == ["viewer-key"]   # of the keyed requests, only the one naming a trial field asked


# --- an admin who names one sees both, never cached ------------------------------------------------------------------

def test_an_admin_naming_a_trial_field_sees_both_uncached(app, hidden):
    with app.test_request_context("/works/W2741809807?select=id,clinical_trials",
                                  headers={"Authorization": "Bearer admin-key"}):
        from flask import request
        assert process_only_fields(request, WorksSchema) == ["meta", "results.id", "results.clinical_trials", "group_by"]
        out = dump(linked_doc())
        assert out["clinical_trials"] == LINKS and out["cited_by_clinical_trial_count"] == 3
        assert release_gate.no_store_when_gated(Response("{}")).headers["Cache-Control"] == "private, no-store"
    for param in TRIAL_PARAMS:
        with app.test_request_context(f"/works?filter={param}:x", headers={"Authorization": "Bearer admin-key"}):
            assert param in fields_dict and fields_dict[param].param == param and fields_dict.get(param)
        with app.test_request_context(f"/works?filter={param}:x", headers={"Authorization": "Bearer viewer-key"}):
            assert param not in fields_dict and fields_dict.get(param) is None
            with pytest.raises(KeyError):
                fields_dict[param]
    assert not set(TRIAL_PARAMS) & set(fields_dict)   # iteration never lists them, for admins either


# --- whole requests, in one worker: an admin-opened answer never reaches the next caller --------------------------

@pytest.fixture
def es_answers(monkeypatch):
    """/works lists and single works answered from a linked doc, with no ES: the list view's search and the single
    work's Search.execute return it (the serializer, the select check, the gate and the hooks run as in production)."""
    import elasticsearch_dsl
    import works.views
    monkeypatch.setattr(works.views, "shared_view", lambda *a, **k: {
        "meta": {"count": 1, "page": 1, "per_page": 25}, "results": [linked_doc()], "group_by": []})
    monkeypatch.setattr(elasticsearch_dsl.Search, "execute", lambda self, *a, **k: [linked_doc()])


def test_an_admin_opened_answer_never_reaches_the_next_caller(client, hidden, es_answers):
    admin = {"Authorization": "Bearer admin-key"}
    steps = [  # (path, headers, the trial fields the work carries, never cached)
        ("/works?select=id,clinical_trials", admin, {"clinical_trials"}, True),
        ("/works?select=id", {}, set(), False),
        ("/works", {}, set(), False),
        ("/works", admin, set(), False),                       # an admin who names neither sees today's answer
        ("/works/W2741809807?select=id,cited_by_clinical_trial_count", admin, {"cited_by_clinical_trial_count"}, True),
        ("/works/W2741809807", {}, set(), False),
        ("/works/W2741809807", admin, set(), False),
        ("/works?filter=publication_year:2020&select=id,clinical_trials,cited_by_clinical_trial_count", admin,
         set(TRIAL_FIELDS), True),
        ("/works?select=id,clinical_trials", {"Authorization": "Bearer viewer-key"}, None, False),   # 400
    ]
    for path, headers, shown, no_store in steps * 2:   # and again, warmed
        r = client.get(path, headers=headers)
        if shown is None:
            assert r.status_code == 400, path
            continue
        assert r.status_code == 200, path
        body = r.get_json()
        work = body["results"][0] if "results" in body else body
        assert set(TRIAL_FIELDS) & set(work) == shown, (path, headers)
        if "clinical_trials" in shown:
            assert work["clinical_trials"] == LINKS
        assert ("no-store" in r.headers.get("Cache-Control", "")) is no_store, (path, headers)
    assert [k for k in hidden if k] == ["admin-key", "admin-key", "admin-key", "viewer-key"] * 2   # named ones only


# --- once public: every work carries both, [] and 0 when it has none -------------------------------------------------

def test_public_serves_both_on_every_work(app, public):
    with app.test_request_context("/works"):
        bare = dump(LakebaseHit({"id": W}))
        assert bare["clinical_trials"] == [] and bare["cited_by_clinical_trial_count"] == 0
        nulls = dump(
            LakebaseHit({"id": W, "clinical_trials": None, "cited_by_clinical_trial_count": None}))
        assert nulls["clinical_trials"] == [] and nulls["cited_by_clinical_trial_count"] == 0
        out = dump(linked_doc())
        assert out["clinical_trials"] == LINKS and list(out["clinical_trials"][0]) == [
            "id", "registration_numbers", "reports_results"]
        assert release_gate.no_store_when_gated(Response("{}")).headers.get("Cache-Control") is None
        for param in TRIAL_PARAMS:
            assert param in fields_dict
    keys = list(WorksSchema._declared_fields)   # the select names and catalogs once public: the public boot test
    assert keys.index("clinical_trials") == keys.index("funders") + 1
    assert keys.index("cited_by_clinical_trial_count") == keys.index("reviewed_by_count") + 1


# --- the filters read the index the way walden maps it (nested, include_in_root, keyword + lower) --------------------

def _query(param, value):
    field = copy.copy(next(f for f in clinical_trial_fields if f.param == param))
    field.value = value
    return field.build_query().to_dict()


def test_the_trial_filters_query_the_mapped_fields():
    """Each reads the root copy walden's nested mapping keeps (include_in_root); the `lower` normalizer folds case."""
    assert _query("clinical_trials.id", "R1000112421") == {"term": {"clinical_trials.id.lower": R}}
    assert _query("clinical_trials.id", "https://openalex.org/clinical-trials/r1000112421") == {
        "term": {"clinical_trials.id.lower": R}}
    assert _query("clinical_trials.id", "!null") == {"exists": {"field": "clinical_trials.id.lower"}}
    assert _query("clinical_trials.id", " !R1000112421") == {"bool": {"must_not": [{"term": {"clinical_trials.id.lower": R}}]}}
    for value in ("true", "false"):   # false: an entry says so, never a work that cites no trial
        assert _query("clinical_trials.reports_results", value) == {"term": {"clinical_trials.reports_results": value}}
    assert _query("clinical_trials.registration_numbers", "NCT01131676") == {
        "term": {"clinical_trials.registration_numbers.lower": "NCT01131676"}}
    assert _query("has_clinical_trials", "true") == {"exists": {"field": "clinical_trials.reports_results"}}
    assert _query("has_clinical_trials", "false") == {
        "bool": {"must_not": [{"exists": {"field": "clinical_trials.reports_results"}}]}}
    zero = _query("cited_by_clinical_trial_count", "0")   # a work with no stored count has 0
    assert {"bool": {"must_not": [{"exists": {"field": "cited_by_clinical_trial_count"}}]}} in zero["bool"]["should"]
    assert "should" not in str(_query("cited_by_clinical_trial_count", ">0"))


def test_cited_by_clinical_trial_reads_the_trials_reference_lists(monkeypatch):
    """cited_by_clinical_trial:R is the works R's registry records cite, as cited_by:W is W's reference list."""
    import elasticsearch_dsl
    from core.exceptions import APIQueryParamsError
    refs = {R: ["https://openalex.org/W1", "https://openalex.org/W2"], R + "9": ["https://openalex.org/W2"], R + "8": None}
    asked = []

    def execute(self, *a, **k):
        asked.append((self._index, self.to_dict()))
        return [AttrDict({"referenced_works": refs[i]}) for i in asked[-1][1]["query"]["bool"]["filter"][0]["terms"]["id"]
                if i in refs]
    monkeypatch.setattr(elasticsearch_dsl.Search, "execute", execute)
    both = {"terms": {"id": ["https://openalex.org/W1", "https://openalex.org/W2"]}}
    assert _query("cited_by_clinical_trial", "R1000112421") == both
    assert asked[0][0] == [release_gate.settings.CLINICAL_TRIALS_INDEX] and asked[0][1]["_source"] == ["referenced_works"]
    assert _query("cited_by_clinical_trial", "https://openalex.org/clinical-trials/r1000112421") == both
    assert _query("cited_by_clinical_trial", "!R1000112421") == {"bool": {"must_not": [both]}}
    for none in ("R10001124218", "R77"):        # a trial that cites nothing, and no trial: no work, never every work
        assert _query("cited_by_clinical_trial", none) == {"terms": {"id": []}}
    field = copy.copy(next(f for f in clinical_trial_fields if f.param == "cited_by_clinical_trial"))
    assert field.build_terms_query(["R10001124219", "R1000112421"]) == elasticsearch_dsl.Q(both)
    assert asked[-1][1]["size"] == 2
    for bad in ("W2741809807", "null", "!null", "col_abc", ""):
        with pytest.raises(APIQueryParamsError, match="not a valid clinical trial ID"):
            _query("cited_by_clinical_trial", bad)


def test_cited_by_clinical_trial_has_no_values_to_group_or_sort_by(client, hidden):
    for ask in ("group_by=cited_by_clinical_trial", "sort=cited_by_clinical_trial:desc"):
        assert client.get(f"/works?{ask}", headers={"Authorization": "Bearer admin-key"}).status_code == 400


def test_group_by_names_trials_from_the_trials_index(monkeypatch):
    from core.group_by import display_names as dn
    monkeypatch.setattr(dn, "get_display_names_clinical_trials", lambda ids, connection: {"via": "trials index"})
    assert dn.get_display_name_mapping([R], "clinical_trials.id") == {"via": "trials index"}


def test_trial_names_come_from_the_trials_index(monkeypatch):
    import elasticsearch_dsl
    from core.group_by import display_names as dn
    asked = []

    def execute(self, *a, **k):
        asked.append(self.to_dict())
        return [AttrDict({"id": R, "display_name": "EMPA-REG OUTCOME"}), AttrDict({"id": R + "9"})]
    monkeypatch.setattr(elasticsearch_dsl.Search, "execute", execute)
    assert dn.get_display_names_clinical_trials(["unknown", R, R + "9"]) == {R: "EMPA-REG OUTCOME", R + "9": None}
    assert asked[0]["query"] == {"bool": {"filter": [{"terms": {"id": [R, R + "9"]}}]}}
    assert dn.get_display_names_clinical_trials(["unknown"]) == {} and len(asked) == 1


PUBLIC_BOOT = """
import json
from app import create_app
from core.properties import ENTITY_PROPERTIES, get_selectable_fields
from query_translation import oql_lang as L
from query_translation.validator import validate_oqo
from works.fields import fields_dict
def oql(text):
    oqo = L.parse(text)
    return [[(r["column_id"], r["value"]) for r in oqo.to_dict()["filter_rows"]], validate_oqo(oqo).valid, L.render(oqo)]
c = create_app("tests.settings").test_client()
print(json.dumps({"oql": [oql(q) for q in %r],
                  "version": c.get("/properties/works").get_json()["meta"]["version"],
                  "keys": sorted(fields_dict), "props": sorted(ENTITY_PROPERTIES["works"]),
                  "select": sorted(get_selectable_fields("works")), "valid": c.get("/works/valid_fields").get_json(),
                  "flat": c.get("/works/flattened_schema").get_json(), "catalog": sorted(c.get("/properties/works")
                  .get_json()["properties"]["works"])}))
"""


R1_RESULTS = "works where clinical trial is (R1000112421)\n  and reports a trial's results is (true)"
OQL_FORMS = ["works where clinical trial is R1000112421 and reports a trial's results is true",
             "works where clinical_trials.id is R1000112421 and reports a trial’s results is true",
             "works where clinical trial is R1000112421 and reports trial results is true"]
OQL_OTHERS = {"works where clinical trial registration number is NCT01131676": ("clinical_trials.registration_numbers", "NCT01131676"),
              "works where cited by clinical trials count is 3": ("cited_by_clinical_trial_count", 3),
              "works where has_clinical_trials is true": ("has_clinical_trials", "true"),
              "works where cited_by_clinical_trial is R1000112421": ("cited_by_clinical_trial", "R1000112421")}


@pytest.mark.parametrize("word", ["clinical trial is R1", "reports a trial's results is true", "clinical_trials.reports_results is true"])
def test_the_query_language_has_no_trial_words_for_works_before_launch_b(word):
    from query_translation import oql_lang as L
    with pytest.raises(L.OQLError, match="unknown field"):
        L.parse(f"works where {word}")


def test_a_public_boot_lists_them_everywhere():
    """CLINICAL_TRIALS_WORKS_PUBLIC=1 read at boot, as Heroku restarts the dynos on config:set (Launch B step B7)."""
    env = dict(os.environ, CLINICAL_TRIALS_WORKS_PUBLIC="1", CLINICAL_TRIALS_FILLED_STEPS="day-one,build,matching,links")
    code = PUBLIC_BOOT % (OQL_FORMS + list(OQL_OTHERS),)
    out = subprocess.run([sys.executable, "-W", "ignore", "-c", code], env=env, capture_output=True,
                         text=True, timeout=300, cwd=os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
    assert out.returncode == 0, out.stderr[-2000:]
    got = json.loads(out.stdout.strip().splitlines()[-1])
    for name in ("keys", "props", "valid", "catalog"):
        assert set(TRIAL_PARAMS) <= set(got[name]), name
    assert set(TRIAL_FIELDS) <= set(got["select"])
    assert {"clinical_trials.id", "clinical_trials.registration_numbers", "clinical_trials.reports_results",
            "cited_by_clinical_trial_count"} <= set(got["flat"])
    trial_and_yes = [["clinical_trials.id", "R1000112421"], ["clinical_trials.reports_results", True]]
    assert got["oql"][:3] == [[trial_and_yes, True, R1_RESULTS]] * 3
    assert [(tuple(rows[0]), valid) for rows, valid, _ in got["oql"][3:]] == [(want, True) for want in OQL_OTHERS.values()]
    assert got["version"] == "27.2.0"          # one version never names two catalogs
