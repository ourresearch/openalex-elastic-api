"""Profile edits laid over the answers (core/open_fixes.py, oxjob #4379). Elasticsearch and users-api are stand-ins: a
tiny evaluator runs the queries we build over works in memory, so every route is checked by the works it returns."""
import copy
import json
import os
import time
import types
from types import SimpleNamespace

import pytest
from elasticsearch_dsl import Q, Search
from elasticsearch_dsl.utils import AttrDict
from flask import Flask, request

from core import open_fixes
from core.filter import filter_records
from core.validate import validate_params
from query_translation.oqo import BranchFilter, LeafFilter
from query_translation.oqo_to_es import _translate
from works.fields import fields_dict
from works.schemas import WorksSchema, source_fields

URL = "https://openalex.org/"
A, B, C = "A5000000001", "A5000000002", "A5000000003"
ORCID = {A: "https://orcid.org/0000-0002-1825-0097", B: "https://orcid.org/0000-0001-5109-3700", C: None}
AUTHORS = {a: {"id": URL + a, "display_name": f"Name {a[-1]}", "type": None, "orcid": ORCID[a],
               "observed_orcids": [ORCID[a]] if ORCID[a] else []} for a in (A, B, C)}


def seat(name, author=None, **more):
    record = AUTHORS[author] if author else {"id": None, "display_name": name, "orcid": None, "observed_orcids": []}
    return {"raw_author_name": name, "author": copy.deepcopy(record), "raw_orcid": None, "is_corresponding": False, **more}


def works():
    return {
        "W10": [seat("Ann Lee", A), seat("Bo Roy", B)],
        "W20": [seat("A. Lee", B, is_corresponding=True), seat("Cy Poe", C)],
        "W30": [seat("Ann Lee", A)],
        "W40": [seat("A Lee")],
        "W50": [seat("Cy Poe", C)],
    }


def add(work, author, name, previous=None):
    return ["add", work, author, name, previous]


def remove(work, author):
    return ["remove", work, author, None, None]


def edit(author, kind, value):
    return [kind, author, value, None, None]


TAKE = add("W20", A, "A. Lee", B)          # B's seat on W20 is A's
FIXES = [TAKE, add("W40", A, "A Lee"), remove("W30", A)]


@pytest.fixture(autouse=True)
def no_lookups(monkeypatch):
    monkeypatch.setattr("core.fields.with_winners", list)
    monkeypatch.setattr("core.merged_ids.prefetch", lambda *a, **k: None)
    monkeypatch.setattr(open_fixes, "_started", True)
    monkeypatch.setattr(open_fixes, "_fixes", None)
    monkeypatch.setattr(open_fixes.settings, "OPEN_FIXES", "on", raising=False)   # other tests stand in a bare `settings`


def use(monkeypatch, rows, only=None):
    monkeypatch.setattr(open_fixes, "_fixes", open_fixes.Fixes(rows, AUTHORS, only))


def matches(q, work_id, seats):
    (kind, body), = q.items()
    if kind == "bool":
        def each(key):
            clauses = body.get(key) or []
            return [matches(x, work_id, seats) for x in (clauses if isinstance(clauses, list) else [clauses])]
        should = each("should")
        need = body.get("minimum_should_match", 0 if body.get("must") or body.get("filter") else 1)
        return all(each("must") + each("filter")) and not any(each("must_not")) and (not should or sum(should) >= need)
    if kind == "match_all":
        return True
    assert kind in ("term", "terms"), kind
    (field, wanted), = body.items()
    wanted = wanted if kind == "terms" else [wanted]
    field = field.replace("__", ".").removesuffix(".lower")
    if field == "id":
        return URL + work_id in wanted
    key = field.removeprefix("authorships_full.author.")
    assert key in ("id", "orcid", "observed_orcids"), field
    held = [v for s in seats for v in (s["author"][key] if key == "observed_orcids" else [s["author"][key]])]
    return any(v in held for v in wanted)


def found(q):
    return {w for w, seats in works().items() if matches(q, w, seats)}


def by_url(param, value):
    s = filter_records(fields_dict, [{param: value}], Search())
    return s.to_dict()["query"]


def by_oqo(node):
    return _translate(node, fields_dict).to_dict()


