"""The clinical-trials schema contract, read once at boot (oxjob #3262).

contract.json is a copy of the schema's fields.json (scripts/sync_clinical_trials_contract.py): one row per field, with
its type and whether the API filters, sorts, groups or searches on it. fields.py and schemas.py are built from it, so a
schema change is a re-sync, not a rewrite.
"""
import json
import os
import re

with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "contract.json")) as _fh:
    CONTRACT = json.load(_fh)

FIELDS = CONTRACT["fields"]
# the lists the index maps nested, so filters on two of an entry's fields match within it (core.same_entry)
NESTED_LISTS = {r["path"] for r in FIELDS if r.get("nested")}
WORKS_NESTED_LISTS = {r["path"].removeprefix("works.") for r in CONTRACT["works_side"] if r.get("nested")}
REGISTRY_KEYS = CONTRACT["registry_keys"]
# the kinds of link between a work and a trial: results, citation (contract v3)
LINK_TYPES = next(r["enum"] for r in CONTRACT["works_side"] if r["path"] == "works.clinical_trials[].link_type")
INDEX_LABEL = "clinical-trials"   # SearchField's `index` (core.search dispatches on it)


def param_of(path):
    """A contract path as an API param: `investigators[].author.id` -> `investigators.author.id`."""
    return path.replace("[]", "")


# A registry number that names its registry resolves bare (`/clinical-trials/NCT01131676`). Bare digits never do: a
# EudraCT number and a CTIS number differ only by a suffix (SCHEMA § 2.2). Each pattern -> its `ids` key.
SELF_PREFIXED_NUMBERS = [
    (re.compile(r"NCT\d{8}", re.I), "nct"),
    (re.compile(r"ISRCTN\d{8}", re.I), "isrctn"),
    (re.compile(r"ChiCTR[-A-Z0-9]+", re.I), "chictr"),
    (re.compile(r"ACTRN\d{14}", re.I), "anzctr"),
    (re.compile(r"DRKS\d{8}", re.I), "drks"),
    (re.compile(r"CTRI/\d{4}/\d{2,3}/\d{6}", re.I), "ctri"),
    (re.compile(r"jRCT[a-z]?\d{6,}", re.I), "jrct"),
    (re.compile(r"UMIN\d{9}", re.I), "umin"),
    (re.compile(r"IRCT\d+N\d+", re.I), "irct"),
    (re.compile(r"(?:NTR|NL)\d+", re.I), "ntr"),
    (re.compile(r"PACTR\d{15}", re.I), "pactr"),
    (re.compile(r"RBR-[0-9a-z]+", re.I), "rebec"),
    (re.compile(r"KCT\d{7}", re.I), "cris"),
    (re.compile(r"TCTR\d{11}", re.I), "tctr"),
    (re.compile(r"SNCTP\d{9}", re.I), "humres"),
    (re.compile(r"U\d{4}-\d{4}-\d{4}", re.I), "utn"),
    # The EU numbers name their register by their form: CTIS keeps its two-digit suffix, EudraCT has none
    (re.compile(r"\d{4}-\d{6}-\d{2}-\d{2}"), "ctis"),
    (re.compile(r"\d{4}-\d{6}-\d{2}"), "eudract"),
]


# A trial's OpenAlex id: R and digits, alone or as its URL (https://openalex.org/R123, openalex:R123). Nothing else
# reads as one: ReBEC's RBR-... numbers never match.
TRIAL_ID = re.compile(r"(?:(?:https?:/+)?(?:www\.)?openalex\.org/(?:clinical-trials/)?|openalex:)?R(\d+)/?", re.I)


def registry_lookup(value):
    """(ids key, number) for a registry number given with its key (`nct:NCT01131676`, `eudract:2009-016178-33`) or
    bare when its form names its registry (`NCT01131676`, `2009-016178-33`), else None. Only keys the contract lists are read."""
    value = value.strip()
    m = re.fullmatch(r"([a-z]+):(.+)", value, re.I)
    if m and m.group(1).lower() in REGISTRY_KEYS:
        return m.group(1).lower(), m.group(2).strip()
    for pattern, key in SELF_PREFIXED_NUMBERS:
        if key in REGISTRY_KEYS and pattern.fullmatch(value):
            return key, value
    return None
