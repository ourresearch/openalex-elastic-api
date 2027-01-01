"""Profile edits people made by hand in the last days, laid over the answers until the nightly has them (oxjob #4379).

openalex-users-api lists the edits (GET /open-fixes, oldest first). Nothing is written to Elasticsearch: a filter on an
author with edits also matches the works added to the profile and leaves out the works taken off it (`corrected`), a
work shows its corrected authors (`fix_work`), and GET /authors/{id} counts its numbers from the corrected works
(`fix_profile`). Doing that to data the nightly has already fixed changes nothing, so an edit needs no handover.

The rule, in order: an `add` puts every seat with exactly that printed name on the profile, a `remove` empties every
seat of the profile. Lists, filters, sorts and groups of authors keep the nightly's numbers.

The list is shared by a dyno's processes through a file, so that one of them asks users-api every REFRESH_S and a new
process (gunicorn replaces them all the time) starts with it. A background thread does all the fetching; when that
fails, the last list stays. No list = the answers as they are in the index.
"""
import json
import logging
import os
import tempfile
import threading
import time
from collections import Counter, defaultdict

import requests
from elasticsearch_dsl import Q, Search

import settings

logger = logging.getLogger(__name__)
URL = "https://openalex.org/"
ID_FIELD = "authorships_full.author.id"
FILE = os.path.join(tempfile.gettempdir(), "open_fixes.json")
REFRESH_S = 5
MAX_PROFILE_WORKS = 10_000  # one page of a search; a bigger profile keeps the nightly's numbers
AUTHOR_KEYS = ["id", "display_name", "type", "orcid", "observed_orcids"]  # what a seat shows of its author
COUNTED = ["cited_by_count", "publication_year", "open_access.is_oa", "counts_by_year", "is_non_traditional_child"]

_fixes, _started, _version, _etag = None, False, None, None


class Fixes:
    def __init__(self, rows, authors, only=None):
        """`rows`: [kind, entity id, value, printed name, previous author, created]. `authors`: {short id: its record's
        AUTHOR_KEYS, or None}. `only`: the short ids of the authors whose edits count (None = all)."""
        self.authors = {URL + a: record for a, record in authors.items() if record}
        self.seats = defaultdict(list)      # work -> its [(printed name, or None for a remove; author)]
        self.edits = defaultdict(list)      # author -> [(kind, value)] of the edits to the record itself
        self.added, self.removed = defaultdict(set), defaultdict(set)   # author -> works
        self.by_orcid = defaultdict(set)    # any ORCID of an author -> authors
        holders = defaultdict(dict)         # work -> {printed name: author} after the edits so far
        for kind, entity, value, name, previous, _created in rows:
            if only is not None and (value if kind in ("add", "remove") else entity) not in only:
                continue
            if kind not in ("add", "remove"):
                self.edits[URL + entity].append((kind, value))
                continue
            work, author, held = URL + entity, URL + value, holders[URL + entity]
            if kind == "remove":
                held.update({n: None for n, a in held.items() if a == author})
                self._move(work, author, None)
            elif author in self.authors:    # the nightly skips a profile that is gone, too
                before = held.get(name, previous and URL + previous)
                held[name] = author
                self._move(work, None if before in held.values() else before, author)
            else:
                continue
            self.seats[work].append((name if kind == "add" else None, author))
        self.moved = {a for works in (self.added, self.removed) for a in works if works[a]}
        for author in self.moved | {a for a, edits in self.edits.items() if any("orcid" in kind for kind, _ in edits)}:
            record = {**self.authors.get(author, {}), "id": author}
            for shown in (record, self.edited(dict(record))):
                for orcid in {shown.get("orcid"), *(shown.get("observed_orcids") or [])} - {None}:
                    self.by_orcid[orcid.lower()].add(author)

    def _move(self, work, loser, gainer):
        for author, now, before in ((loser, self.removed, self.added), (gainer, self.added, self.removed)):
            if author:
                now[author].add(work)
                before[author].discard(work)

    def edited(self, record):
        """What a seat or a profile shows of an author (a dict), with the edits to the name and ORCID."""
        for kind, value in self.edits.get(record["id"], ()):
            if kind == "display_name:replace":
                record["display_name"] = value
            elif kind.startswith("orcid:"):
                others = [o for o in record.get("observed_orcids") or [] if o != value]
                record["observed_orcids"] = [value] + others if kind == "orcid:replace" else others
                record["orcid"] = (record["observed_orcids"] or [None])[0]
        return record