def dump(work_id, seats, **context):
    doc = AttrDict({"id": URL + work_id, "authorships": seats, "corresponding_author_ids": sorted(
        {s["author"]["id"] for s in seats if s["is_corresponding"] and s["author"]["id"]})})
    return WorksSchema(only=("id", "authorships", "corresponding_author_ids"), context=context).dump(doc)


def authors_of(work_id, seats=None):
    return [s["author"]["id"] and s["author"]["id"][len(URL):]
            for s in dump(work_id, seats or works()[work_id])["authorships"]]


def collection(monkeypatch, *ids):
    monkeypatch.setattr("core.filter.resolve_collection", lambda _id: ("authors", list(ids)))


# ---------- filters ----------

def test_every_route_to_an_author_gives_the_corrected_works(monkeypatch):
    use(monkeypatch, FIXES)
    collection(monkeypatch, A)
    want = {"W10", "W20", "W40"}
    assert found(by_url("author.id", A)) == want
    assert found(by_url("authorships.author.id", URL + A)) == want
    assert found(by_url("author.orcid", ORCID[A])) == want
    assert found(by_url("authorships.author.orcid", ORCID[A].rsplit("/", 1)[1])) == want
    assert found(by_url("author.id", "col_abc")) == want
    assert found(by_oqo(LeafFilter("authorships.author.id", A))) == want
    assert found(by_oqo(LeafFilter("authorships.author.orcid", ORCID[A]))) == want
    assert found(by_oqo(LeafFilter("authorships.author.id", "col_abc", operator="in collection"))) == want


def test_ids_from_a_query_in_parentheses(monkeypatch):
    from query_translation.walk_exec import IdSet
    use(monkeypatch, FIXES)
    assert found(by_oqo(LeafFilter("authorships.author.id", IdSet([URL + A], "a set")))) == {"W10", "W20", "W40"}


def test_a_paper_is_never_on_two_profiles(monkeypatch):
    use(monkeypatch, [TAKE])
    assert "W20" in found(by_url("author.id", A))
    assert found(by_url("author.id", B)) == {"W10"}
    assert found(by_url("author.orcid", ORCID[B])) == {"W10"}
    assert authors_of("W20") == [A, C]


def test_or_lists_and_negation(monkeypatch):
    use(monkeypatch, FIXES)
    assert found(by_url("author.id", f"{A}|{B}")) == {"W10", "W20", "W40"}
    assert found(by_url("author.id", f"{B}|{C}")) == {"W10", "W20", "W50"}      # W20 left B, and is still C's
    assert found(by_url("author.orcid", f"{ORCID[A]}|{ORCID[B]}")) == {"W10", "W20", "W40"}
    assert found(by_url("author.id", f"{A} {B}")) == {"W10"}                    # a space is an AND
    assert found(by_url("author.id", f"!{A}")) == {"W30", "W50"}
    assert found(by_url("author.orcid", f"!{ORCID[A]}")) == {"W30", "W50"}
    assert found(by_url("author.id", f"!{A}|{B}")) == {"W30", "W50"}
    a, b = (LeafFilter("authorships.author.id", x) for x in (A, B))
    assert found(by_oqo(BranchFilter(join="or", filters=[a, b]))) == {"W10", "W20", "W40"}
    assert found(by_oqo(LeafFilter("authorships.author.id", A, is_negated=True))) == {"W30", "W50"}


# ---------- each kind of fix, in order ----------

def test_the_last_edit_of_a_seat_wins(monkeypatch):
    use(monkeypatch, [TAKE, add("W20", C, "A. Lee", A)])
    assert authors_of("W20") == [C, C]
    assert "W20" not in found(by_url("author.id", A)) | found(by_url("author.id", B))
    use(monkeypatch, [TAKE, remove("W20", A)])
    assert authors_of("W20") == [None, C]
    assert "W20" not in found(by_url("author.id", A)) | found(by_url("author.id", B))
    use(monkeypatch, [remove("W30", A), add("W30", A, "Ann Lee")])
    assert authors_of("W30") == [A]
    assert "W30" in found(by_url("author.id", A))


