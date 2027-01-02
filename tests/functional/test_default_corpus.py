"""The default corpus, before and after expansion works join it (oxjob #1437, core/default_corpus.py).

Each test captures the Elasticsearch query a request builds (nothing reaches a cluster), for every row of
WORKS_DEFAULT_CORPUS (core, all) x (no corpus, core, expansion, all, include_xpac=true, include_xpac=false,
preview=merged).

    PYTHONPATH=. venv/bin/python -m pytest tests/functional/test_default_corpus.py -q
"""
import json
import sys
from unittest.mock import patch
from urllib.parse import quote

import pytest

from core import default_corpus as default_corpus_module
from core import rerank, vector_index
from core.default_corpus import default_corpus
from tests.functional.test_default_view_everywhere import VISIBLE, _any_query, _has, _list_query, _Response

NOT_PULLED = {"bool": {"must_not": [{"term": {"is_pulled": "true"}}]}}

# (setting, what the request says) -> (the is_xpac condition, parts of other works hidden)
TODAY = {
    "": ("false", True),
    "corpus=core": ("false", True),
    "corpus=expansion": ("true", False),
    "corpus=all": (None, False),
    "include_xpac=true": (None, False),
    "include_xpac=false": ("false", True),
    "include-xpac=false": ("false", True),
    "include_xpac=": ("false", True),
}
MERGED = {
    "": (None, True),
    "corpus=core": ("false", True),
    "corpus=expansion": ("true", True),
    "corpus=all": (None, True),
    "include_xpac=true": (None, True),
    "include_xpac=false": ("false", True),   # asks for expansion works to be left out: as corpus=core
    "include-xpac=false": ("false", True),
    "include_xpac=": (None, True),   # says nothing
}


def _plus_preview(rows):
    return {"&".join(p for p in (said, "preview=merged") if p): want for said, want in rows.items()}


ROWS = [(setting, said, want) for setting, rows in (
    ("core", {**TODAY, **_plus_preview(MERGED)}),
    ("all", {**MERGED, **_plus_preview(MERGED)}),
) for said, want in rows.items()]
every_row = pytest.mark.parametrize("setting,said,want", ROWS, ids=[f"{s}-{q or 'none'}" for s, q, _ in ROWS])


@pytest.fixture
def switch(monkeypatch):
    def set_to(value):
        monkeypatch.setattr(default_corpus_module.settings, "WORKS_DEFAULT_CORPUS", value, raising=False)
    return set_to


def _xpac(body):
    """The values of every is_xpac condition in a query."""
    if isinstance(body, dict):
        own = [str(body["term"]["is_xpac"]).lower()] if "is_xpac" in (body.get("term") or {}) else []
        return own + [v for child in body.values() for v in _xpac(child)]
    if isinstance(body, (list, tuple)):
        return [v for child in body for v in _xpac(child)]
    return []


def _check(body, want):
    xpac, parts_hidden = want
    assert _xpac(body) == ([] if xpac is None else [xpac])
    assert _has(body, VISIBLE) == parts_hidden
    assert _has(body, NOT_PULLED)   # pulled works: hidden whatever the corpus


def _oql(said, rest=""):
    """(OQL text, query string) for a request that names its corpus in the query itself."""
    params = said.split("&") if said else []
    words = {"corpus=core": " (core corpus)", "corpus=expansion": " (expansion corpus)", "corpus=all": " (all corpora)"}
    corpus = next((words[p] for p in params if p in words), "")
    return f"works{corpus}{rest}", "&".join(p for p in params if p not in words)


@every_row
@pytest.mark.parametrize("view", ["filter=type:dataset", "group_by=type", "search=kelp", "search.title=kelp"])
def test_works_list_group_by_and_search(client, switch, setting, said, want, view):
    switch(setting)
    _check(_list_query(client, f"/works?{view}&{said}"), want)


@every_row
@pytest.mark.parametrize("rest", ["", " where type is dataset", " where full text has kelp", " group by type"])
def test_oql(client, switch, setting, said, want, rest):
    switch(setting)
    text, params = _oql(said, rest)
    _check(_list_query(client, f"/?oql={quote(text)}&{params}"), want)


@every_row
def test_oqo_by_post(client, switch, setting, said, want):
    switch(setting)
    params = said.split("&") if said else []
    oqo = {"get_rows": "works"}
    oqo.update(p.split("=") for p in params if p.startswith("corpus="))
    captured = []

    def fake(s, _params):
        captured.append(s.to_dict())
        return _Response()

    with patch("query_translation.execution.execute_search", side_effect=fake):
        try:
            client.post("/?" + "&".join(p for p in params if not p.startswith("corpus=")), json={"oqo": oqo})
        except Exception:  # noqa: BLE001 the stub response can't always be rendered; the query was built
            pass
    _check(captured[0], want)


