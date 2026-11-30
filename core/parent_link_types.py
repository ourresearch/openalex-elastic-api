"""The link types of a work's parent links (oxjob #2724): subwork, component and data-series, from 7 December 2026.

    subwork      The work is a subwork of another work: a work in its own right, with its own title and usually its own
                 authors, published inside a larger work, such as a chapter in an edited book, a paper in a proceedings
                 volume, an article in an issue or a signed encyclopedia entry. Shown and counted like any work.
    component    The work is a component of another work: a piece that depends on that work for its meaning and is not
                 a work of its own, such as a figure, table, supplement, data file, page or front matter. Left out of
                 the default view (core/default_view.py).
    data-series  The work is one record of a data series: datasets published separately that share an instrument and
                 method. Left out of the default view.

They replaced volume and part on 7 December 2026. Until 1 March 2027 a filter value `volume` reads as `subwork` (the
volume links became subworks, apart from pieces such as front matter, which became components); `part` answers a JSON
400 naming subwork and component, because its links split between the two and no one value stands for it. This holds
wherever a parent link type is asked for: the works filters parent_works.link_type and its old name
parent_works.relationship (one value, an OR list, a negation, OQL and OQO), and /links link_type.
"""
from core.exceptions import APIQueryParamsError

# The parent link types, in /link-types order.
PART_OF_LINK_TYPES = ("subwork", "component", "data-series")

# Retired values read as their replacement until 1 March 2027.
RETIRED_LINK_TYPE_ALIASES = {"volume": "subwork"}

# Retired values with no one replacement.
SPLIT_LINK_TYPES = {"part": ("subwork", "component")}

# Works filters that hold a parent link type: the new name and the old one (oxjob #2481).
PARENT_LINK_TYPE_PARAMS = ("parent_works.link_type", "parent_works.relationship")


def part_retired_message(name="parent_works.link_type"):
    """The 400 for the retired value `part`, telling the caller what to ask for instead under `name`."""
    return (f"The link type part was retired on 7 December 2026: its links are now subwork (a work in its own right "
            f"published inside a larger work, such as a chapter or a proceedings paper) or component (a piece that "
            f"depends on its work, such as a figure, a data file or front matter). Use {name}:subwork, "
            f"{name}:component, or both: {name}:subwork|component.")


def parent_link_type_key(key, name="parent_works.link_type"):
    """The link type a parent link type value asks for, given as its bare key in any case: `volume` reads as
    `subwork`; `part` answers a JSON 400 naming subwork and component; any other value comes back as given."""
    k = str(key or "").strip().lower()
    if k in RETIRED_LINK_TYPE_ALIASES:
        return RETIRED_LINK_TYPE_ALIASES[k]
    if k in SPLIT_LINK_TYPES:
        raise APIQueryParamsError(part_retired_message(name))
    return key


def retired_link_type_problem(value, name="parent_works.link_type"):
    """For validators that collect errors instead of raising, given a value in any form (the key, link-types/<key>,
    relationships/<key> or the full id): (True, None) when it is a retired value still read (volume), (True,
    message) when it is one that answers a 400 (part), (False, None) otherwise."""
    k = str(value or "").strip().rstrip("/").split("/")[-1].lower()
    if k in RETIRED_LINK_TYPE_ALIASES:
        return True, None
    if k in SPLIT_LINK_TYPES:
        return True, part_retired_message(name)
    return False, None