def test_a_seat_shows_its_new_author(monkeypatch):
    use(monkeypatch, [TAKE, edit(A, "display_name:replace", "Ann K. Lee"), edit(A, "orcid:replace", "https://orcid.org/0000-0000-0000-0001")])
    for context in ({}, {"single_record": True}):
        out = dump("W20", works()["W20"], **context)
        author = out["authorships"][0]["author"]
        assert (author["id"], author["display_name"], author["orcid"]) == (
            URL + A, "Ann K. Lee", "https://orcid.org/0000-0000-0000-0001")
        assert author["observed_orcids"] == ["https://orcid.org/0000-0000-0000-0001", ORCID[A]]
        assert out["corresponding_author_ids"] == [URL + A]
    assert dump("W10", works()["W10"])["authorships"][0]["author"]["display_name"] == "Ann K. Lee"
    assert open_fixes._fixes.authors[URL + A] == AUTHORS[A]         # the shared record is not written to


def test_a_removed_seat_shows_the_printed_name(monkeypatch):
    use(monkeypatch, [remove("W20", B)])
    out = dump("W20", works()["W20"])
    assert (out["authorships"][0]["author"]["id"], out["authorships"][0]["author"]["display_name"]) == (None, "A. Lee")
    assert out["corresponding_author_ids"] == []


def test_a_fix_the_nightly_has_changes_nothing(monkeypatch):
    done = {"W20": [seat("A. Lee", A, is_corresponding=True), seat("Cy Poe", C)], "W30": [seat("Ann Lee")]}
    before = {w: dump(w, copy.deepcopy(s)) for w, s in done.items()}
    use(monkeypatch, FIXES)
    assert {w: dump(w, copy.deepcopy(s)) for w, s in done.items()} == before
    for author, has in ((A, {"W20"}), (B, set()), (C, {"W20"})):
        q = by_url("author.id", author)
        assert {w for w, s in done.items() if matches(q, w, s)} == has


def test_an_add_to_a_profile_that_is_gone_is_skipped(monkeypatch):
    use(monkeypatch, [add("W20", "A5999999999", "A. Lee", B)])
    assert authors_of("W20") == [B, C]
    assert "W20" in found(by_url("author.id", B))


# ---------- the profile ----------

def profile(a=A, **more):
    return AttrDict({**copy.deepcopy(AUTHORS[a]), "ids": {"openalex": URL + a, "orcid": ORCID[a]}, "works_count": 2,
                     "cited_by_count": 7, "summary_stats": {"2yr_mean_citedness": 1.5, "h_index": 1, "i10_index": 0},
                     "counts_by_year": [], **more})


def answer(monkeypatch, hits, partial=False):
    seen = []

    def execute(self):
        seen.append(self.to_dict())
        return AnswerOf(hits, partial)
    monkeypatch.setattr(Search, "execute", execute)
    return seen


class AnswerOf(list):
    def __init__(self, hits, partial):
        super().__init__(AttrDict(h) for h in hits)
        self.hits, self.partial = hits, partial

    def to_dict(self):
        return {"timed_out": self.partial, "_shards": {"failed": 0}, "hits": {"hits": [{"_source": h} for h in self.hits]}}


def test_numbers_are_counted_from_the_corrected_works(monkeypatch):
    use(monkeypatch, FIXES)
    hits = [{"cited_by_count": 12, "publication_year": 2020, "open_access": {"is_oa": True},
             "counts_by_year": [{"year": 2021, "cited_by_count": 12}]},
            {"cited_by_count": 2, "publication_year": 2021},
            {"cited_by_count": 50, "publication_year": 2021, "is_non_traditional_child": True}]
    seen = answer(monkeypatch, hits)
    p = profile()
    open_fixes.fix_profile(p)
    assert found(seen[0]["query"]) == {"W10", "W20", "W40"}
    assert (p.works_count, p.cited_by_count, p.summary_stats.h_index, p.summary_stats.i10_index) == (2, 14, 2, 1)
    assert p.summary_stats.to_dict()["2yr_mean_citedness"] == 1.5
    assert list(p.counts_by_year) == [
        {"year": 2020, "works_count": 1, "oa_works_count": 1, "cited_by_count": 0},
        {"year": 2021, "works_count": 1, "oa_works_count": 0, "cited_by_count": 12}]


def test_a_profile_too_big_to_count_keeps_its_numbers(monkeypatch):
    use(monkeypatch, FIXES)
    seen = answer(monkeypatch, [])
    p = profile(works_count=open_fixes.MAX_PROFILE_WORKS + 1)
    open_fixes.fix_profile(p)
    assert p.cited_by_count == 7 and not seen