@every_row
@pytest.mark.parametrize("door", ["url", "oql"])
def test_semantic_search(client, switch, monkeypatch, setting, said, want, door):
    """The vector index knows no corpus: what is checked on the works index is the whole rule."""
    import core.shared_view
    switch(setting)
    for module in (core.shared_view.settings, sys.modules["settings"]):
        monkeypatch.setattr(module, "USE_VECTOR_INDEX", True, raising=False)
    checked = []

    def nearest(_vector, _filters, _id_filter, _k, recheck, _connection):
        checked.append(recheck)
        raise RuntimeError("stop here")

    monkeypatch.setattr(vector_index, "embed_query", lambda text: [0.1] * 4)
    monkeypatch.setattr(vector_index, "_nearest", nearest)
    if door == "url":
        url = f"/works?search.semantic=kelp&{said}"
    else:
        text, params = _oql(said, ' where title & abstract is similar to "kelp"')
        url = f"/?oql={quote(text)}&{params}"
    try:
        client.get(url)
    except RuntimeError:
        pass
    _check(checked[0], want)


@every_row
@pytest.mark.parametrize("path", ["/autocomplete/works?q=handbook", "/autocomplete?q=handbook%20of%20kelp"])
def test_autocomplete_suggests_expansion_works_whatever_the_corpus(client, switch, setting, said, want, path):
    switch(setting)
    bodies = _any_query(client, f"{path}&{said}")
    assert not any(_xpac(b) for b in bodies)
    assert any(_has(b, VISIBLE) for b in bodies) == want[1]
    assert any(_has(b, NOT_PULLED) for b in bodies)


@pytest.mark.parametrize("setting", ["core", "all"])
@pytest.mark.parametrize("path", ["/v2/works?filter=type:dataset", "/works/stats/?filter=type:dataset",
                                  "/works/filters/type:dataset?x=1"])
@pytest.mark.parametrize("said", ["", "&preview=merged"])
def test_doors_without_a_corpus_already_answer_as_the_merged_default(client, switch, setting, path, said):
    switch(setting)
    bodies = _any_query(client, path + said, multi_only="/filters/" in path) if "/v2/" not in path \
        else [_list_query(client, path + said)]
    for body in bodies:
        _check(body, (None, True))


@pytest.mark.parametrize("setting,also", [("all", ""), ("core", "&preview=merged")])
@pytest.mark.parametrize("corpus", ["", "&corpus=all", "&corpus=core", "&corpus=expansion"])
def test_the_include_parameters_bring_parts_and_pulled_works_back(client, switch, setting, also, corpus):
    switch(setting)
    text, _ = _oql(corpus.strip("&"))
    for url in (f"/works?per_page=1{corpus}{also}", f"/?oql={quote(text)}{also}"):
        body = _list_query(client, url + "&include_parts=true&include_pulled=true")
        assert not _has(body, VISIBLE) and not _has(body, NOT_PULLED)
        assert _has(_list_query(client, url + "&include_parts=true"), NOT_PULLED)
        assert _has(_list_query(client, url + "&include_pulled=true"), VISIBLE)


@pytest.mark.parametrize("setting", ["core", "all"])
def test_the_is_xpac_filter_still_picks_one_corpus(client, switch, setting):
    switch(setting)
    for value in ("false", "true"):
        for url in (f"/works?filter=is_xpac:{value}", f"/?oqo={quote(json.dumps(_xpac_oqo(value)))}"):
            _check(_list_query(client, url), (value, value == "false" or setting == "all"))


def _xpac_oqo(value):
    return {"get_rows": "works", "filter_rows": [{"column_id": "is_xpac", "value": value}]}


@pytest.mark.parametrize("setting,also,unsaid", [("core", "", "core"), ("all", "", "all"), ("core", "preview=merged", "all")])
def test_the_translation_leaves_out_the_default_corpus_and_says_any_other(client, switch, setting, also, unsaid):
    switch(setting)
    words = {"core": "core corpus", "expansion": "expansion corpus", "all": "all corpora"}
    for corpus in (None, "core", "expansion", "all"):
        query = f"corpus={corpus}&" if corpus else ""
        out = client.get(f"/query/oxurl/works?{query}{also}").get_json()
        if corpus in (None, unsaid):
            assert "corpus" not in out["oqo"] and "corpus" not in out["oxurl"] and "corp" not in out["oql"]
        else:
            assert out["oqo"]["corpus"] == corpus and f"corpus={corpus}" in out["oxurl"]
            assert words[corpus] in out["oql"]
            back = client.get(f"/query/oql/{quote(out['oql'])}?{also}").get_json()
            assert back["oqo"] == out["oqo"]
    # a list of anything else has no corpus, and no warning about one
    out = client.get(f"/query/oql/authors?{also}").get_json()
    assert "corpus" not in out["oqo"] and not out["validation"].get("warnings")