# ---------- the list ----------

def current():
    """The fixes to apply now, or None. Never waits for the network."""
    global _started
    if settings.OPEN_FIXES == "off":
        return None
    if not _started:                        # at the first request: a thread doesn't survive gunicorn's fork
        _started = True
        _try(_read)
        threading.Thread(target=_keep_fresh, daemon=True).start()
    return _fixes


def _try(step):
    try:
        step()
    except Exception as e:
        logger.warning("open fixes: %s failed, keeping the last list: %s", step.__name__, type(e).__name__)


def _keep_fresh():
    while True:
        _try(_fetch)
        _try(_read)
        time.sleep(1)


def _fetch():
    """Ask users-api, unless a process of this dyno did in the last REFRESH_S; save a changed list for all of them."""
    asked = FILE + ".asked"
    if os.path.exists(asked) and time.time() - os.path.getmtime(asked) < REFRESH_S:
        return
    with open(asked, "w"):
        pass
    _try(_read)                             # for the newest etag
    response = requests.get(f"{settings.USERS_API_URL.rstrip('/')}/open-fixes", timeout=5, headers={
        "X-Collection-Resolver-Key": settings.COLLECTION_RESOLVER_KEY or "", "If-None-Match": _etag or ""})
    response.raise_for_status()
    if response.status_code == 304:
        return
    rows = response.json()["fixes"]
    ids = {a for kind, _, value, _, previous, _ in rows if kind in ("add", "remove") for a in (value, previous) if a}
    known = {a.removeprefix(URL): r for a, r in _fixes.authors.items()} if _fixes else {}
    authors = {a: known.get(a) for a in ids}
    new = [URL + a for a in ids if not authors[a]]
    for i in range(0, len(new), 1000):
        s = Search(index=settings.AUTHORS_INDEX_WALDEN, using="walden").filter("terms", id=new[i:i + 1000])
        for hit in s.source(AUTHOR_KEYS).extra(size=1000).params(request_timeout=5).execute():
            authors[hit.id.removeprefix(URL)] = hit.to_dict()
    with tempfile.NamedTemporaryFile("w", dir=os.path.dirname(FILE), delete=False) as f:
        json.dump({"etag": response.headers.get("ETag"), "fixes": rows, "authors": authors}, f)
    os.replace(f.name, FILE)


def _read():
    """Take the saved list, if it isn't the one we have."""
    global _fixes, _version, _etag
    if not os.path.exists(FILE) or os.stat(FILE).st_mtime_ns == _version:
        return
    version = os.stat(FILE).st_mtime_ns
    with open(FILE) as f:
        saved = json.load(f)
    only = None if settings.OPEN_FIXES == "on" else {a.strip().upper() for a in settings.OPEN_FIXES.split(",")}
    _fixes, _version, _etag = Fixes(saved["fixes"], saved["authors"], only), version, saved["etag"]


# ---------- the answers ----------

def corrected(q, field, values):
    """`q`, which matches the works whose `field` holds one of `values`, as it is after the fixes. Returned untouched
    unless the field is a work's author, by id or ORCID (one value), and one of the values is an author with fixes."""
    path = field.replace("__", ".").removesuffix(".lower")
    fixes = current() if path in (ID_FIELD, "authorships_full.author.orcid") else None
    if not fixes:
        return q
    by_orcid = path.endswith(".orcid")
    owners = {v: fixes.by_orcid[v.lower()] if by_orcid else {v} for v in values
              if (v.lower() in fixes.by_orcid if by_orcid else v in fixes.moved)}
    if not owners:
        return q
    if by_orcid:                            # a seat gets its profile's new ORCID days later, its profile's id at once
        q = Q("bool", should=[q, Q("terms", **{ID_FIELD: sorted(owners[values[0]])})], minimum_should_match=1)
    added = sorted(set().union(*(fixes.added.get(a, ()) for authors in owners.values() for a in authors)))
    removed = {v: sorted(set().union(*(fixes.removed.get(a, ()) for a in authors))) for v, authors in owners.items()}
    alone = len(values) == 1
    should = [Q("bool", filter=[q if alone else Q("term", **{field: v})], must_not=[Q("terms", id=works)])
              for v, works in removed.items() if works]      # each on its own: a work that one of them lost can be another's
    plain = [v for v in values if not removed.get(v)]
    if plain:
        should.append(q if alone else Q("terms", **{field: plain}))
    if added:
        should.append(Q("terms", id=added))
    return Q("bool", should=should, minimum_should_match=1)