def test_a_count_that_fails_or_is_partial_keeps_the_nightlys_numbers(monkeypatch):
    use(monkeypatch, FIXES)
    answer(monkeypatch, [{"cited_by_count": 1}], partial=True)
    p = profile()
    open_fixes.fix_profile(p)
    assert (p.works_count, p.cited_by_count) == (2, 7)

    def fail(self):
        raise ConnectionError
    monkeypatch.setattr(Search, "execute", fail)
    open_fixes.fix_profile(p)
    assert (p.works_count, p.cited_by_count) == (2, 7)


def test_name_and_orcid_need_no_count(monkeypatch):
    use(monkeypatch, [edit(A, "display_name:replace", "Ann K. Lee"), edit(A, "orcid:remove", ORCID[A])])
    seen = answer(monkeypatch, [])
    p = profile()
    open_fixes.fix_profile(p)
    assert (p.display_name, p.orcid, p.ids.orcid, list(p.observed_orcids)) == ("Ann K. Lee", None, None, [])
    assert not seen and p.works_count == 2


def test_an_add_without_a_printed_name_does_nothing(monkeypatch):
    use(monkeypatch, [add("W20", A, None, B)])
    assert authors_of("W20") == [B, C] and not open_fixes._fixes.moved


def test_two_corresponding_authors_who_swap_seats_both_stay(monkeypatch):
    use(monkeypatch, [add("W60", B, "Ann Lee", A), add("W60", A, "Bo Roy", B)])
    out = dump("W60", [seat("Ann Lee", A, is_corresponding=True), seat("Bo Roy", B, is_corresponding=True)])
    assert out["corresponding_author_ids"] == [URL + A, URL + B]


def test_a_request_can_ask_for_the_nightlys_answers(monkeypatch):
    plain = by_url(*QUERIES[0])
    use(monkeypatch, FIXES)
    app = Flask(__name__)
    with app.test_request_context("/works?open_fixes=off"):
        validate_params(request)            # the lists refuse a parameter they don't know
        assert open_fixes.current() is None and by_url(*QUERIES[0]) == plain and authors_of("W20") == [B, C]
    with app.test_request_context("/works"):
        assert by_url(*QUERIES[0]) != plain


def test_other_profiles_ask_nothing(monkeypatch):
    use(monkeypatch, [remove("W30", A)])
    seen = answer(monkeypatch, [])
    p = profile(C)
    open_fixes.fix_profile(p)
    assert seen == [] and p.to_dict() == profile(C).to_dict()


# ---------- the switch and the list ----------

QUERIES = [("author.id", A), ("author.id", f"!{A}|{B}"), ("authorships.author.id", f"{A}|{B}"), ("author.id", f"{A} {B}"),
           ("author.orcid", ORCID[A]), ("author.orcid", f"{ORCID[A]}|{ORCID[B]}"), ("author.id", "null"),
           ("author.id", "col_abc"), ("corresponding_author_ids", A), ("referenced_works", "W10")]


def test_off_asks_for_nothing_and_changes_no_query(monkeypatch):
    collection(monkeypatch, A, B)
    plain = [by_url(*q) for q in QUERIES]              # no list
    use(monkeypatch, FIXES)
    assert by_url(*QUERIES[0]) != plain[0]
    monkeypatch.setattr(open_fixes.settings, "OPEN_FIXES", "off")
    monkeypatch.setattr(open_fixes, "_started", False)
    monkeypatch.setattr(open_fixes.threading, "Thread", None)       # starting one would fail
    assert [by_url(*q) for q in QUERIES] == plain
    assert plain[0] == {"bool": {"filter": [{"term": {"authorships_full.author.id.lower": URL + A}}]}}
    assert authors_of("W20") == [B, C]
    assert source_fields(["corresponding_author_ids"]) == ["corresponding_author_ids", "id"]


def test_authors_without_fixes_keep_their_query(monkeypatch):
    plain = by_url("author.id", C), by_url("author.id", f"{B}|{C}"), by_url("corresponding_author_ids", A)
    use(monkeypatch, [remove("W30", A)])
    assert (by_url("author.id", C), by_url("author.id", f"{B}|{C}"), by_url("corresponding_author_ids", A)) == plain


