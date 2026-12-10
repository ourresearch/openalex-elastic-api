"""Clinical trials before launch (oxjob #3262): every trial surface answers non-admins exactly as the API did before
trials existed, nothing about the check is cached, ordinary traffic never asks users-api, and the filters cover the
schema contract. ES and users-api are never reached.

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
    "/intervention-types/drug", "/autocomplete/clinical-trials?q=empa", "/v2/clinical-trials",
    "/contributor-roles/principal-investigator", "/link-types/results", "/link-types/https://openalex.org/link-types/protocol",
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
        assert r.headers["Cache-Control"] == "private, no-store", path


def test_hidden_under_entities_reads_as_unknown_path(client, hidden):
    r = client.get("/entities/clinical-trials")
    assert r.status_code == 404
    assert r.get_json()["message"] == "Nothing found at /entities/clinical-trials"
    assert r.headers["Cache-Control"] == "private, no-store"


def test_api_key_param_counts_as_the_key(app_ctx, hidden):
    with app_ctx("/clinical-trials?api_key=admin-key"):
        assert release_gate.gate_trial_paths() is None


def test_admin_passes_the_gate(app_ctx, hidden):
    with app_ctx("/clinical-trials/R1", headers={"Authorization": "Bearer admin-key"}):
        assert release_gate.gate_trial_paths() is None


@pytest.mark.parametrize("path", ["/works", "/works?filter=title.search:trial", "/RBR-6bbccy", "/R", "/RA12",
                                  "/authors/A5023888391", "/link-types/citation", "/contributor-roles/editor",
                                  "/autocomplete/works?q=trial"])
def test_other_traffic_never_asks(app_ctx, monkeypatch, path):
    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_PUBLIC", False)
    monkeypatch.setattr(release_gate, "_is_admin", lambda key: pytest.fail(f"asked users-api for {path}"))
    with app_ctx(path):
        assert release_gate.gate_trial_paths() is None


def test_public_turns_the_gate_off(app_ctx, monkeypatch):
    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_PUBLIC", True)
    monkeypatch.setattr(release_gate, "_is_admin", lambda key: pytest.fail("asked users-api after launch"))
    with app_ctx("/clinical-trials"):
        assert release_gate.gate_trial_paths() is None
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

    monkeypatch.setattr(release_gate, "_session", Boom)
    monkeypatch.setattr(release_gate.settings, "USERS_API_URL", "https://users.example")
    release_gate._cache.clear()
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
        def get(url, headers=None, timeout=None):
            key = headers["Authorization"].split()[-1]
            calls.append(key)
            assert url == "https://users.example/users/me" and timeout
            return answers[key]

    monkeypatch.setattr(release_gate, "_session", Requests)
    monkeypatch.setattr(release_gate.settings, "USERS_API_URL", "https://users.example")
    release_gate._cache.clear()
    assert [release_gate._is_admin(k) for k in ("admin", "user", "bad", "flaky")] == [True, False, False, False]
    assert [release_gate._is_admin(k) for k in ("admin", "user", "bad", "flaky")] == [True, False, False, False]
    assert calls == ["admin", "user", "bad", "flaky"]   # answers are cached (a 503 as "not an admin", 30 s)


# --- the contract drives the API -----------------------------------------------------------------------------------

def test_every_contract_filter_has_a_field():
    missing = [param_of(r["path"]) for r in FIELDS
               if r.get("filter") and r["path"] != "ids.<registry>" and param_of(r["path"]) not in fields_dict]
    assert not missing
    assert all(f"ids.{key}" in fields_dict for key in REGISTRY_KEYS)


def test_contract_sorts_are_sortable():
    sortable = {param_of(r["path"]) for r in FIELDS if r.get("sort")}
    assert {p for p in sortable if p in fields_dict and not fields_dict[p].sortable} == set()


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
    assert r.headers["Cache-Control"] == "private, no-store"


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