@pytest.mark.parametrize("url", ["/works?preview=banana", "/v2/works?preview=banana", "/?oql=works&preview=banana",
                                 "/autocomplete/works?q=kelp&preview=banana"])
def test_a_preview_that_does_not_exist_is_a_400(client, url):
    res = client.get(url)
    assert res.status_code == 400 and "preview takes one value, merged" in json.dumps(res.get_json())


def test_preview_is_a_works_parameter(client):
    res = client.get("/authors?preview=merged")
    assert res.status_code == 400 and "preview is not a valid parameter" in res.get_json()["message"]


def test_an_unknown_setting_is_todays_default(switch):
    for value, default in (("core", "core"), ("all", "all"), ("", "core"), ("al", "core")):
        switch(value)
        assert default_corpus() == default


def test_a_reranked_order_is_cached_apart_for_each_default(client, switch):
    def key(url):
        with client.application.test_request_context(url):
            from flask import request
            return rerank.cache_key(request, "works")

    switch("core")
    today, preview = key("/works?search=kelp"), key("/works?search=kelp&preview=merged")
    switch("all")
    assert len({today, preview, key("/works?search=kelp")}) == 3


@pytest.mark.parametrize("setting,corpus,core_only", [
    ("core", "core", True), ("core", "all", True), ("all", "all", False), ("all", "core", True)])
def test_co_authors_share_a_work_in_the_default_corpus(switch, setting, corpus, core_only):
    from query_translation import analytics
    switch(setting)
    sent = []

    def search(_index, _connection, body, *_a, **_k):
        sent.append(body)
        return {"aggregations": {"k": {"buckets": []}}}

    with patch.object(analytics, "_search", search):
        analytics._coauthor_keys("works", "walden", ["A5023888391"], "authorships.author.id", "authorships.author.id",
                                 None, "co-author", corpus)
    _check(sent[0], ("false" if core_only else None, True))


AFTER = [("all", ""), ("core", "&preview=merged")]


@pytest.mark.parametrize("setting,also", AFTER + [("core", "")])
def test_the_include_xpac_false_filter_clause_leaves_expansion_works_out(client, switch, setting, also):
    switch(setting)
    for view in ("", "&group_by=type", "&search=kelp"):
        _check(_list_query(client, f"/works?filter=include_xpac:false,type:dataset{view}{also}"), ("false", True))


@pytest.mark.parametrize("setting,also", AFTER)
def test_a_corpus_named_in_the_query_wins_over_include_xpac_false(client, switch, setting, also):
    switch(setting)
    for corpus, want in (("all corpora", (None, True)), ("expansion corpus", ("true", True))):
        _check(_list_query(client, f"/?oql={quote(f'works ({corpus})')}&include_xpac=false{also}"), want)


@pytest.mark.parametrize("setting,also", AFTER + [("core", "")])
def test_a_corpus_with_include_xpac_false_or_an_is_xpac_filter_is_still_a_400(client, switch, setting, also):
    switch(setting)
    for said in ("corpus=core&include_xpac=false", "corpus=all&include-xpac=false", "corpus=all&filter=is_xpac:false",
                 "corpus=all&filter=include_xpac:false"):
        res = client.get(f"/works?{said}{also}")
        assert res.status_code == 400 and "cannot be combined" in res.get_json()["message"], said


@pytest.mark.parametrize("setting,also", AFTER)
def test_the_echo_of_include_xpac_false_names_the_core(client, switch, setting, also):
    from query_translation.execution import _echo_oqo
    from query_translation.oqo import OQO
    from query_translation.x_query import build_x_query
    switch(setting)
    for path in ("works?include_xpac=false", "works?filter=include_xpac:false"):
        out = client.get(f"/query/oxurl/{path}{also}").get_json()
        assert out["oqo"]["corpus"] == "core" and "corpus=core" in out["oxurl"] and "(core corpus)" in out["oql"]
    with client.application.test_request_context(f"/?include_xpac=false{also}"):
        assert build_x_query(_echo_oqo(OQO.from_dict({"get_rows": "works"})))["oqo"]["corpus"] == "core"
        # a list of anything else has no corpus to say
        authors = OQO.from_dict({"get_rows": "authors"})
        assert "corpus" not in authors.to_dict() and "core" not in build_x_query(authors)["oql"]


@pytest.mark.parametrize("setting,also", AFTER)
def test_a_walk_back_to_works_keeps_include_xpac_false(client, switch, setting, also):
    from query_translation.oqo import OQO
    from query_translation.walk_exec import Ctx, _core_filter
    switch(setting)
    for said, want in (("include_xpac=false", ("false", True)), ("", (None, True))):
        with client.application.test_request_context(f"/?{said}{also}"):
            oqo = OQO.from_dict({"get_rows": "institutions"})
            _check(_core_filter(oqo, Ctx("walden", None, query=oqo)), want)
