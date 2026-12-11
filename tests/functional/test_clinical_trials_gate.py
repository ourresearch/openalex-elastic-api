"""Clinical trials before launch (oxjob #3262): every trial surface answers non-admins exactly as the API did before
trials existed (same body, status and headers), an admin's answer is never cached, ordinary traffic never asks
users-api, and the filters cover the schema contract. ES and users-api are never reached.

    PYTHONPATH=. venv/bin/python -m pytest tests/functional/test_clinical_trials_gate.py -q
"""
import pytest

from clinical_trials.contract import FIELDS, REGISTRY_KEYS, TRIAL_ID, param_of, registry_lookup
from clinical_trials.fields import fields_dict
from core import release_gate

NOT_RECOGNIZED = {"message": "OpenAlex ID format not recognized"}

# Each answered {"message": "OpenAlex ID format not recognized"} 404 on api.openalex.org on 2026-12-10
HIDDEN_PATHS = [
    "/clinical-trials", "/clinical-trials?filter=phases.id:phase-3", "/clinical-trials/R1",
    "/clinical-trials/nct:NCT01131676", "/clinical-trials/NCT01131676", "/clinical-trials/random", "/R1", "/r12345",
    "/https://openalex.org/R12345", "/openalex:R7", "/trial-phases", "/trial-phases/phase-3", "/trial-statuses",
    "/intervention-types/drug", "/autocomplete/clinical-trials?q=empa", "/v2/clinical-trials", "/CLINICAL-TRIALS/R1",
    "/clinical-trials//R1", "/clinical-trials/RANDOM", "/v2/intervention-types/drug", "/trial-phases/https://openalex.org/trial-phases/phase-3",
]


@pytest.fixture
def app_ctx():
    """A request context for a path (and headers), to call the gate's hooks directly."""
    from app import create_app

    app = create_app("tests.settings")
    return lambda path, headers=None: app.test_request_context(path, headers=headers or {})


@pytest.fixture
def hidden(monkeypatch):
    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_PUBLIC", False)
    monkeypatch.setattr(release_gate, "_is_admin", lambda key: key == "admin-key")


@pytest.mark.parametrize("path", HIDDEN_PATHS)
def test_hidden_from_anonymous_and_non_admin(client, hidden, path):
    for headers in ({}, {"Authorization": "Bearer viewer-key"}):
        r = client.get(path, headers=headers)
        assert r.status_code == 404, path
        assert r.get_json() == NOT_RECOGNIZED, path
        assert "no-store" not in r.headers.get("Cache-Control", ""), path   # as any unknown path


@pytest.mark.parametrize("path", ["/entities/clinical-trials", "/entities/clinical-trials/R12",
                                  "/entities/trial-phases/phase-3"])
def test_hidden_under_entities_reads_as_unknown_path(client, hidden, path):
    r = client.get(path, headers={"Authorization": "Bearer viewer-key"})
    assert r.status_code == 404
    assert r.get_json()["message"] == f"Nothing found at {path}"   # as api.openalex.org answered on 2026-12-10


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "OPTIONS", "HEAD"])
def test_other_methods_answer_as_before(client, hidden, monkeypatch, method):
    """Every method answers a hidden path as it does an unknown one (/foo-unknown: a root id that isn't one)."""
    hidden_r = client.open("/clinical-trials", method=method)
    unknown_r = client.open("/foo-unknown", method=method)
    assert hidden_r.status_code == unknown_r.status_code, method
    if method == "OPTIONS":
        assert hidden_r.headers.get("Allow") and set(hidden_r.headers["Allow"].split(", ")) == set(
            unknown_r.headers["Allow"].split(", "))


def test_api_key_param_counts_as_the_key(app_ctx, hidden):
    with app_ctx("/clinical-trials?api_key=admin-key"):
        assert release_gate.gate_trial_endpoints() is None
    with app_ctx("/clinical-trials", headers={"Authorization": "bearer admin-key"}):   # the scheme is case-blind
        assert release_gate.gate_trial_endpoints() is None


def test_admin_passes_the_gate_and_is_never_cached(client, hidden):
    with client.application.test_request_context("/clinical-trials/R1", headers={"Authorization": "Bearer admin-key"}):
        assert release_gate.gate_trial_endpoints() is None
    from flask import Response
    with client.application.test_request_context("/trial-phases", headers={"Authorization": "Bearer admin-key"}):
        assert release_gate.trials_visible()
        assert release_gate.no_store_when_gated(Response("{}")).headers["Cache-Control"] == "private, no-store"


