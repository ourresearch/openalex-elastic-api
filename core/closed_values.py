"""A filter on a closed list must name a value of that list (oxjob #3326).

`/clinical-trials?filter=status.id:banana` and `phases:9` answered a count of 0 with no message. A field that sets
`closed_values` now answers any other value with a JSON 400 that lists the valid ones, as a works `type` filter does
(oxjob #1836). The list comes from the field, so nothing here names an entity.

Only values a user typed are checked (core/filter.py). Collections (`col_...`) resolve elsewhere.
"""
import difflib
from typing import NamedTuple

from core.exceptions import APIQueryParamsError
from core.fields import RangeField, _is_plain_number
from core.quoted_values import filter_operands


class ClosedValues(NamedTuple):
    singular: str       # "trial status"
    plural: str         # "trial statuses"
    note: str           # ends the message, in parentheses: where the list is, or what its numbers mean
    listed: tuple       # the values the message names, as the index holds them
    valid: frozenset    # every value the filter takes: a real one that no record has still answers 0


def _slug(value):
    return str(value).rsplit("/", 1)[-1]


def _is_known(field, operand):
    if not operand or operand == "null":   # an empty OR operand matches nothing, as on other filters
        return True
    if isinstance(field, RangeField):
        # one plain number; ranges, comparisons and "must be a number" are the field's own
        return "-" in operand or not _is_plain_number(operand) or float(operand) in field.closed_values.valid
    return field._normalize_term_value(operand) in field.closed_values.valid


def _suggestion(field, value, cutoff=0.8):   # 0.8 as work_type_values
    """The value someone who typed `value` most likely wants (`NOT_YET_RECRUITING`, `complete`), or None."""
    if isinstance(field, RangeField):
        return None
    guess = _slug(value).strip().lower().replace("_", "-").replace(" ", "-")
    if guess in map(_slug, field.closed_values.valid):
        return guess
    close = difflib.get_close_matches(guess, map(_slug, field.closed_values.listed), n=1, cutoff=cutoff)
    return close[0] if close else None


def check_closed_values(field, value, is_quoted=False):
    """Raise APIQueryParamsError (a JSON 400) when a filter on a closed list names something outside it. `value` is
    the filter value after quote handling, as core.filter routes it."""
    closed = field.closed_values
    if closed is None:
        return
    unknown = next((v for v in filter_operands(value, is_quoted) if not _is_known(field, v)), None)
    if unknown is None:
        return
    if " " in value and "|" not in value and not is_quoted:
        # A space means AND, so `not yet recruiting` is read as three values. It's most likely one, typed without quotes.
        whole = " ".join(value.split()).removeprefix("!")
        unknown = whole if _suggestion(field, whole, cutoff=1) else unknown
    use = _suggestion(field, unknown)
    article = "an" if closed.singular[0] in "aeiou" else "a"
    raise APIQueryParamsError(
        f"'{unknown}' is not {article} {closed.singular}." + (f" Did you mean {field.param}:{use}?" if use else "")
        + f" The {closed.plural} are: {', '.join(map(_slug, closed.listed))} ({closed.note}).")
