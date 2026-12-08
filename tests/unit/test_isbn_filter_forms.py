"""oxjob #3090: books serve ids.isbn as a list of ISBN-13s (13 digits, no hyphens). The ids.isbn / isbn filters reach
that form from every way people write an ISBN: hyphens or spaces, an ISBN: prefix, or the ISBN-10. A value that isn't a
valid ISBN matches nothing. Query-DSL only (no ES, no app): run with --noconftest."""
import json

import pytest
from elasticsearch_dsl import Search

from core.filter import filter_records
from ids.utils import canonical_isbn
from works.fields import fields_dict as works_fields_dict

STORED = "9780306406157"  # ISBN-10 0-306-40615-2


def _body(filters):
    return json.dumps(filter_records(works_fields_dict, filters, Search()).to_dict())


@pytest.mark.parametrize("value, isbn13", [
    ("978-0-306-40615-7", STORED),
    ("9780306406157", STORED),
    ("ISBN 978-0-306-40615-7", STORED),
    ("ISBN-13: 978 0 306 40615 7", STORED),
    ("0-306-40615-2", STORED),
    ("0306406152", STORED),
    ("isbn:0306406152", STORED),
    ("ISBN13 9780306406157", STORED),
    ("ISBN10:0306406152", STORED),
    (" ISBN 978-0-306-40615-7 (pbk.)", STORED),
    ("080442957X", "9780804429573"),
    ("080442957x", "9780804429573"),
    ("979-10-90636-07-1", "9791090636071"),
])
def test_canonical_isbn(value, isbn13):
    assert canonical_isbn(value) == isbn13


@pytest.mark.parametrize("value", ["9780306406158", "0306406153", "12345", "", None, "abc", "97803064061570",
                                   "0000000000", "9999999999", "9780000000002"])
def test_not_an_isbn(value):
    assert canonical_isbn(value) is None


@pytest.mark.parametrize("param", ["isbn", "ids.isbn"])
@pytest.mark.parametrize("value", ["978-0-306-40615-7", "9780306406157", "0-306-40615-2", "0306406152"])
def test_every_isbn_form_reaches_the_stored_form(param, value):
    body = _body([{param: value}])
    assert '{"term": {"ids.isbn": "%s"}}' % STORED in body, body


def test_or_of_isbns():
    body = _body([{"isbn": "0-306-40615-2|080442957X"}])
    assert '"terms": {"ids.isbn": ["%s", "9780804429573"]}' % STORED in body, body


def test_negated_isbn():
    body = _body([{"ids.isbn": "!0-306-40615-2"}])
    assert STORED in body and "must_not" in body, body


@pytest.mark.parametrize("value, exists", [("null", False), ("!null", True)])
def test_null(value, exists):
    body = _body([{"ids.isbn": value}])
    assert '"exists": {"field": "ids.isbn"}' in body and (("must_not" in body) != exists), body
