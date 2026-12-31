"""oxjob #4379: a work with a profile fix that only Elasticsearch has yet is served from there, not from Lakebase.
No network: Elasticsearch and Lakebase are faked."""
from unittest import mock

import pytest

from tests.unit.test_work_references_2347 import app_client  # noqa: F401  (the fixture)
from works import patched

URL = "https://openalex.org/W2741809807"


class FakeES:
    """The list document: `works` (None = no document) and its version, counting the requests."""

    def __init__(self, works=None):
        self.works, self.seq_no, self.heads, self.bodies, self.down = works, 1, 0, 0, False

    def options(self, **kwargs):
        return self

    def get(self, index, id, source=True):
        if self.down:
            raise ConnectionError("down")
        self.heads, self.bodies = self.heads + (not source), self.bodies + bool(source)
        if self.works is None:
            return {"found": False}
        return {"found": True, "_seq_no": self.seq_no, "_primary_term": 1, "_source": {"works": self.works}}


@pytest.fixture
def es(monkeypatch):
    fake, clock = FakeES(), [1000.0]
    fake.wait = lambda s: clock.__setitem__(0, clock[0] + s)
    monkeypatch.setattr(patched, "_ids", frozenset())
    monkeypatch.setattr(patched, "_version", None)
    monkeypatch.setattr(patched, "_next_check", 0.0)
    monkeypatch.setattr(patched.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(patched.connections, "get_connection", lambda alias: fake)
    return fake


def test_no_document_means_no_patched_works(es):
    assert not patched.is_patched(URL)


def test_a_listed_work_is_patched_and_another_is_not(es):
    es.works = [2741809807]
    assert patched.is_patched(URL) and not patched.is_patched("https://openalex.org/W1")


def test_checks_once_per_interval_and_reads_the_ids_only_when_they_changed(es):
    es.works = [1]
    for _ in range(3):
        patched.is_patched(URL)
    assert (es.heads, es.bodies) == (1, 1)
    es.wait(patched.CHECK_S)
    patched.is_patched(URL)
    assert (es.heads, es.bodies) == (2, 1)
    es.works, es.seq_no = [1, 2741809807], 2
    assert not patched.is_patched(URL)  # not looked at again yet
    es.wait(patched.CHECK_S)
    assert patched.is_patched(URL) and (es.heads, es.bodies) == (3, 2)


def test_a_failed_check_keeps_the_ids_and_deleting_the_document_clears_them(es):
    es.works = [2741809807]
    assert patched.is_patched(URL)
    es.down = True
    es.wait(patched.CHECK_S)
    assert patched.is_patched(URL)
    es.down, es.works = False, None
    es.wait(patched.CHECK_S)
    assert not patched.is_patched(URL)


def test_a_first_check_that_fails_leaves_lakebase_in_charge(es):
    es.down = True
    assert not patched.is_patched(URL)


@pytest.mark.parametrize("path", ["/works/W2741809807", "/works/doi:10.7717/peerj.4375"])
@pytest.mark.parametrize("is_patched, backend", [(True, "es"), (False, "lakebase")])
def test_the_work_page_follows_the_list(app_client, path, is_patched, backend):  # noqa: F811
    asked, doc = [], {"id": URL, "display_name": "from lakebase"}

    def fake_execute(self):
        asked.append(self.to_dict())
        return []

    with mock.patch("elasticsearch_dsl.Search.execute", fake_execute), \
            mock.patch("works.lakebase.should_route", return_value=True), \
            mock.patch("works.lakebase.get_work_doc", return_value=doc), \
            mock.patch("works.lakebase.get_work_doc_by_ext_id", return_value=doc), \
            mock.patch("ids.views.redirect_if_merged", return_value=None), \
            mock.patch("works.patched.is_patched", return_value=is_patched) as listed:
        r = app_client.get(path)
    listed.assert_called_once_with(URL)
    if backend == "lakebase":
        assert r.status_code == 200 and r.get_json()["display_name"] == "from lakebase" and not asked
    else:
        assert asked  # Elasticsearch was asked; the fake has nothing, so the answer itself is a 404
