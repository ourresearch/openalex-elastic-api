"""Awards `funder.ror` and `institution_awarded.ror` filters, and the funder object's `ror` (oxjob #2373).

The nightly stores an award's funder ROR as `funder.ror_id`, a full https://ror.org/ URL; the filter read `funder.ror`, which
no document has, so `funder.ror:021nxhr62` (NSF) answered 0, and the funder object never showed its ROR. Both ROR filters take
the bare id or any URL form. No ES needed: these assert on the queries the fields build and on the schema's output.
"""
import copy

import pytest

from awards.fields import fields_dict as awards_fields
from awards.schemas import FunderSchema

NSF = "https://ror.org/021nxhr62"


def _query(param, value):
    f = copy.deepcopy(awards_fields[param])
    f.value = value
    return f.build_query().to_dict()


@pytest.mark.parametrize("value", ["021nxhr62", NSF, "http://ror.org/021nxhr62", "ror.org/021nxhr62", "021NXHR62", NSF + "/"])
def test_funder_ror_reads_ror_id(value):
    assert _query("funder.ror", value) == {"match_phrase": {"funder.ror_id": NSF}}


def test_funder_ror_negated():
    assert _query("funder.ror", "!021nxhr62") == {"bool": {"must_not": [{"match_phrase": {"funder.ror_id": NSF}}]}}


def test_funder_ror_null():
    assert _query("funder.ror", "null") == {"bool": {"must_not": [{"exists": {"field": "funder.ror_id"}}]}}
    assert _query("funder.ror", "!null") == {"exists": {"field": "funder.ror_id"}}


def test_funder_ror_or():
    f = copy.deepcopy(awards_fields["funder.ror"])
    q = f.build_terms_query(["021nxhr62", "https://ror.org/01cwqze88"]).to_dict()
    assert q == {"bool": {"should": [{"match_phrase": {"funder.ror_id": NSF}},
                                     {"match_phrase": {"funder.ror_id": "https://ror.org/01cwqze88"}}],
                          "minimum_should_match": 1}}


@pytest.mark.parametrize("value", ["00f54p054", "https://ror.org/00f54p054"])
def test_institution_awarded_ror_short_id(value):
    assert _query("institution_awarded.ror", value) == {"match_phrase": {"institution_awarded_full.ror": "https://ror.org/00f54p054"}}


def test_funder_object_shows_ror():
    doc = {"id": "https://openalex.org/F4320306076", "display_name": "National Science Foundation",
           "ror_id": NSF, "doi": "https://doi.org/10.13039/100000001"}
    out = FunderSchema().dump(doc)
    assert out["ror"] == NSF and "ror_id" not in out
