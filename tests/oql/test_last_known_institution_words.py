"""Authors' institution filters say "last known institution" (oxjob #2726, Jason and Kyle, 27 Dec 2026).

The value comes from the author's papers, so no name for it may read as where they work now. Every name used before
still parses to the same column, so saved searches and links keep working.
"""
import pytest

from core.display_names import resolve_display_name
from query_translation.oql_lang import parse

# column -> (today's name, the names it had before)
NAMES = {
    "last_known_institutions.lineage": ("last known institution", ["institution"]),
    "last_known_institutions.id": ("exact last known institution", ["exact institution"]),
    "last_known_institutions.country_code": ("last known institution country", ["institution country"]),
    "last_known_institutions.type": ("last known institution type", ["institution type"]),
    "last_known_institutions.continent": ("last known institution continent", ["last institution continent"]),
    "last_known_institutions.ror": ("last known institution ROR", ["last institution ROR"]),
    "last_known_institutions.is_global_south": ("last known institution is in Global South",
                                                ["last institution is in Global South"]),
    "last_known_institutions.geo.region": ("last known institution region", ["institution region"]),
    "last_known_institutions.geo.city": ("last known institution city", ["institution city"]),
}
VALUES = {"last_known_institutions.country_code": "BR", "last_known_institutions.type": "education",
          "last_known_institutions.geo.region": "Catalonia", "last_known_institutions.geo.city": "Paris"}


@pytest.mark.parametrize("column", NAMES)
def test_the_catalog_names_it_last_known_institution(column):
    name, old = NAMES[column]
    got, aliases = resolve_display_name("authors", column)
    assert got == name
    assert set(old) <= set(aliases)


# the catalog names these three, but OQL has no word for them (the website doesn't offer them), before or after
NOT_OQL = {"last_known_institutions.continent", "last_known_institutions.ror", "last_known_institutions.is_global_south"}


@pytest.mark.parametrize("column,word", [(c, w) for c, (name, old) in NAMES.items() if c not in NOT_OQL
                                         for w in [name] + old])
def test_old_and_new_words_read_as_the_same_column(column, word):
    oqo = parse(f"authors where {word} is ({VALUES.get(column, 'I90183372')})")
    assert [r.column_id for r in oqo.filter_rows] == [column]


def test_works_keep_their_own_institution_words():
    """On works, "institution" is the affiliation printed on the paper: not a guess, and not renamed."""
    for word, column in [("institution", "authorships.institutions.lineage"),
                         ("exact institution", "authorships.institutions.id"),
                         ("institution city", "authorships.institutions.geo.city")]:
        value = "Paris" if word.endswith("city") else "I90183372"
        assert parse(f"works where {word} is ({value})").filter_rows[0].column_id == column
