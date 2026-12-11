"""Live check (oxjob #3262): every /clinical-trials query echo, sent back as ?oql=, answers the same trials.

For each filter in the schema contract it takes a value from a rich trial (EMPA-REG OUTCOME, NCT01131676) and tries
it plain, negated, in an OR and as a range; it also tries every contract sort (both directions) and group_by. Each
/clinical-trials answer's meta.x_query.oql goes back as /?oql=, which must give the same count, first ids and groups;
the OQL path's own echo must read back to itself. Runs in-process against the walden cluster as an admin (trials are
hidden until launch). TRIALS_INDEX=<index> runs it on another index (a scratch one before an index lands).

    PYTHONPATH=. venv/bin/python scripts/clinical_trials_oql_roundtrip.py
"""
import os
import sys
import urllib.parse

# scripts/ids.py would shadow the ids package: import from the repo root, as the app does
sys.path = [p for p in sys.path if os.path.abspath(p or ".") != os.path.dirname(os.path.abspath(__file__))]

import settings  # noqa: E402

settings.CLINICAL_TRIALS_INDEX = os.environ.get("TRIALS_INDEX") or settings.CLINICAL_TRIALS_INDEX

from app import create_app  # noqa: E402
from clinical_trials.contract import FIELDS, param_of  # noqa: E402
from clinical_trials.fields import fields_dict  # noqa: E402
import core.release_gate as gate  # noqa: E402
from query_translation import oql_lang  # noqa: E402

oql_lang.CANONICAL_STYLE = "core"     # the echo form production prints

gate._is_admin = lambda key: key == "local-admin"
H = {"Authorization": "Bearer local-admin"}
client = create_app().test_client()
rec = client.get("/clinical-trials/nct:NCT01131676", headers=H).get_json()


def sample(path):
    cur = [rec]
    for part in path.replace("[]", "").split("."):
        nxt = []
        for c in cur:
            v = c.get(part) if isinstance(c, dict) else None
            nxt.extend(v if isinstance(v, list) else [v])
        cur = [x for x in nxt if x is not None]
    return cur[0] if cur else None


def value_for(row):
    v = sample(row["path"])
    if v is None:
        return None
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, (int, float)):
        return str(int(v)) if float(v).is_integer() else str(v)
    v = str(v)
    if " " in v:
        return f'"{v}"'
    return v


def stand_in(param):
    """A well-formed value for a filter on a field no trial fills yet (its step hasn't run)."""
    f = fields_dict[param]
    kind = type(f).__name__
    if kind == "BooleanField":
        return "true"
    if kind == "RangeField":
        return ">0"
    if param.endswith(".ror"):
        return "00b30xv10"
    if param.endswith(".orcid"):
        return "0000-0002-1825-0097"
    if param.endswith("doi"):
        return "10.1056/nejmoa1504720"
    prefix = {"authors": "A5000000001", "institutions": "I79576946", "works": "W2071382252", "topics": "T10001",
              "awards": "G4496016284", "funders": "F4320337350", "countries": "US", "institution-types": "education",
              "domains": "1", "fields": "27", "subfields": "2737", "sdgs": "3", "keywords": "diabetes-mellitus",
              "contributor-roles": "principal-investigator"}
    return prefix.get(getattr(f, "entity_type", None) or "")


def ids(j):
    return [r["id"] for r in (j.get("results") or [])[:5]]


def other_value(param, v):
    """A second real value of the same filter, for an OR test: the next most common group, when it groups."""
    j = client.get(f"/clinical-trials?group_by={param}&per_page=3", headers=H).get_json()
    found = [g["key"] for g in (j.get("group_by") or []) if g["key"] not in ("unknown", None)]
    found = [k.rsplit("/", 1)[-1] if isinstance(k, str) and k.startswith("https://openalex.org/") else k for k in found]
    return next((str(k) for k in found if str(k).lower() != v.strip('"').rsplit("/", 1)[-1].lower()), None)


def echo_of(j):
    """The query echo, as production prints it (CANONICAL_STYLE above)."""
    return ((j.get("meta") or {}).get("x_query") or {}).get("oql")


def keys(j):
    return [(g["key"], g["count"]) for g in (j.get("group_by") or [])]