def test_root_trial_id_redirects_admins_only(client, hidden):
    r = client.get("/R12", headers={"Authorization": "Bearer admin-key"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/clinical-trials/R12")
    assert r.headers["Cache-Control"] == "private, no-store"
    r = client.get("/R12", headers={"Authorization": "Bearer viewer-key"})
    assert r.status_code == 404 and r.get_json() == NOT_RECOGNIZED


@pytest.mark.parametrize("path", ["/works", "/works?filter=title.search:trial", "/RBR-6bbccy", "/R", "/RA12",
                                  "/authors/A5023888391", "/link-types/citation", "/contributor-roles/editor",
                                  "/link-types/results", "/autocomplete/works?q=trial"])
def test_other_traffic_never_asks(app_ctx, monkeypatch, path):
    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_PUBLIC", False)
    monkeypatch.setattr(release_gate, "_is_admin", lambda key: pytest.fail(f"asked users-api for {path}"))
    with app_ctx(path):
        assert release_gate.gate_trial_endpoints() is None


def test_public_turns_the_gate_off(app_ctx, monkeypatch):
    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_PUBLIC", True)
    monkeypatch.setattr(release_gate, "_is_admin", lambda key: pytest.fail("asked users-api after launch"))
    with app_ctx("/clinical-trials"):
        assert release_gate.gate_trial_endpoints() is None
        assert release_gate.trials_visible() is True
    assert release_gate.hidden_values_filter("link-types") is None


def test_hidden_values_left_out_of_lists_until_launch(monkeypatch):
    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_PUBLIC", False)
    assert release_gate.hidden_values_filter("link-types") == [{"id": "!results|protocol|registration"}]
    roles = release_gate.hidden_values_filter("contributor-roles")[0]["id"]
    assert roles.startswith("!principal-investigator|") and "editor" not in roles


def test_users_api_failure_hides(monkeypatch):
    class Boom:
        @staticmethod
        def get(*a, **k):
            raise TimeoutError("users-api down")

    monkeypatch.setattr(release_gate, "requests", Boom)
    monkeypatch.setattr(release_gate.settings, "USERS_API_URL", "https://users.example")
    monkeypatch.setattr(release_gate, "_cache", {})
    monkeypatch.setattr(release_gate, "_lookups", __import__("collections").deque())
    monkeypatch.setattr(release_gate, "_down_until", 0.0)
    assert release_gate._is_admin("some-key") is False
    assert release_gate._is_admin(None) is False


def test_users_api_answers(monkeypatch):
    calls = []

    class Resp:
        def __init__(self, status, body=None):
            self.status_code, self._body = status, body

        def json(self):
            return self._body

    answers = {"admin": Resp(200, {"is_admin": True}), "user": Resp(200, {"is_admin": False}),
               "bad": Resp(401), "flaky": Resp(503)}

    class Requests:
        @staticmethod
        def get(url, headers=None, timeout=None, allow_redirects=True):
            key = headers["Authorization"].split()[-1]
            calls.append(key)
            assert url == "https://users.example/users/me" and timeout and not allow_redirects
            return answers[key]

    monkeypatch.setattr(release_gate, "requests", Requests)
    monkeypatch.setattr(release_gate.settings, "USERS_API_URL", "https://users.example")
    monkeypatch.setattr(release_gate, "_cache", {})
    monkeypatch.setattr(release_gate, "_lookups", __import__("collections").deque())
    monkeypatch.setattr(release_gate, "_down_until", 0.0)
    assert [release_gate._is_admin(k) for k in ("admin", "user", "bad", "flaky")] == [True, False, False, False]
    assert [release_gate._is_admin(k) for k in ("admin", "user", "bad", "flaky")] == [True, False, False, False]
    assert calls == ["admin", "user", "bad", "flaky"]   # answers are cached (a 503 as "not an admin", 30 s)
    assert release_gate._is_admin("someone-new") is False and calls[-1] == "flaky"   # a 503 pauses lookups 30 s
    assert release_gate._is_admin("x" * 300) is False and release_gate._is_admin("k\r\nX: y") is False


# --- the contract drives the API -----------------------------------------------------------------------------------

def test_every_contract_filter_has_a_field():
    missing = [param_of(r["path"]) for r in FIELDS
               if r.get("filter") and r["path"] != "ids.<registry>" and param_of(r["path"]) not in fields_dict]
    assert not missing
    assert all(f"ids.{key}" in fields_dict for key in REGISTRY_KEYS)


def test_contract_sorts_are_sortable():
    sortable = {param_of(r["path"]) for r in FIELDS if r.get("sort")}
    assert {p for p in sortable if p not in fields_dict or not fields_dict[p].sortable} == set()


def test_contract_group_bys_are_groupable():
    from core.validate import group_by_rejection

    groupable = {param_of(r["path"]) for r in FIELDS if r.get("group_by")}
    refused = {p: (group_by_rejection(fields_dict[p]) if p in fields_dict else "no field") for p in groupable}
    assert {p: why for p, why in refused.items() if why} == {}


@pytest.mark.parametrize("param", ["status.id", "registrations.status.id", "last_known_status.id"])
def test_vocab_filters_take_the_slug(param):
    field = fields_dict[param]
    field.value = "completed"
    assert "https://openalex.org/trial-statuses/completed" in str(field.build_query().to_dict())


def test_virtual_filters_exist():
    from clinical_trials.contract import CONTRACT

    for row in CONTRACT.get("virtual", []):
        if "filter" not in row["kind"]:
            continue
        for name in (n.strip() for n in row["name"].split(",")):
            assert name in fields_dict, name


@pytest.mark.parametrize("value,expected", [
    ("nct:NCT01131676", ("nct", "NCT01131676")), ("NCT01131676", ("nct", "NCT01131676")),
    ("ISRCTN50189673", ("isrctn", "ISRCTN50189673")), ("eudract:2009-016178-33", ("eudract", "2009-016178-33")),
    ("2009-016178-33", ("eudract", "2009-016178-33")), ("2023-503012-11-00", ("ctis", "2023-503012-11-00")),
    ("CTRI/2020/05/025275", ("ctri", "CTRI/2020/05/025275")), ("RBR-6bbccy", ("rebec", "RBR-6bbccy")),
    ("rpcec:RPCEC00000123", ("rpcec", "RPCEC00000123")), ("RPCEC00000123", None),
    ("01131676", None), ("W2741809807", None), ("R12", None), ("doi:10.1056/x", None),
])
def test_registry_lookup(value, expected):
    assert registry_lookup(value) == expected


@pytest.mark.parametrize("value,ok", [("R1", True), ("r12", True), ("https://openalex.org/R12", True),
                                      ("openalex.org/clinical-trials/R5", True), ("RBR-6bbccy", False),
                                      ("R", False), ("RA1", False), ("W12", False),
                                      ("RPCEC00000123", False)])
def test_trial_id(value, ok):
    assert bool(TRIAL_ID.fullmatch(value)) is ok


# --- the OQO: admins only, and never listed before launch ----------------------------------------------------------

def test_catalog_never_lists_trials_before_launch(app_ctx, hidden):
    from core.properties import ENTITY_FIELDS_MODULES, ENTITY_PROPERTIES

    assert "clinical-trials" not in list(ENTITY_PROPERTIES) and "clinical-trials" not in dict(ENTITY_FIELDS_MODULES)
    with app_ctx("/", headers={"Authorization": "Bearer viewer-key"}):
        assert "clinical-trials" not in ENTITY_PROPERTIES
        assert ENTITY_PROPERTIES.get("clinical-trials") is None
    with app_ctx("/", headers={"Authorization": "Bearer admin-key"}):
        assert "clinical-trials" in ENTITY_PROPERTIES
        assert "phases.id" in ENTITY_PROPERTIES["clinical-trials"]
    assert "clinical-trials" not in ENTITY_PROPERTIES      # no request: boot-time catalogs


def test_oqo_answers_non_admins_as_an_unknown_entity(client, hidden):
    body = {"oqo": {"get_rows": "clinical-trials", "filter_rows": [{"column_id": "phases.id", "value": "phase-3",
                                                                   "operator": "is"}]}}
    r = client.post("/", json=body)
    assert r.status_code == 400
    assert r.get_json()["validation"]["errors"][0]["type"] == "invalid_entity"
    assert "no-store" not in r.headers.get("Cache-Control", "")   # as any unknown entity


def test_catalog_caches_never_carry_trials_to_a_non_admin(app_ctx, hidden):
    from core.properties import get_entity_capabilities, get_selectable_fields

    with app_ctx("/", headers={"Authorization": "Bearer admin-key"}):
        assert get_entity_capabilities("clinical-trials") and get_selectable_fields("clinical-trials")
    with app_ctx("/", headers={"Authorization": "Bearer viewer-key"}):   # after an admin warmed both caches
        assert get_entity_capabilities("clinical-trials") is None
        assert get_selectable_fields("clinical-trials") is None


def test_trial_roles_are_valid_values_for_admins_only(app_ctx, hidden):
    with app_ctx("/", headers={"Authorization": "Bearer admin-key"}):
        assert release_gate.hidden_vocab_member("contributor-roles", "principal-investigator")
        assert release_gate.hidden_vocab_member("contributor-roles", "https://openalex.org/contributor-roles/study-chair")
    with app_ctx("/", headers={"Authorization": "Bearer viewer-key"}):
        assert not release_gate.hidden_vocab_member("contributor-roles", "principal-investigator")
    with app_ctx("/", headers={"Authorization": "Bearer admin-key"}):
        assert not release_gate.hidden_vocab_member("contributor-roles", "editor")   # not a trial value


@pytest.mark.parametrize("value", ["R12", "r12", "https://openalex.org/R12", "openalex:R12", "!R12"])
def test_trial_id_filter_reads_every_form(value):
    field = fields_dict["id"]
    stored = field._stored(value)
    assert stored.lstrip("!") == "https://openalex.org/R12" and stored.startswith("!") == value.startswith("!")
    assert fields_dict["ids.openalex"]._stored(value) == stored


def test_users_api_lookups_have_a_budget(monkeypatch):
    """Rotating keys can't tie up workers or users-api: past the budget an unknown key is simply not an admin."""
    calls = []

    class Requests:
        @staticmethod
        def get(url, headers, timeout, allow_redirects):
            calls.append(1)

            class R:
                status_code = 401
            return R()

    monkeypatch.setattr(release_gate.settings, "USERS_API_URL", "https://users.example")
    monkeypatch.setattr(release_gate, "requests", Requests)
    monkeypatch.setattr(release_gate, "_cache", {})
    monkeypatch.setattr(release_gate, "_lookups", __import__("collections").deque())
    monkeypatch.setattr(release_gate, "_down_until", 0.0)
    limit, _ = release_gate._LOOKUP_BUDGET
    assert not any(release_gate._is_admin(f"key-{i}") for i in range(limit + 30))
    assert len(calls) == limit


@pytest.mark.parametrize("module, param", [
    ("works", "has_pdf_url"), ("works", "has_raw_affiliation_strings"),
    ("works", "has_references"), ("works", "has_parent_work"), ("awards", "has_parent_award"),
    ("awards", "has_proposal"), ("awards", "has_recipient_country"),
    ("clinical_trials", "has_doi"), ("clinical_trials", "has_posted_results")])
def test_has_filters_read_whether_the_field_exists(module, param):
    import importlib

    field = importlib.import_module(f"{module}.fields").fields_dict[param]
    for value, expected in (("true", {"exists": {"field": field.es_field()}}),
                            ("false", {"bool": {"must_not": [{"exists": {"field": field.es_field()}}]}})):
        field.value = value
        assert field.build_query().to_dict() == expected, (param, value)


def test_ordinary_vocabulary_names_never_ask(app_ctx, monkeypatch):
    """Naming an existing contributor role (works OQL, group_by) never asks users-api; only a trial value does."""
    from core.group_by.display_names import get_display_names_trial_vocabularies
    from query_translation.oql_renderer import _builtin_name, is_vocab_member

    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_PUBLIC", False)
    monkeypatch.setattr(release_gate, "_is_admin", lambda key: pytest.fail("asked users-api for an ordinary role"))
    with app_ctx("/works", headers={"Authorization": "Bearer viewer-key"}):
        assert _builtin_name("contributor-roles", "editor")
        assert is_vocab_member("contributor-roles", "editor")
        assert get_display_names_trial_vocabularies(["https://openalex.org/contributor-roles/editor"])
    monkeypatch.setattr(release_gate, "_is_admin", lambda key: False)
    with app_ctx("/works", headers={"Authorization": "Bearer viewer-key"}):
        assert _builtin_name("contributor-roles", "principal-investigator") is None
        assert _builtin_name("trial-phases", "phase-3") is None
        assert not get_display_names_trial_vocabularies(["https://openalex.org/trial-phases/phase-3"])


def test_a_field_is_served_once_its_step_has_run_on_every_trial(monkeypatch):
    """SCHEMA § 3.11: a step's fields show on every record once it has run (lists [], else null when the record has
    none), and not at all before, so "not processed yet" never shows."""
    import importlib

    import clinical_trials.schemas as schemas

    def dump(steps, doc):
        monkeypatch.setattr(schemas.settings, "CLINICAL_TRIALS_FILLED_STEPS", frozenset(steps))
        module = importlib.reload(schemas)

        class Hit(dict):   # as an ES hit: a field the record lacks is missing, not None
            meta = type("M", (), {"score": None})()

            def __getattr__(self, key):
                try:
                    return self[key]
                except KeyError:
                    raise AttributeError(key)
        return module.ClinicalTrialsSchema(context={"display_relevance": False}).dump(Hit(doc))

    try:
        first = dump({"day-one", "build"}, {"id": "https://openalex.org/R1", "display_name": "A trial"})
        assert first["sites"] == [] and first["acronym"] is None and first["ids"] == {}
        assert not {"institutions", "cited_by_count", "awards", "topics"} & set(first)
        assert "id" not in first["lead_sponsor"] if first["lead_sponsor"] else True
        later = dump({"day-one", "build", "matching", "links"}, {"id": "https://openalex.org/R1"})
        assert later["institutions"] == [] and later["awards"] == [] and later["cited_by_count"] is None
        assert "topics" not in later
    finally:
        monkeypatch.undo()
        importlib.reload(schemas)
