"""oxjob #2957: the works doi filter also matches the works the Lakebase id map gives the DOIs (which holds a registry's
alias DOIs: another language or format of one publication). No ES, no Lakebase: the pool is stubbed. Run with
--noconftest."""
import json
from unittest import mock

import pytest

from works import lakebase

ALIAS = "10.2760/de-version"
ALIAS_URL = "https://doi.org/" + ALIAS
ID_CLAUSE = '{"terms": {"id": '
INDEX_CLAUSE = '"ids.doi.lower"'


def _filter_body(key, value):
    from elasticsearch_dsl import Search
    from core.filter import filter_records
    from works.fields import fields_dict as works_fields_dict
    return json.dumps(filter_records(works_fields_dict, [{key: value}], Search()).to_dict(), sort_keys=True)


class _Cursor:
    def __init__(self, calls, rows, fail):
        self.calls, self.rows, self.fail = calls, rows, fail

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        if self.fail:
            raise RuntimeError("lakebase down")
        self.calls.append((sql, params))

    def fetchall(self):
        keys = self.calls[-1][1][0]
        return [(w,) for k, w in self.rows.items() if k in keys]


class _Pool:
    def __init__(self, rows, fail=False):
        self.calls, self.rows, self.fail = [], rows, fail

    def getconn(self):
        pool = self

        class _Conn:
            def cursor(self):
                return _Cursor(pool.calls, pool.rows, pool.fail)
        return _Conn()

    def putconn(self, conn):
        pass


@pytest.fixture
def id_map(monkeypatch):
    """Lakebase on, with an id map holding ALIAS -> W42; returns the stub pool (its .calls)."""
    pool = _Pool({ALIAS_URL: 42})
    monkeypatch.setenv("LAKEBASE_URL", "postgresql://stub")
    monkeypatch.delenv("LAKEBASE_DOI_FILTER", raising=False)
    monkeypatch.setattr(lakebase, "_get_pool", lambda: pool)
    monkeypatch.setattr(lakebase, "_doi_filter_off_until", 0.0)
    return pool


def test_off_without_lakebase(monkeypatch):
    monkeypatch.delenv("LAKEBASE_URL", raising=False)
    body = _filter_body("doi", ALIAS)
    assert ID_CLAUSE not in body and INDEX_CLAUSE in body


def test_single_doi_also_matches_the_id_map_work(id_map):
    body = _filter_body("doi", ALIAS)
    assert '"terms": {"id": ["https://openalex.org/W42"]}' in body
    assert '"locations_full.doi.lower": "%s"' % ALIAS_URL in body  # the index's own clauses stand
    sql, params = id_map.calls[-1]
    assert "lakebase_works_ids" in sql and params == ([ALIAS_URL],)


def test_or_list_one_query_for_all_values(id_map):
    body = _filter_body("doi", f"{ALIAS}|10.1038/nature12373")
    assert '"terms": {"id": ["https://openalex.org/W42"]}' in body
    lookups = [c for c in id_map.calls if "lakebase_works_ids" in c[0]]
    assert len(lookups) == 1
    assert set(lookups[0][1][0]) == {ALIAS_URL, "https://doi.org/10.1038/nature12373"}


def test_negated_doi_excludes_the_id_map_work(id_map):
    body = json.loads(_filter_body("doi", "!" + ALIAS))
    assert '"terms": {"id": ["https://openalex.org/W42"]}' in json.dumps(body["query"]["bool"]["filter"][0]["bool"]["must_not"], sort_keys=True)


def test_unknown_doi_adds_nothing(id_map):
    assert ID_CLAUSE not in _filter_body("doi", "10.1038/nature12373")


def test_error_falls_back_to_the_index_and_backs_off(id_map, monkeypatch):
    id_map.fail = True
    body = _filter_body("doi", ALIAS)
    assert ID_CLAUSE not in body and INDEX_CLAUSE in body
    id_map.fail = False
    assert ID_CLAUSE not in _filter_body("doi", ALIAS)  # still off for DOI_FILTER_RETRY_S
    monkeypatch.setattr(lakebase, "_doi_filter_off_until", 0.0)
    assert '"https://openalex.org/W42"' in _filter_body("doi", ALIAS)


def test_config_var_switches_it_off(id_map, monkeypatch):
    monkeypatch.setenv("LAKEBASE_DOI_FILTER", "0")
    assert ID_CLAUSE not in _filter_body("doi", ALIAS)
    assert id_map.calls == []


def test_memoized_within_a_request(id_map):
    from flask import Flask
    with Flask(__name__).test_request_context("/works"):
        assert lakebase.get_work_ids_by_ext_ids([ALIAS_URL]) == [42]
        assert lakebase.get_work_ids_by_ext_ids([ALIAS_URL, ALIAS_URL]) == [42]
    assert len([c for c in id_map.calls if "lakebase_works_ids" in c[0]]) == 1


def test_other_entities_doi_filters_untouched(id_map):
    from elasticsearch_dsl import Search
    from core.filter import filter_records
    from funders.fields import fields_dict as funders_fields_dict
    body = json.dumps(filter_records(funders_fields_dict, [{"ids.doi": ALIAS}], Search()).to_dict())
    assert ID_CLAUSE not in body and id_map.calls == []
