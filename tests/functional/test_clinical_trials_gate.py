"""Clinical trials before launch (oxjob #3262): every trial surface answers non-admins exactly as the API did before
trials existed (same body, status and headers), an admin's answer is never cached, ordinary traffic never asks
users-api, and the filters cover the schema contract. ES and users-api are never reached.

    PYTHONPATH=. venv/bin/python -m pytest tests/functional/test_clinical_trials_gate.py -q
"""
import re
import sys

import pytest

from clinical_trials.contract import FIELDS, REGISTRY_KEYS, TRIAL_ID, param_of, registry_lookup
from clinical_trials.fields import fields_dict
from core import release_gate
from tests.functional.test_same_entry_filters import url_query

NOT_RECOGNIZED = {"message": "OpenAlex ID format not recognized"}

# Each answered {"message": "OpenAlex ID format not recognized"} 404 on api.openalex.org on 2026-12-10
HIDDEN_PATHS = [
    "/clinical-trials", "/clinical-trials?filter=phases:3", "/clinical-trials/R1",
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
    """Trials hidden, as CLINICAL_TRIALS_PUBLIC=0 boots the app: the gate shut, the catalogs without the entity."""
    from core import entities, properties
    from query_translation import oql_renderer

    monkeypatch.setattr(entities, "_ENTITIES", None)
    monkeypatch.setattr(oql_renderer, "_CONFIG_TABLES", {})
    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_PUBLIC", False)
    monkeypatch.setattr(release_gate, "_is_admin", lambda key: key == "admin-key")
    catalogs = [c for c in (properties.ENTITY_FIELDS_MODULES, properties.ENTITY_PROPERTIES) if dict.get(c, "clinical-trials")]
    for c in catalogs:
        c.hidden["clinical-trials"] = dict.pop(c, "clinical-trials")
    yield
    for c in catalogs:
        c["clinical-trials"] = c.hidden.pop("clinical-trials")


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
    with client.application.test_request_context("/trial-statuses", headers={"Authorization": "Bearer admin-key"}):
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
    assert release_gate.hidden_values_filter("contributor-roles") is None


def test_hidden_values_left_out_of_lists_until_launch(monkeypatch):
    monkeypatch.setattr(release_gate.settings, "CLINICAL_TRIALS_PUBLIC", False)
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

    from clinical_trials.fields import EMPTY_FIELD_REFUSALS

    # a field no trial holds yet refuses every use until it is filled (oxjob #3255), group_by included
    groupable = {param_of(r["path"]) for r in FIELDS if r.get("group_by")} - set(EMPTY_FIELD_REFUSALS)
    refused = {p: (group_by_rejection(fields_dict[p]) if p in fields_dict else "no field") for p in groupable}
    assert {p: why for p, why in refused.items() if why} == {}


TODAY = {"day-one", "build", "matching", "links"}      # the default CLINICAL_TRIALS_FILLED_STEPS
CLASSIFIED = [
    "primary_topic.id", "primary_topic.subfield.id", "primary_topic.field.id", "primary_topic.domain.id", "topics.id",
    "topics.subfield.id", "topics.field.id", "topics.domain.id", "keywords.id", "sustainable_development_goals.id"]


@pytest.fixture
def fields_when_filled(monkeypatch):
    """clinical_trials.fields as it boots with these steps filled; the module is put back after the test."""
    import importlib

    import clinical_trials.fields as module

    saved = dict(module.__dict__)
    # the reload binds sys.modules["settings"], which another test may have swapped for a stub
    monkeypatch.setitem(sys.modules, "settings", module.settings)

    def load(steps):
        monkeypatch.setattr(module.settings, "CLINICAL_TRIALS_FILLED_STEPS", frozenset(steps))
        return importlib.reload(module)

    yield load
    module.__dict__.clear()
    module.__dict__.update(saved)


def test_filters_no_trial_can_fill_refuse_with_why(fields_when_filled):
    """oxjob #3255: a filter on a field no trial holds, or on a registry OpenAlex holds no records from, answers a JSON
    400 that says why and what to use, never a silent 0; the served registries and filled fields still filter."""
    from core.exceptions import APIQueryParamsError
    from core.validate import group_by_rejection

    module = fields_when_filled(TODAY)
    fields_dict, served = module.fields_dict, module.SERVED_REGISTRIES
    assert served <= set(REGISTRY_KEYS)
    assert set(module.EMPTY_FIELD_REFUSALS) == {*CLASSIFIED, "has_content.markdown"}
    closed = set(module.EMPTY_FIELD_REFUSALS) | {f"ids.{k}" for k in REGISTRY_KEYS if k not in served}
    assert {p for p, f in fields_dict.items() if f.filter_refusal} == closed
    assert len(closed) == 34    # 23 registries with no records and 11 fields no trial holds (21 Dec 2026)
    for p in ("ids.eudract", "has_content.markdown", *CLASSIFIED):
        with pytest.raises(APIQueryParamsError, match="can't be used as a filter"):
            url_query(fields_dict, f"{p}:x")
        assert group_by_rejection(fields_dict[p])
        assert fields_dict[p].unlisted
    assert "secondary_ids" in fields_dict["ids.eudract"].filter_refusal
    assert url_query(fields_dict, "ids.nct:NCT01131676") and not fields_dict["ids.nct"].filter_refusal


def test_the_classifiers_step_opens_the_topic_keyword_and_sdg_filters(fields_when_filled):
    """oxjob #4249: one env var opens the record fields and their filters together; has_content still refuses."""
    from core.exceptions import APIQueryParamsError
    from core.validate import group_by_rejection

    module = fields_when_filled(TODAY | {"classifiers"})
    fields_dict = module.fields_dict
    assert set(module.EMPTY_FIELD_REFUSALS) == {"has_content.markdown"}
    stored = {"primary_topic.id": ("T10109", "https://openalex.org/T10109"),
              "topics.id": ("T10109", "https://openalex.org/T10109"),
              "keywords.id": ("cancer", "https://openalex.org/keywords/cancer"),
              "sustainable_development_goals.id": ("3", "https://metadata.un.org/sdg/3"),
              **{f"{t}.{level}.id": ("27", f"https://openalex.org/{level}s/27")
                 for t in ("primary_topic", "topics") for level in ("subfield", "field", "domain")}}
    assert set(stored) == set(CLASSIFIED)
    for p, (value, url) in stored.items():
        assert repr(url) in str(url_query(fields_dict, f"{p}:{value}")), p      # the value the index stores
        assert not group_by_rejection(fields_dict[p]) and not fields_dict[p].unlisted, p
    with pytest.raises(APIQueryParamsError, match="can't be used as a filter"):
        url_query(fields_dict, "has_content.markdown:true")
    assert fields_dict["has_content.markdown"].unlisted


@pytest.mark.parametrize("works_public, today, classified", [("0", "27.1.0", "27.3.0"), ("1", "27.2.0", "27.4.0")])
def test_the_classifiers_step_moves_the_catalog_and_its_version_together(works_public, today, classified):
    """One version never names two catalogs (oxjob #4249), each booted in a process of its own."""
    import json
    import os
    import subprocess

    boot = ("import json; from core.properties import render_properties; r = render_properties(); "
            "print(json.dumps([r['meta']['version'], sorted(r['properties'].get('clinical-trials', []))]))")

    def catalog(steps, public="1"):
        env = {**os.environ, "PYTHONPATH": ".", "CLINICAL_TRIALS_PUBLIC": public,
               "CLINICAL_TRIALS_WORKS_PUBLIC": works_public, "CLINICAL_TRIALS_FILLED_STEPS": ",".join(steps)}
        run = subprocess.run([sys.executable, "-W", "ignore", "-c", boot], env=env, capture_output=True, text=True)
        assert run.returncode == 0, run.stderr[-2000:]
        version, names = json.loads(run.stdout.strip().splitlines()[-1])
        return version, set(names)

    before, after = catalog(TODAY), catalog(TODAY | {"classifiers"})
    assert (before[0], after[0]) == (today, classified)
    assert before[1] < after[1]
    assert after[1] - before[1] == {*CLASSIFIED, "primary_topic", "topics", "keywords", "sustainable_development_goals"}
    assert catalog(TODAY | {"classifiers"}, public="0") == catalog(TODAY, public="0")     # hidden trials: no change


def test_every_contract_search_has_a_field():
    searched = {param_of(r["path"]) for r in FIELDS if r.get("search") and not r["path"].endswith("[]")}
    assert {p for p in searched if f"{p}.search" not in fields_dict} == set()


@pytest.mark.parametrize("param", [
    "investigators.raw_author_name", "investigators.raw_affiliation_strings", "sponsors.raw_institution_name",
    "sites.raw_institution_name", "secondary_ids"])
def test_printed_names_are_searched_as_text(param):
    """A person's or an institution's trials, matched or not (SCHEMA § 13): every word, the phrase boosted, as works'
    raw_author_name.search; never a nested query, so it ANDs with a same-entry filter on the root copies."""
    field = fields_dict[f"{param}.search"]
    field.value = "cleveland clinic"
    from tests.unit.test_alias_dois_2957 import _clauses

    q = list(_clauses(field.build_query().to_dict()))
    assert {"match": {param: {"query": "cleveland clinic", "operator": "and"}}} in q
    assert {"match_phrase": {param: {"query": "cleveland clinic", "boost": 2}}} in q
    assert getattr(field, "nested_path", None) is None


@pytest.mark.parametrize("index,ranked", [("clinical-trials", True), ("works-v33", False)])
def test_a_trial_search_filter_ranks_by_relevance(index, ranked):
    """As its OQL echo does (any `.search` leaf), so the URL and the echo answer in the same order."""
    from elasticsearch_dsl import Search

    from core.shared_view import apply_sorting

    params = {"filters": [{"investigators.raw_author_name.search": "zinman"}], "search": None, "sort": None,
              "cursor": None, "sample": None, "group_by": None}
    s = apply_sorting(params, fields_dict, ["-cited_by_count", "id"], index, Search())
    assert (s.to_dict().get("sort", [None])[0] == "_score") is ranked


def test_an_outcome_list_search_reads_its_measures():
    field = fields_dict["primary_outcomes.search"]
    field.value = "mortality"
    q = str(field.build_query().to_dict())
    assert "primary_outcomes.measure" in q and "time_frame" not in q and "secondary_outcomes" not in q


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
        assert "phases" in ENTITY_PROPERTIES["clinical-trials"]
    assert "clinical-trials" not in ENTITY_PROPERTIES      # no request: boot-time catalogs


def test_oqo_answers_non_admins_as_an_unknown_entity(client, hidden):
    body = {"oqo": {"get_rows": "clinical-trials", "filter_rows": [{"column_id": "phases", "value": 3,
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


HIDDEN_BOOT = """
import json
from app import create_app
from clinical_trials import vocabularies
vocabularies._counts = lambda vocab: 1 / 0          # no ordinary answer may ask the trials index
c = create_app().test_client()
def get(path): return c.get(path).get_json()
from contributor_roles.schemas import ContributorRolesSchema
print(json.dumps({
    "entities": [e["id"] for e in get("/meta/entities")["results"]],
    "roles": len(get("/contributor-roles/config")["values"]), "role_fields": list(ContributorRolesSchema().fields),
    "link_types": [v["id"] for v in get("/link-types/config")["values"]],
    "properties": sorted(get("/properties")["properties"]),
    "role_properties": sorted(get("/properties/contributor-roles")["properties"]["contributor-roles"]),
    "version": get("/properties")["meta"]["version"],
    "term": ContributorRolesSchema(context={"display_relevance": False}, only=("standard_terms",)).dump(
        {"standard_terms": [{"vocabulary": "JATS", "term": "x", "url": None, "match": "exact"}]})["standard_terms"][0],
    "name": __import__("query_translation.oql_renderer", fromlist=["x"])._builtin_name("contributor-roles", "study-chair"),
}))
"""


@pytest.mark.parametrize("switch, public", [("1", True), ("0", False), (None, False)])
def test_the_switch_hides_every_list_at_boot(switch, public):
    """CLINICAL_TRIALS_PUBLIC=0, or unset, as on an app nobody set it on: in a process of its own, config, catalogs and
    role fields read as before trials existed, so the launch code can land hidden and the switch is the whole launch."""
    import json
    import os
    import subprocess
    import sys

    from core.properties import PROPERTIES_VERSION

    env = {k: v for k, v in os.environ.items() if k != "CLINICAL_TRIALS_PUBLIC"} | {"PYTHONPATH": "."}
    if switch is not None:
        env["CLINICAL_TRIALS_PUBLIC"] = switch
    run = subprocess.run([sys.executable, "-W", "ignore", "-c", HIDDEN_BOOT], env=env, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr[-2000:]
    seen = json.loads(run.stdout.strip().splitlines()[-1])
    assert (len(seen["entities"]), seen["roles"]) == ((33, 21) if public else (30, 16))
    for name in release_gate.TRIAL_NAMES:
        assert (name in seen["entities"]) is public
    assert len(seen["link_types"]) == 11 and "link-types/results" not in seen["link_types"]   # none of them a trial's
    assert ("clinical_trials_count" in seen["role_fields"]) is public
    assert ("clinical_trials_count" in seen["role_properties"]) is public
    assert ("clinical-trials" in seen["properties"]) is public
    assert (seen["name"] == "Study chair") is public
    assert (seen["version"] == PROPERTIES_VERSION) is public          # one version never names two catalogs
    assert ("match" in seen["term"]) is public                        # whatever the roles index already holds


def test_a_failing_trials_index_is_asked_once_per_role_list(monkeypatch):
    from elasticsearch import ConnectionError
    from clinical_trials import vocabularies

    asked = []

    def down(vocab):
        asked.append(vocab)
        raise ConnectionError("no node")
    monkeypatch.setattr(vocabularies, "_counts", down)
    monkeypatch.setattr(vocabularies, "_counts_down_until", {})
    assert [vocabularies.trials_count("contributor-roles", f"role-{i}") for i in range(21)] == [None] * 21
    assert asked == ["contributor-roles"]
    monkeypatch.setattr(vocabularies, "_counts", lambda vocab: {"a": 3})
    monkeypatch.setattr(vocabularies, "_counts_down_until", {"contributor-roles": 1.0})      # the minute has passed
    assert vocabularies.trials_count("contributor-roles", "a") == 3
    assert vocabularies.trials_count("contributor-roles", None) is None                      # ?select= without the id


def test_the_config_lists_are_the_contracts():
    """config/*.yaml (OQL names and the values the validator takes) says what the schema contract says."""
    from clinical_trials.vocabularies import VALUES
    from core.entities import get_entity_type
    from query_translation.oql_renderer import is_vocab_member, vocab_name_to_code

    for vocab, rows in VALUES.items():
        held = {v["id"]: v["display_name"] for v in get_entity_type(vocab).values}
        ours = {f"{vocab}/{slug}": row["display_name"] for slug, row in rows.items()}
        assert ours.items() <= held.items() and (vocab == "contributor-roles" or ours == held), vocab
    assert vocab_name_to_code("intervention-types", "Biological/Vaccine") == "biological"


@pytest.mark.parametrize("typed, fix", [("Biological/Vaccine", "biological"), ("Procedure/Surgery", "procedure"),
                                        ('"Dietary Supplement"', "dietary-supplement"), ("banana", None)])
def test_a_typed_name_answers_with_its_id(client, typed, fix):
    """Two treatment types' names hold a slash, which once read as an entity's path (Biological/Vaccine -> vaccine)."""
    r = client.get("/", query_string={"oql": f"get clinical-trials where intervention type is {typed}"})
    assert r.status_code == 400
    error = str(r.get_json()["validation"]["errors"])
    assert "is not a valid intervention-types code" in error
    assert f"Did you mean '{fix}'" in error if fix else "Did you mean" not in error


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


def test_ordinary_vocabulary_names_never_ask(app_ctx, hidden, monkeypatch):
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

    saved = dict(schemas.__dict__)
    # the reload binds sys.modules["settings"], which another test may have swapped for a stub
    monkeypatch.setitem(sys.modules, "settings", schemas.settings)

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
        # contract v2 (SCHEMA §§ 3, 12): day-one numbers and lists on every record, empty when the trial has none
        assert (first["phases"], first["masking"], first["secondary_ids"], first["sponsors"]) == ([], None, [], [])
        assert first["conditions_mesh"] == []
        assert not {"lead_sponsor", "collaborators", "design_details", "registration_works"} & set(first)
        assert not {"has_content", "content_urls"} & set(first)       # until content.openalex.org serves them
        lead = {"institution": {"id": "https://openalex.org/I1", "display_name": "Boehringer Ingelheim",
                                "type": "company"}, "raw_institution_name": "Boehringer Ingelheim", "is_lead": True,
                "role": "x"}
        v2 = dump({"day-one", "build"}, {"id": "https://openalex.org/R1", "phases": [3], "masking": 2,
                                         "secondary_ids": ["1245.25", "2009-016178-33"], "sponsors": [lead]})
        assert (v2["phases"], v2["masking"], v2["secondary_ids"]) == ([3], 2, ["1245.25", "2009-016178-33"])
        assert v2["sponsors"] == [{"institution": {"display_name": "Boehringer Ingelheim", "country_code": None,
                                                   "type": "company"},
                                   "raw_institution_name": "Boehringer Ingelheim", "is_lead": True}]
        later = dump({"day-one", "build", "matching", "links"}, {"id": "https://openalex.org/R1", "sponsors": [lead]})
        assert later["institutions"] == [] and later["awards"] == [] and later["cited_by_count"] is None
        assert later["sponsors"][0]["institution"]["id"] == "https://openalex.org/I1"     # matched: served now
        ours = {"primary_topic", "topics", "keywords", "sustainable_development_goals"}
        assert not ours & set(later)
        opened = dump(TODAY | {"classifiers"}, {"id": "https://openalex.org/R1"})     # oxjob #4249
        assert {k: opened[k] for k in ours} == {"primary_topic": None, "topics": [], "keywords": [],
                                                "sustainable_development_goals": []}
        assert not {"has_content", "content_urls"} & set(opened)
        topic = {"id": "https://openalex.org/T10109", "display_name": "Diabetes", "score": 0.9,
                 **{k: {"id": f"https://openalex.org/{k}s/27", "display_name": "x"}
                    for k in ("subfield", "field", "domain")}}
        assert dump(TODAY | {"classifiers"}, {"primary_topic": topic})["primary_topic"] == topic
    finally:
        monkeypatch.undo()
        schemas.__dict__.clear()
        schemas.__dict__.update(saved)     # the module as it was, without importing it again


# --- OQL: the clinical-trials noun, admins only (oxjob #3262) ------------------------------------------------------

def _parse(text):
    from query_translation.oql_parser import parse_oql_to_oqo
    return parse_oql_to_oqo(text)


def test_oql_noun_reads_for_admins_only(app_ctx, hidden):
    from query_translation.oql_parser import OQLParseError

    text = "get clinical-trials where phases is 3, highest enrollment first"
    with app_ctx("/", headers={"Authorization": "Bearer viewer-key"}):     # first, so a cache it fills can't leak
        for t in (text, "get clinical trials where start_year > 2019"):
            with pytest.raises(OQLParseError) as e:
                _parse(t)
            assert "unknown entity type" in str(e.value)
    with app_ctx("/", headers={"Authorization": "Bearer admin-key"}):
        oqo = _parse(text)
        assert oqo.get_rows == "clinical-trials"
        assert [(s.column_id, s.direction) for s in oqo.sort_by] == [("enrollment", "desc")]
        assert [(f.column_id, f.value) for f in oqo.filter_rows] == [("phases", 3)]
        assert _parse("get clinical trials where start_year > 2019").get_rows == "clinical-trials"
        spaced = _parse("get clinical trials, highest enrollment first")
        assert (spaced.get_rows, [(s.column_id, s.direction) for s in spaced.sort_by]) == (
            "clinical-trials", [("enrollment", "desc")])


def test_ordinary_oql_never_asks_the_gate(app_ctx, monkeypatch):
    monkeypatch.setattr(release_gate, "trials_visible", lambda: pytest.fail("asked the gate"))
    with app_ctx("/"):
        for text in ("get works from 2020, most cited first", "get awards, highest amount first", "get authors"):
            _parse(text)


@pytest.mark.parametrize("direction", ["desc", "asc"])
def test_every_trial_sort_reads_back(app_ctx, hidden, direction):
    """The echo's order words (`, highest enrollment first`) parse to the sort they came from."""
    from query_translation.oqo import OQO, SortBy
    from query_translation.oql_core import render_core

    with app_ctx("/", headers={"Authorization": "Bearer admin-key"}):
        wrong = {}
        for p in sorted({param_of(r["path"]) for r in FIELDS if r.get("sort")}):
            text = render_core(OQO(get_rows="clinical-trials", sort_by=[SortBy(p, direction)]))
            got = [(s.column_id, s.direction) for s in _parse(text).sort_by] if text else None
            default = (p, direction) == ("cited_by_count", "desc")     # the default order is never written
            if got != ([] if default else [(p, direction)]):
                wrong[p] = (text, got)
            elif p.endswith("_date") and not re.search(r", (latest|earliest) ", text):    # a date reads as one
                wrong[p] = (text, got)
        assert wrong == {}


def test_every_trial_search_reads_back(app_ctx, hidden):
    """Each named search's echo (`investigators raw author name has (…)`) parses to the same search, including the two
    whose word also names an exact filter: `acronym has (catt)`, `registration number has (…)` (SCHEMA § 10)."""
    from query_translation.oql_core import render_core
    from query_translation.url_parser import parse_url_to_oqo

    with app_ctx("/", headers={"Authorization": "Bearer admin-key"}):
        wrong = {}
        for p in sorted(p for p in fields_dict if p.endswith(".search") and p != "default.search"):
            oqo = parse_url_to_oqo("clinical-trials", filter_string=f"{p}:catt")
            text = render_core(oqo)
            back = _parse(text)
            if back.to_dict()["filter_rows"] != oqo.to_dict()["filter_rows"] or render_core(back) != text:
                wrong[p] = text
        assert wrong == {}
        assert "where registration number has NCT01131676" in render_core(
            parse_url_to_oqo("clinical-trials", filter_string="registration_number.search:NCT01131676"))
        assert [f.column_id for f in _parse("get clinical-trials where acronym is (CATT)").filter_rows] == ["acronym"]


@pytest.mark.parametrize("text,sort", [("get awards, highest amount first", ("amount", "desc")),
                                       ("get keywords, lowest works count first", ("works_count", "asc"))])
def test_any_list_reads_its_order(app_ctx, text, sort):
    with app_ctx("/"):
        assert [(s.column_id, s.direction) for s in _parse(text).sort_by] == [sort]


def test_a_timestamp_reads_as_a_date(app_ctx, hidden):
    from query_translation.oql_parser import OQLParseError

    with app_ctx("/", headers={"Authorization": "Bearer admin-key"}):
        oqo = _parse("get clinical-trials where updated date is (2026-12-10T23:51:43.060Z)")
        assert oqo.filter_rows[0].value == "2026-12-10T23:51:43.060Z"
        assert _parse("get clinical-trials where start date > 2024-01-01").filter_rows[0].value == "2024-01-01"
        for moment in ("2026-12-10T23:51:43.060123456Z", "2026-12-10T23:51:43+0200"):
            assert _parse(f"get clinical-trials where updated date > {moment}").filter_rows[0].value == moment
        with pytest.raises(OQLParseError):
            _parse("get clinical-trials where updated date is (2026-13-45T99:99)")


@pytest.mark.parametrize("param", ["registration_number", "acronym", "display_name", "text.search",
                                   "conditions.search", "investigators.raw_author_name.search",
                                   "sites.raw_institution_name.search"])
def test_text_fields_refuse_group_by(param):
    from core.validate import group_by_rejection

    assert group_by_rejection(fields_dict[param])     # a group_by there reached ES and answered 500


TRIAL_OQL = "get clinical-trials where enrollment > 100 and phases is 3, highest enrollment first"
EDITOR_PATHS = ["/validate?q=", "/parse-context?q=", "/oql-phrases?q=", "/query/orders?q="]


def test_the_noun_reads_after_launch(monkeypatch):
    """Once trials are public (no gate), both spellings still name them."""
    from core import properties
    from query_translation import oql_lang

    public = dict(properties.ENTITY_FIELDS_MODULES, **properties.HIDDEN_ENTITY_FIELDS_MODULES)
    monkeypatch.setattr(properties, "ENTITY_FIELDS_MODULES",
                        properties.GatedEntities(public, properties.HIDDEN_ENTITY_FIELDS_MODULES))
    monkeypatch.setattr(release_gate, "trials_visible", lambda: pytest.fail("asked the gate after launch"))
    assert oql_lang.entity_named("clinical trials") and oql_lang.entity_named("clinical-trials")


def test_oql_answers_a_non_admin_the_same_after_an_admin_warmed_every_cache(client, hidden, monkeypatch):
    """Each OQL entry point answers a viewer and an anonymous caller exactly as it did before an admin ran trial OQL
    in the same process (which fills the per-entity field, word and order caches)."""
    import urllib.parse

    from query_translation import oql_lang
    from query_translation.oql_core import render_core

    for cache in ("_ENTITY_FALLBACK_CACHE", "_ENTITY_WORD_INDEX_CACHE", "_ENTITY_WORD_CACHE"):
        monkeypatch.setattr(oql_lang, cache, {})      # truly cold: earlier tests warmed them as an admin

    q = urllib.parse.quote(TRIAL_OQL)
    paths = [p + q for p in EDITOR_PATHS] + ["/query/oql/" + q, "/parse-context?q=get%20", "/parse-context?q="]

    def answers(headers):
        out = {p: (r.status_code, r.get_json()) for p in paths for r in [client.get(p, headers=headers)]}
        r = client.post("/", json={"oql": TRIAL_OQL}, headers=headers)
        out["POST /"] = (r.status_code, r.get_json())
        r = client.get("/?oql=" + q, headers=headers)
        out["GET /?oql="] = (r.status_code, r.get_json())
        return out

    callers = [{}, {"Authorization": "Bearer viewer-key"}]
    cold = [answers(h) for h in callers]
    assert cold[1]["GET /?oql="][0] == 400 and "unknown entity" in str(cold[1]["GET /?oql="][1])
    with client.application.test_request_context("/", headers={"Authorization": "Bearer admin-key"}):
        render_core(_parse(TRIAL_OQL))                      # warms the field, word and order caches
        assert oql_lang._entity_fallback("clinical-trials") and oql_lang._entity_word_index("clinical-trials")
    assert "clinical-trials" in oql_lang._ENTITY_FALLBACK_CACHE and "clinical-trials" in oql_lang._ENTITY_WORD_INDEX_CACHE
    assert oql_lang._ENTITY_WORD_CACHE.get(("clinical-trials", "enrollment"))      # a trial word is cached
    admin = {p: client.get(p, headers={"Authorization": "Bearer admin-key"}).get_json() for p in paths[:2]}
    assert admin[paths[0]] != cold[1][paths[0]]             # the admin does read trials
    assert [answers(h) for h in callers] == cold
    with client.application.test_request_context("/", headers={"Authorization": "Bearer viewer-key"}):
        assert oql_lang._entity_fallback("clinical-trials") == {}
        assert oql_lang._entity_word_index("clinical-trials") == {}
        assert oql_lang._entity_word("clinical-trials", "enrollment") is None
