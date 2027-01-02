"""A country filter value must be a country code (oxjob #2140).

`institutions.country_code:usa` and `country_code:canada` answered a count of 0 with no message:
the index holds two-letter ISO 3166-1 codes. Any other value now answers a JSON 400 that names the
code to use, as a works `type` filter does (oxjob #1836). Codes the index holds that aren't ISO
codes stay valid, so no filter that found records before finds none now.

Only values a user typed are checked (core/filter.py). Collections (`col_...`) resolve elsewhere.
"""
from functools import lru_cache

import pycountry

from core.country_names import countries_by_name, get_country_name
from core.exceptions import APIQueryParamsError
from core.fields import JoinField, TermField
from core.quoted_values import filter_operands

# Codes the live index holds beyond ISO 3166-1 alpha-2 (every country group_by paged, 10 Nov 2026):
# Kosovo, the EU (funders), historic codes and three alpha-3 codes (sources, publishers).
EXTRA_CODES = {"XK", "EU", "CS", "DD", "SU", "CSK", "ESH", "SUN"}

# Everyday names neither the countries registry nor pycountry resolves.
ALIASES = {"UK": "GB", "GREAT BRITAIN": "GB", "BRITAIN": "GB", "ENGLAND": "GB", "SCOTLAND": "GB", "WALES": "GB",
           "NORTHERN IRELAND": "GB", "EL": "GR", "KOREA": "KR", "REPUBLIC OF KOREA": "KR", "AMERICA": "US", "UAE": "AE",
           "HOLLAND": "NL", "THE NETHERLANDS": "NL", "REPUBLIC OF IRELAND": "IE", "T\u00dcRKIYE": "TR", "MACEDONIA": "MK",
           "CAPE VERDE": "CV", "SWAZILAND": "SZ", "BURMA": "MM", "MACAU": "MO", "EAST TIMOR": "TL", "DRC": "CD",
           "DEMOCRATIC REPUBLIC OF CONGO": "CD", "DEMOCRATIC REPUBLIC OF THE CONGO": "CD"}

# The last segment of a filter that takes country codes.
_COUNTRY_KEYS = ("country_code", "country_codes", "countries")


@lru_cache(maxsize=1)
def country_codes():
    return frozenset(c.alpha_2 for c in pycountry.countries) | EXTRA_CODES


def is_country_filter(field):
    return isinstance(field, (TermField, JoinField)) and field.param.split(".")[-1] in _COUNTRY_KEYS


def is_country_code(value):
    """A country code in any accepted form (`us`, `countries/US`, the full id), or null."""
    code = TermField._strip_openalex_prefix(value.strip(), "countries/").upper()
    return not code or code == "NULL" or code in country_codes()


def suggested_code(value):
    """The code of the country `value` names in full (a name, an alpha-3 code or a number), or None. Never a partial
    match: pycountry's fuzzy search read South as Cameroon, Wales as Australia and Zaire as Angola (oxjob #4160)."""
    name = value.strip()
    code = ALIASES.get(name.upper()) or countries_by_name().get(name.upper())
    if code:
        return code
    try:
        return pycountry.countries.lookup(name).alpha_2  # alpha-3, number, or ISO name
    except LookupError:
        return None


def unknown_country_message(param, value, use):
    """The sentence that says what to use instead of `value`: the code `use`, or the list when there is none."""
    if use:
        hint = f"Use {param}:{use} ({get_country_name(use, use)})."
    else:
        hint = "For example US, GB or CN (the list: https://api.openalex.org/countries)."
    return (f"'{value}' is not a country code: {param} takes two-letter ISO 3166-1 country codes. "
            f"{hint}")


def check_country_filter(field, value, is_quoted=False):
    """Raise APIQueryParamsError (a JSON 400) when a country filter names something that isn't a
    country code. `value` is the filter value after quote handling, as core.filter routes it."""
    if not is_country_filter(field):
        return
    operands = filter_operands(value, is_quoted)
    unknown = [v for v in operands if not is_country_code(v)]
    if not unknown:
        return
    use = suggested_code(unknown[0])
    if " " in value and "|" not in value and not is_quoted:
        # A space means AND, so `South Korea` is read as South and Korea. It's most likely one name typed without
        # quotes: look up all of it. One word of it counts only beside a real code (`CA usa`), not in `Korea North`.
        whole = " ".join(value.split()).removeprefix("!")
        if suggested_code(whole):
            unknown, use = [whole], suggested_code(whole)
        elif len(unknown) == len(operands):
            use = None
    raise APIQueryParamsError(unknown_country_message(field.param, unknown[0], use))
