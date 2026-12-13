"""oxjob #2957: a registry's alias DOI finds its work.

The EU Publications Office registers one DOI per language version and per format of a publication; the work keeps one
of them as its record DOI and the rest sit on no location. walden sync_works stores them on the work in the internal
field alias_dois (full lowercase https://doi.org/ URLs, never served), and the works doi filter and the /works/doi:
index fallback also match it. No ES: the queries are rendered, the lookup's backends answer 'not found'.
Run with --noconftest."""
import json
from unittest import mock

import pytest

ALIAS = "https://doi.org/10.2767/123456"


def _filter(key, value, fields="works"):
    from elasticsearch_dsl import Search
    from core.filter import filter_records
    if fields == "works":
        from works.fields import fields_dict
    else:
        from funders.fields import fields_dict
    return json.dumps(filter_records(fields_dict, [{key: value}], Search()).to_dict(), sort_keys=True)


@pytest.mark.parametrize("value", ["10.2767/123456", "https://doi.org/10.2767/123456", "DOI:10.2767/123456"])
def test_doi_filter_matches_an_alias_doi(value):
    assert '"alias_dois": "%s"' % ALIAS in _filter("doi", value)


def test_doi_filter_or_list_matches_alias_dois():
    body = json.loads(_filter("doi", "10.2767/123456|10.1038/nature12373"))
    terms = [c["terms"]["alias_dois"] for c in _clauses(body) if "alias_dois" in c.get("terms", {})]
    assert terms and ALIAS in terms[0] and "https://doi.org/10.1038/nature12373" in terms[0]


def test_negated_doi_filter_also_excludes_the_alias():
    body = _filter("doi", "!10.2767/123456")
    assert '"must_not"' in body and '"alias_dois": "%s"' % ALIAS in body


def test_other_entities_doi_filters_leave_alias_dois_alone():
    from works.fields import fields_dict as works_fields
    for name in ("funders", "awards", "sources"):
        try:
            mod = __import__(f"{name}.fields", fromlist=["fields_dict"])
        except ImportError:
            continue
        fd = mod.fields_dict
        if "doi" not in fd or fd is works_fields:
            continue
        from elasticsearch_dsl import Search
        from core.filter import filter_records
        assert "alias_dois" not in json.dumps(filter_records(fd, [{"doi": "10.2767/123456"}], Search()).to_dict())


def _clauses(node):
    """Every dict inside a rendered query."""
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _clauses(v)
    elif isinstance(node, list):
        for v in node:
            yield from _clauses(v)


@pytest.fixture
def app_client(monkeypatch):
    for k, v in {"REDSHIFT_SERVERLESS_URL": "postgresql://u:p@localhost:5432/db",
                 "REDIS_DO_URL": "redis://localhost:6379", "REDISCLOUD_URL": "redis://localhost:6379",
                 "USERS_DB_URL": "postgresql://u:p@localhost:5432/db",
                 "DATABASE_URL": "postgresql://u:p@localhost:5432/db", "JWT_SECRET_KEY": "x"}.items():
        monkeypatch.setenv(k, v)
    from app import create_app
    return create_app("tests.settings").test_client()


def test_doi_lookup_es_fallback_matches_an_alias_doi(app_client):
    seen = {}

    def fake_execute(self):
        seen.setdefault("es", json.dumps(self.to_dict()))   # a miss then asks the trials index (oxjob #3262)
        return []

    with mock.patch("elasticsearch_dsl.Search.execute", fake_execute), \
            mock.patch("works.lakebase.should_route", return_value=True), \
            mock.patch("works.lakebase.get_work_doc_by_ext_id", return_value=None), \
            mock.patch("ids.views.redirect_if_merged", return_value=None):
        app_client.get("/works/doi:10.2767/123456")
    es = seen["es"]
    # the served DOI still ranks first; a location DOI or an alias DOI is a held match
    assert '"ids.doi": "%s"' % ALIAS in es
    assert '"locations_full.doi.lower": "%s"' % ALIAS in es and '"alias_dois": "%s"' % ALIAS in es


@pytest.mark.parametrize("value", ["10.2767/AbC123", "https://doi.org/10.2767/ABC123", "DOI:10.2767/abc123"])
def test_doi_filter_lowercases_an_upper_case_alias(value):
    assert '"alias_dois": "https://doi.org/10.2767/abc123"' in _filter("doi", value)


@pytest.mark.parametrize("value", ["10.2767/AbC123", "https://doi.org/10.2767/ABC123"])
def test_doi_or_list_lowercases_an_upper_case_alias(value):
    body = _filter("doi", value + "|10.1/x")
    assert "https://doi.org/10.2767/abc123" in body and "ABC" not in body and "AbC" not in body


def test_negated_doi_filter_puts_the_alias_inside_the_exclusion():
    body = json.loads(_filter("doi", "!10.2767/123456"))
    negated = [c["must_not"] for c in _clauses(body) if "must_not" in c]
    assert negated and '"alias_dois": "%s"' % ALIAS in json.dumps(negated)


def test_the_served_doi_outranks_an_alias_or_location_match():
    from elasticsearch_dsl import Q, Search
    from ids.views import _held_id_search
    held = Q("term", locations_full__doi__lower=ALIAS) | Q("term", alias_dois=ALIAS)
    body = _held_id_search(Search(), Q("term", ids__doi=ALIAS), held_q=held).to_dict()
    scored = {json.dumps(c.get("constant_score", {}).get("filter"), sort_keys=True): c["constant_score"].get("boost")
              for c in _clauses(body) if "constant_score" in c}
    served = [b for f, b in scored.items() if '"ids.doi"' in f]
    other = [b for f, b in scored.items() if '"alias_dois"' in f]
    assert served and other and min(served) > max(other)