def fix_work(work):
    """Put the fixes into a work about to be served (an Elasticsearch hit or Lakebase's document), in place."""
    fixes, seats = current(), getattr(work, "authorships", None)
    if not fixes or not seats:
        return
    steps, corresponding = fixes.seats.get(work.id, ()), set(getattr(work, "corresponding_author_ids", None) or [])
    for seat in getattr(seats, "_l_", seats):   # the plain dicts inside elasticsearch_dsl's list
        before = after = (seat.get("author") or {}).get("id")
        for name, author in steps:
            if name is None:
                after = None if after == author else after
            elif name == seat.get("raw_author_name"):
                after = author
        if after != before:
            orcid = seat.get("raw_orcid")       # a seat on no profile shows what the source printed
            seat["author"] = dict(fixes.authors[after]) if after else {
                "id": None, "display_name": seat.get("raw_author_name"), "orcid": orcid,
                "observed_orcids": [orcid] if orcid else []}
            if seat.get("is_corresponding"):
                corresponding = corresponding - {before} | ({after} if after else set())
        if after in fixes.edits:
            fixes.edited(seat["author"])
    if corresponding != set(getattr(work, "corresponding_author_ids", None) or []):
        work.corresponding_author_ids = sorted(corresponding)


def fix_profile(author):
    """Put the fixes into an author's record about to be served on its own, in place."""
    fixes = current()
    if not fixes:
        return
    if author.id in fixes.edits:
        shown = fixes.edited({k: getattr(author, k, None) for k in AUTHOR_KEYS})
        author.display_name, author.orcid, author.observed_orcids = (
            shown["display_name"], shown["orcid"], shown["observed_orcids"])
        author.ids.orcid, author.ids.observed_orcids = shown["orcid"], shown["observed_orcids"]
        places = {i["id"]: i for i in getattr(author, "current_institutions", None) or []}
        for kind, value in fixes.edits[author.id]:
            if kind == "current_institutions:remove":
                places.pop(URL + value, None)
            elif kind == "current_institutions:add" and URL + value not in places:
                found = Search(index=settings.INSTITUTIONS_INDEX, using="walden").filter("term", id=URL + value).execute()
                places.update({i.id: i.to_dict() for i in found})
        author.current_institutions = list(places.values())
    if author.id in fixes.moved:
        s = Search(index=settings.WORKS_INDEX, using="walden").source(COUNTED).extra(size=MAX_PROFILE_WORKS)
        found = s.filter(corrected(Q("term", **{ID_FIELD: author.id}), ID_FIELD, [author.id])).execute().to_dict()
        if found["hits"]["total"]["value"] < MAX_PROFILE_WORKS:
            _count(author, [h["_source"] for h in found["hits"]["hits"]])


def _count(author, works):
    """The numbers of a profile from its works, as the nightly counts them (walden's CreateAuthors): a hidden piece of
    another work counts nowhere."""
    works = [w for w in works if not w.get("is_non_traditional_child")]
    cites = sorted((w.get("cited_by_count") or 0 for w in works), reverse=True)
    author.works_count, author.cited_by_count = len(works), sum(cites)
    author.summary_stats.h_index = sum(c >= rank for rank, c in enumerate(cites, 1))
    author.summary_stats.i10_index = sum(c >= 10 for c in cites)
    this_year, years = time.gmtime().tm_year, defaultdict(Counter)
    for w in works:
        if w.get("publication_year") is not None:
            years[w["publication_year"]].update(
                works_count=1, oa_works_count=int(bool((w.get("open_access") or {}).get("is_oa"))))
        for c in w.get("counts_by_year") or []:
            if c.get("cited_by_count"):
                years[c["year"]].update(cited_by_count=c["cited_by_count"])
    keys = ("works_count", "oa_works_count", "cited_by_count")
    author.counts_by_year = [{"year": y, **{k: n[k] for k in keys}} for y, n in sorted(years.items()) if y <= this_year]
