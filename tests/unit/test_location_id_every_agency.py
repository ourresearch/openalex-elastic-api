"""Every copy a work serves carries its id (oxjob #2955).

The map from a record's origin to its id prefix knew Crossref and DataCite only, so the copies from the DOI registration
agencies added in December 2026 (mEDRA, KISTI, the EU Publications Office, Airiti; 1.73M locations) came without `id`,
while /locations served the same copies as doi:<doi>. No ES needed.
"""
import pytest

from works.schemas import LocationSchema


def _dump(provenance, native_id):
    return LocationSchema().dump(type("Loc", (), {"provenance": provenance, "native_id": native_id})())


@pytest.mark.parametrize("provenance", ["crossref", "datacite", "medra", "kisti", "op", "airiti"])
def test_doi_records_are_named_by_their_doi(provenance):
    assert _dump(provenance, "10.32022/phi35.2026.136-137.8")["id"] == "doi:10.32022/phi35.2026.136-137.8"


@pytest.mark.parametrize("provenance,native_id,expected", [
    ("pubmed", "28632866", "pmid:28632866"),
    ("mag", "2626424518", "mag:2626424518"),
    ("repo", "oai:zenodo.org:21991793", "pmh:oai:zenodo.org:21991793"),
    ("repo_backfill", "oai:x:1", "pmh:oai:x:1"),
])
def test_other_records_keep_their_prefix(provenance, native_id, expected):
    assert _dump(provenance, native_id)["id"] == expected


def test_an_unknown_origin_serves_no_id():
    assert "id" not in _dump("something_new", "1")