def test_a_list_of_authors_turns_it_on_for_them_alone(monkeypatch):
    use(monkeypatch, [*FIXES, remove("W50", C), edit(C, "display_name:replace", "X")], only={A})
    assert found(by_url("author.id", A)) == {"W10", "W20", "W40"}
    assert found(by_url("author.id", C)) == {"W20", "W50"}
    assert not open_fixes._fixes.edits


@pytest.fixture
def users_api(monkeypatch, tmp_path):
    api = SimpleNamespace(rows=FIXES, status=200, calls=[], error=None)

    def get(url, headers, timeout):
        api.calls.append(headers)
        if api.error:
            raise api.error
        unchanged = headers["If-None-Match"] == json.dumps(api.rows)
        response = open_fixes.requests.Response()
        response.status_code = 304 if unchanged else api.status
        response._content = json.dumps({"fixes": api.rows}).encode()
        response.headers["ETag"] = json.dumps(api.rows)
        return response
    monkeypatch.setattr(open_fixes.requests, "get", get)
    monkeypatch.setattr(open_fixes.settings, "USERS_API_URL", "http://users", raising=False)
    monkeypatch.setattr(open_fixes.settings, "COLLECTION_RESOLVER_KEY", "k", raising=False)
    monkeypatch.setattr(open_fixes, "FILE", str(tmp_path / "open_fixes.json"))
    monkeypatch.setattr(open_fixes, "REFRESH_S", 0)
    monkeypatch.setattr(open_fixes, "_version", None)
    monkeypatch.setattr(open_fixes, "_etag", None)
    monkeypatch.setattr(Search, "execute", lambda self: [
        types.SimpleNamespace(id=r["id"], to_dict=lambda r=r: r) for r in AUTHORS.values()])
    return api


def refresh():
    open_fixes._try(open_fixes._fetch)
    open_fixes._try(open_fixes._read)


def test_the_list_loads_and_an_undone_edit_leaves_it(users_api):
    assert found(by_url("author.id", A)) == {"W10", "W30"}          # not loaded yet: today's answer
    refresh()
    assert users_api.calls[0]["X-Collection-Resolver-Key"] == "k"
    assert found(by_url("author.id", A)) == {"W10", "W20", "W40"}
    loaded = open_fixes._fixes
    refresh()
    assert open_fixes._fixes is loaded and len(users_api.calls) == 2    # unchanged: a 304, nothing read again
    users_api.rows = FIXES[1:]                                      # the add of W20 is undone
    refresh()
    assert found(by_url("author.id", A)) == {"W10", "W40"}
    assert found(by_url("author.id", B)) == {"W10", "W20"} and authors_of("W20") == [B, C]


def test_a_failed_fetch_keeps_the_last_list(users_api):
    users_api.error = open_fixes.requests.ConnectionError()
    refresh()
    assert open_fixes.current() is None and found(by_url("author.id", A)) == {"W10", "W30"}
    users_api.error = None
    refresh()
    users_api.rows, users_api.status = [], 503
    refresh()
    assert found(by_url("author.id", A)) == {"W10", "W20", "W40"}


def test_a_list_nobody_confirms_is_dropped_and_a_304_confirms_it(users_api):
    refresh()
    old = time.time() - open_fixes.MAX_AGE_S - 1
    os.utime(open_fixes.FILE, (old, old))
    users_api.error = open_fixes.requests.ConnectionError()
    refresh()
    assert open_fixes.current() is None
    users_api.error = None
    refresh()
    loaded = open_fixes.current()
    almost = time.time() - open_fixes.MAX_AGE_S + 60
    os.utime(open_fixes.FILE, (almost, almost))
    refresh()                                                       # a 304
    assert open_fixes.current() is loaded and time.time() - os.stat(open_fixes.FILE).st_mtime < 60


def test_one_process_of_a_dyno_asks_and_a_new_one_starts_with_its_list(users_api, monkeypatch):
    refresh()
    monkeypatch.setattr(open_fixes, "REFRESH_S", 60)
    for name, value in (("_fixes", None), ("_version", None), ("_started", False)):     # as in a new process
        monkeypatch.setattr(open_fixes, name, value)
    started = []
    monkeypatch.setattr(open_fixes.threading, "Thread", lambda target, daemon: SimpleNamespace(
        start=lambda: started.append(target)))
    assert found(by_url("author.id", A)) == {"W10", "W20", "W40"}   # at its first request
    assert started == [open_fixes._keep_fresh]
    refresh()
    assert len(users_api.calls) == 1