def answer(j):
    """What must match: the count, the first ids and every group (None when the request failed)."""
    meta = j.get("meta")
    return None if not meta else (meta.get("count"), ids(j), keys(j))


bad = checked = 0
urls, skipped = [], {}
for row in FIELDS:
    param = param_of(row["path"])
    if param not in fields_dict:
        if row["filter"] or row["sort"] or row["group_by"]:
            skipped[param] = "no field (a list row whose items share the list's param, or a later step)"
        continue
    if row.get("sort"):
        urls += [f"filter=phases:3&sort={param}:desc", f"filter=phases:3&sort={param}"]
    if row.get("group_by"):
        urls.append(f"filter=phases:3&group_by={param}")
    v = value_for(row) if row["filter"] and not param.endswith(".search") else None
    if v is None and row["filter"] and not param.endswith(".search"):
        v = stand_in(param)        # a field whose step hasn't run: a well-formed value still reads back
        if v is None:
            skipped[param] = "the sample trial has no value, and no stand-in"
            continue
        urls.append(f"filter={param}:{urllib.parse.quote(v)}")
        continue
    if v is None:
        continue
    urls.append(f"filter={param}:{urllib.parse.quote(v)}")
    if v.isdigit():
        urls.append(f"filter={param}:>{max(0, int(v) - 1)}")
    elif v not in ("true", "false") and not param.endswith("_date"):     # the API takes no NOT or OR on a date
        urls.append(f"filter={param}:!{urllib.parse.quote(v)}")
        other = other_value(param, v)
        if other:
            urls.append(f"filter={param}:{urllib.parse.quote(v)}|{urllib.parse.quote(other)}")
urls += ["search=empagliflozin", "filter=text.search:covid", "filter=start_year:>2019", "filter=has_doi:true",
         "filter=phases:3,countries:fr", "filter=status.id:!completed",
         # the lead sponsor (SCHEMA § 10): virtual, so no contract row
         "filter=lead_sponsor.type:company", "filter=lead_sponsor.type:!company", "filter=lead_sponsor.id:I1330995197",
         "filter=lead_sponsor.type:company|government", "group_by=lead_sponsor.type", "group_by=lead_sponsor.id",
         "filter=phases:3&group_by=lead_sponsor.type"]
# every named search (SCHEMA § 10), and one beside a same-entry pair
SEARCH_WORDS = {"registration_number.search": "NCT01131676", "acronym.search": "catt",
                "investigators.raw_author_name.search": "zinman", "investigators.raw_affiliation_strings.search": "cleveland",
                "sponsors.raw_institution_name.search": "boehringer", "secondary_ids.search": "1245.25",
                "sites.raw_institution_name.search": '"investigational site"'}
urls += [f"filter={p}:{urllib.parse.quote(SEARCH_WORDS.get(p, 'empagliflozin'))}" for p in fields_dict
         if p.endswith(".search") and p not in ("text.search", "default.search")]
urls += ["filter=investigators.raw_author_name.search:smith,investigators.contributor_roles.id:principal-investigator",
         "filter=acronym.search:!catt"]
for q in urls:
    a = client.get(f"/clinical-trials?{q}&per_page=5", headers=H).get_json()
    oql = echo_of(a)
    if not oql:
        print("NO-ECHO", q, str(a)[:160])
        bad += 1
        continue
    b = client.get("/?oql=" + urllib.parse.quote(oql) + "&per_page=5", headers=H).get_json()
    checked += 1
    echo = echo_of(b)
    same = answer(b) is not None and answer(a) == answer(b) and bool(echo)
    if same and echo != oql:
        # the URL path's echo names no entities ([Phase 3]) and keeps the value as typed; the OQL path's echo must
        # then be a fixed point, with the same answer
        c = client.get("/?oql=" + urllib.parse.quote(echo) + "&per_page=5", headers=H).get_json()
        again = echo_of(c)
        same = again == echo and answer(c) == answer(a)
        echo = again
    if not same:
        bad += 1
        print("DIFF", q, "|", oql, "|", a["meta"]["count"], (b.get("meta") or {}).get("count"),
              echo if echo != oql else "", str(b.get("validation") or "")[:160])
for param, why in sorted(skipped.items()):
    print("skipped", param, "-", why)
print(f"checked {checked}, bad {bad}, skipped {len(skipped)} contract params")
sys.exit(1 if bad else 0)
