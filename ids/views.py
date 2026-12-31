import logging
import random
import re
import time

from elasticsearch_dsl import Q, Search
from flask import Blueprint, Response, abort, redirect, request, url_for, jsonify

import settings
from clinical_trials.contract import TRIAL_ID
from core.release_gate import trials_visible
from core.merged_ids import merged_winner
from core.merged_keywords import surviving_keyword
from works import lakebase, patched

logger = logging.getLogger(__name__)
from core.utils import get_data_version_connection
from authors.schemas import AuthorsSchema
from author_types.schemas import AuthorTypesSchema
from awards.schemas import AwardsSchema
from concepts.schemas import ConceptsSchema
from continents.schemas import ContinentsSchema
from contributor_roles.schemas import ContributorRolesSchema
from countries.schemas import CountriesSchema
from domains.schemas import DomainsSchema
from indexes.schemas import IndexesSchema
from oa_statuses.schemas import OaStatusesSchema
from source_lists.schemas import SourceListsSchema
from link_types.schemas import LinkTypesSchema
from study_designs.schemas import StudyDesignsSchema
from fields.schemas import FieldsSchema
from funders.schemas import FundersSchema
from ids.utils import id_location
from ids.utils import (
    arxiv_copy_urls,
    arxiv_doi,
    arxiv_form,
    is_author_openalex_id,
    is_bare_doi,
    doi_without_trailing_punctuation,
    is_award_openalex_id,
    is_concept_openalex_id,
    is_funder_openalex_id,
    is_institution_openalex_id,
    is_openalex_id,
    is_orcid,
    is_publisher_openalex_id,
    is_source_openalex_id,
    is_topic_openalex_id,
    is_pubmed_url,
    is_work_openalex_id,
    lower_scheme,
    normalize_arxiv,
    normalize_doi,
    normalize_issn,
    normalize_openalex_id,
    normalize_orcid,
    normalize_pmid,
    normalize_pmcid,
    normalize_ror,
    normalize_scopus_id,
    process_id_only_fields,
    wikidata_query,
)
from institution_types.schemas import InstitutionTypesSchema
from institution_types.views import DESCRIPTIONS as INSTITUTION_TYPE_DESCRIPTIONS
from institutions.schemas import InstitutionsSchema
from keywords.schemas import KeywordsSchema
from languages.schemas import LanguagesSchema
from licenses.schemas import LicensesSchema
from licenses.views import DISPLAY_NAMES as LICENSE_DISPLAY_NAMES, DESCRIPTIONS as LICENSE_DESCRIPTIONS
from locations.schemas import LocationsSchema
from publishers.schemas import PublishersSchema
from sources.schemas import SourcesSchema
from source_types.schemas import SourceTypesSchema
from source_types.views import DESCRIPTIONS as SOURCE_TYPE_DESCRIPTIONS
from sdgs.schemas import SdgsSchema
from subfields.schemas import SubfieldsSchema
from topics.schemas import TopicsSchema
from work_types.schemas import TypesSchema
from works.schemas import WorksSchema

blueprint = Blueprint("ids", __name__)


def redirect_if_merged(endpoint, short_id, connection):
    """301 to the winner when `short_id` (work, author, source, institution or funder) was merged away, else None.
    Best effort, no permanence promise (Jason 2026-10-27, #1037).

    Merge losers have no doc in the entity index; the merge-* indexes name the winner
    (core.merged_ids, oxjob #1124). The proxy follows the 301, so API callers get the winner's record."""
    winner = merged_winner(short_id, connection)
    if winner:
        return redirect(url_for(endpoint, id=winner, **request.args), code=301)
    return None


def most_works_first(s):
    """Several records can hold one external id: an ORCID on a profile and its splinters, a ROR on a funder and
    its sub-unit. Return the best-scoring one (only the ORCID query scores; filters score 0), then the one with
    the most works; the id breaks ties so the pick is stable (oxjob #1884)."""
    return s.sort("_score", "-works_count", "id").extra(size=1)


# works


@blueprint.route("/works/RANDOM")
@blueprint.route("/works/random")
def works_random_get():
    s = Search(index=settings.WORKS_INDEX)
    only_fields = process_id_only_fields(request, WorksSchema)

    # divide queries into year groups to limit how much work the random function_score has to do
    year_groups = [
        Q("range", publication_year={"lt": 1965}),
        Q("range", publication_year={"gte": 1965, "lte": 1985}),
        Q("range", publication_year={"gte": 1986, "lte": 1990}),
        Q("range", publication_year={"gte": 1991, "lte": 1995}),
        Q("range", publication_year={"gte": 1996, "lte": 2000}),
        Q("range", publication_year={"gte": 2001, "lte": 2004}),
        Q("range", publication_year={"gte": 2005, "lte": 2006}),
        Q("range", publication_year={"gte": 2007, "lte": 2010}),
        Q("range", publication_year={"gte": 2011, "lte": 2014}),
        Q("range", publication_year={"gte": 2015, "lte": 2018}),
        Q("range", publication_year={"gte": 2019, "lte": 2020}),
        Q("range", publication_year={"gt": 2020}),
    ]
    random_query = Q(
        "function_score",
        functions={"random_score": {}},
        query=random.choice(year_groups),
    )
    s = s.query(random_query).extra(size=1)
    response = s.execute()
    works_schema = WorksSchema(context={"display_relevance": False}, only=only_fields)
    return works_schema.dump(response[0])


def _held_id_search(s, served_q, copy_urls=(), held_q=None):
    """The work serving this id first; else a work holding it on one of its copies (an arXiv page, a DOI on a
    location, oxjob #2157). Lakebase's id map holds only served ids, so these reach ES; ties go to the lowest id, so the
    answer is the same every time. held_q replaces the copy-page match. Not for PMIDs / PMCIDs (oxjob #2155, 11 Nov):
    about 1 in 5 held PubMed records and 1 in 15 held PMC copies are another article, so those answer 404."""
    held_q = held_q or Q("terms", locations_full__landing_page_url=list(copy_urls))
    q = Q("bool", should=[Q("constant_score", filter=served_q, boost=2.0),
                          Q("constant_score", filter=held_q, boost=1.0)],
          minimum_should_match=1)
    return s.query(q).sort({"_score": "desc"}, {"id": "asc"})


EMPTY_REFERENCES = '{"references":[]}'


@blueprint.route("/entities/works/<id>/references")
@blueprint.route("/works/<id>/references/")
@blueprint.route("/works/<id>/references")  # registered first (decorators apply bottom-up), so url_for builds this one
def works_references_get(id):
    """oxjob #2347: the work's reference list, `{"references": [{"raw_reference_string", "raw_doi", "work_id"}]}`, as
    stored in Lakebase (served verbatim). OpenAlex work ids only; [] for a work with no references; a merged-away id
    redirects to the winner's list; 404 for an unknown work."""
    if not is_work_openalex_id(id):
        abort(404, description=f"Work {id[:300]} not found (use the work's OpenAlex ID, e.g. W2741809807)")
    clean_id = normalize_openalex_id(id)
    if clean_id != id:
        return redirect(url_for("ids.works_references_get", id=clean_id, **request.args))
    if not lakebase.lakebase_enabled():
        abort(503, description="References are unavailable right now")
    work_id = int(clean_id[1:])
    exists, doc = lakebase.get_work_references(work_id)
    if not exists:
        merged = redirect_if_merged("ids.works_references_get", clean_id, get_data_version_connection(request))
        if merged:
            return merged
        abort(404, description=f"Work {clean_id} not found")
    return Response(doc or EMPTY_REFERENCES, mimetype="application/json")


def registry_copy_answer(url):
    """A 404 naming the clinical trial a removed registry-copy work became (SCHEMA § 1: a copy of a trial's registry
    record isn't a work, it is the trial), or None; `url` is the work's id or its DOI. Like the retired grant type, the
    answer says where it went rather than serving a trial where a work was asked for; hidden with the trials until
    launch."""
    from clinical_trials.views import trial_of_registry_copy   # it imports works' serializer chain
    from core.release_gate import _request_key
    if not (settings.CLINICAL_TRIALS_PUBLIC or _request_key()):
        return None                  # before launch only an admin's key sees trials: a keyless miss never asks
    trial = trial_of_registry_copy(url)
    if not trial or not trials_visible():
        return None
    location = f"https://api.openalex.org/clinical-trials/{trial}"   # the public name, as the grant type's message
    return {"error": "Not Found",
            "message": f"{url.split('/', 3)[3]} isn't a work: it was a copy of a clinical trial's registry record, and is now "
                       f"the clinical trial {trial}. Find it at {location}",
            "clinical_trial_id": f"https://openalex.org/{trial}"}, 404


@blueprint.route("/works/<path:id>")
@blueprint.route("/entities/works/<path:id>")
def works_id_get(id):
    connection = get_data_version_connection(request)
    index_name = settings.WORKS_INDEX

    s = Search(index=index_name, using=connection)
    only_fields = process_id_only_fields(request, WorksSchema)
    # oxjob #576: (kind, key) for the Lakebase point-lookup path; None = ES-only id form
    lakebase_lookup = None
    # the OpenAlex id this request asked for, set only by its own branch: the pmid:/pmcid: branches cut their
    # prefix off `id`, and "S0016-5085(16)00131-1" then reads like a source id (oxjob #1907)
    merged_lookup_id = None
    doi_as_typed = None  # set by the DOI branch: a miss retries without trailing punctuation (oxjob #2201)
    id = lower_scheme(id)  # DOI:, PMID:, PMCID:, MAG:, arXiv: work like their lower-case forms (oxjob #2157)

    if is_openalex_id(id):
        clean_id = normalize_openalex_id(id)
        if clean_id != id:
            return redirect(url_for("ids.works_id_get", id=clean_id, **request.args))
        clean_id = int(clean_id[1:])
        full_openalex_id = f"https://openalex.org/W{clean_id}"
        merged_lookup_id = f"W{clean_id}"

        query = Q("term", ids__openalex=full_openalex_id)
        s = s.filter(query)
        lakebase_lookup = ("work_id", clean_id)
    elif id.startswith("mag:"):
        clean_id = id.replace("mag:", "")
        clean_id = f"W{clean_id}"
        return redirect(url_for("ids.works_id_get", id=clean_id, **request.args))
    elif id.startswith("pmid:") or is_pubmed_url(id):
        id = id.replace("pmid:", "")
        clean_pmid = normalize_pmid(id)
        if not clean_pmid:
            abort(404)
        full_pmid = f"https://pubmed.ncbi.nlm.nih.gov/{clean_pmid}"
        s = s.filter(Q("term", ids__pmid=full_pmid))  # served only, never a held copy (oxjob #2155)
        lakebase_lookup = ("ext_id", full_pmid)
    elif id.startswith("pmcid:"):
        id = id.replace("pmcid:", "")
        clean_pmcid = normalize_pmcid(id)
        full_pmcid = f"https://www.ncbi.nlm.nih.gov/pmc/articles/{clean_pmcid}"
        s = s.filter(Q("term", ids__pmcid=full_pmcid))  # served only, never a held copy (oxjob #2155)
    elif (arxiv_text := arxiv_form(id)) is not None:
        # arxiv:<id>, an arxiv.org abs/pdf URL or a bare 2305.18290 -> arXiv's DOI, so the answer is the work
        # doi:10.48550/arxiv.<id> returns; ES also finds a work holding only an arXiv page (oxjob #2157)
        arxiv_id = normalize_arxiv(arxiv_text)
        if not arxiv_id:
            abort(404)
        full_doi = arxiv_doi(arxiv_id)
        s = _held_id_search(s, Q("term", ids__doi=full_doi), arxiv_copy_urls(arxiv_id))
        lakebase_lookup = ("ext_id", full_doi)
    elif "doi" in id.lower() or is_bare_doi(id):
        clean_doi = normalize_doi(id, return_none_if_error=True)
        if not clean_doi:
            abort(404)
        full_doi = f"https://doi.org/{clean_doi}"
        doi_as_typed = clean_doi
        # a Lakebase miss (lag, error) still finds a DOI held on a location, as filter=doi: does (#1573, oxjob #2157),
        # or a registry's alias DOI of the work's publication, which Lakebase doesn't hold (oxjob #2957)
        s = _held_id_search(s, Q("term", ids__doi=full_doi),
                            held_q=Q("term", locations_full__doi__lower=full_doi) | Q("term", alias_dois=full_doi))
        lakebase_lookup = ("ext_id", full_doi)
    else:
        abort(404)

    # oxjob #576: Lakebase-first for point lookups; any miss or error falls
    # through to the unchanged ES path below. (get_data_version_connection
    # returns 'walden' for ALL requests post works-v34 cutover, so it must not
    # gate this branch.)
    if lakebase_lookup and lakebase.should_route(request):
        t0 = time.time()
        try:
            if lakebase_lookup[0] == "work_id":
                doc = lakebase.get_work_doc(lakebase_lookup[1])
            else:
                doc = lakebase.get_work_doc_by_ext_id(lakebase_lookup[1])
            if doc is not None and patched.is_patched(doc["id"]):  # a profile fix only Elasticsearch has yet (#4379)
                doc = None
        except Exception:
            logger.exception("lakebase_lookup backend=lakebase outcome=error id_kind=%s; falling back to ES",
                             lakebase_lookup[0])
            doc = None
        if doc is not None:
            logger.info("lakebase_lookup backend=lakebase outcome=hit id_kind=%s fetch_ms=%.1f",
                        lakebase_lookup[0], (time.time() - t0) * 1000)
            works_schema = WorksSchema(
                context={"display_relevance": False, "single_record": True},
                only=only_fields,
            )
            return works_schema.dump(lakebase.LakebaseHit(doc))
        logger.info("lakebase_lookup backend=es_fallback outcome=miss id_kind=%s fetch_ms=%.1f",
                    lakebase_lookup[0], (time.time() - t0) * 1000)

    response = s.execute()

    if not response:
        if merged_lookup_id:
            merged = redirect_if_merged("ids.works_id_get", merged_lookup_id, connection)
            if merged:
                return merged
        if merged_lookup_id or doi_as_typed:
            became_trial = registry_copy_answer(full_openalex_id if merged_lookup_id else full_doi)
            if became_trial:
                return became_trial
        # No work has the DOI as typed: try it without the punctuation a sentence left on its end
        # ('10.1038/s41598-024-79743-y,'). As typed first, since a few real DOIs end in '.' (oxjob #2201).
        if doi_as_typed and doi_without_trailing_punctuation(doi_as_typed):
            return works_id_get("doi:" + doi_without_trailing_punctuation(doi_as_typed))
        abort(404)
    works_schema = WorksSchema(
        context={"display_relevance": False, "single_record": True}, only=only_fields
    )
    return works_schema.dump(response[0])


@blueprint.route("/v2/works/<path:id>")
def works_v2_id_get(id):
    s = Search(index=settings.WORKS_INDEX, using="walden")
    only_fields = process_id_only_fields(request, WorksSchema)

    if is_openalex_id(id):
        clean_id = normalize_openalex_id(id)
        if clean_id != id:
            return redirect(url_for("ids.works_v2_id_get", id=clean_id, **request.args))
        clean_id = int(clean_id[1:])
        full_openalex_id = f"https://openalex.org/W{clean_id}"
        query = Q("term", id=full_openalex_id)
        s = s.filter(query)
    elif id.startswith("mag:"):
        clean_id = id.replace("mag:", "")
        clean_id = f"W{clean_id}"
        return redirect(url_for("ids.works_id_get", id=clean_id, **request.args))
    elif id.startswith("pmid:") or is_pubmed_url(id):
        id = id.replace("pmid:", "")
        clean_pmid = normalize_pmid(id)
        if not clean_pmid:
            abort(404)
        full_pmid = f"https://pubmed.ncbi.nlm.nih.gov/{clean_pmid}"
        query = Q("term", ids__pmid=full_pmid)
        s = s.filter(query)
    elif id.startswith("pmcid:"):
        id = id.replace("pmcid:", "")
        clean_pmcid = normalize_pmcid(id)
        full_pmcid = f"https://www.ncbi.nlm.nih.gov/pmc/articles/{clean_pmcid}"
        query = Q("term", ids__pmcid=full_pmcid)
        s = s.filter(query)
    elif id.startswith("doi:") or ("doi" in id):
        clean_doi = normalize_doi(id, return_none_if_error=True)
        if not clean_doi:
            abort(404)
        full_doi = f"https://doi.org/{clean_doi}"
        query = Q("term", ids__doi=full_doi)
        s = s.filter(query)
    else:
        abort(404)
    response = s.execute()
    if not response:
        abort(404)
    works_schema = WorksSchema(
        context={"display_relevance": False, "single_record": True}, only=only_fields
    )
    return works_schema.dump(response[0])


# Author


@blueprint.route("/authors/RANDOM")
@blueprint.route("/authors/random")
@blueprint.route("/people/random")
def authors_random_get():
    connection = get_data_version_connection(request)
    index_name = settings.AUTHORS_INDEX_WALDEN if connection == 'walden' else settings.AUTHORS_INDEX_LEGACY
    s = Search(index=index_name, using=connection)
    only_fields = process_id_only_fields(request, AuthorsSchema)

    # divide queries into year groups to limit how much work the random function_score has to do
    cited_by_groups = [
        Q("term", cited_by_count=0),
        Q("range", cited_by_count={"gt": 1}),
    ]
    random_query = Q(
        "function_score",
        functions={"random_score": {}},
        query=random.choice(cited_by_groups),
    )
    s = s.query(random_query).extra(size=1)
    response = s.execute()
    authors_schema = AuthorsSchema(
        context={"display_relevance": False}, only=only_fields
    )
    return authors_schema.dump(response[0])


@blueprint.route("/authors/<path:id>")
@blueprint.route("/people/<path:id>")
@blueprint.route("/entities/authors/<path:id>")
def authors_id_get(id):
    connection = get_data_version_connection(request)
    index_name = settings.AUTHORS_INDEX_WALDEN if connection == 'walden' else settings.AUTHORS_INDEX_LEGACY

    s = Search(index=index_name, using=connection)
    only_fields = process_id_only_fields(request, AuthorsSchema)
    merged_lookup_id = None  # set only by the OpenAlex-id branch (oxjob #1907)

    if is_openalex_id(id):
        clean_id = normalize_openalex_id(id)
        if clean_id != id:
            return redirect(url_for("ids.authors_id_get", id=clean_id, **request.args))
        author_id = int(clean_id[1:])
        full_author_id = f"https://openalex.org/A{author_id}"
        merged_lookup_id = f"A{author_id}"
        query = Q("term", ids__openalex=full_author_id)
        s = s.filter(query)
    elif id.startswith("mag:"):
        clean_id = id.replace("mag:", "")
        clean_id = f"A{clean_id}"
        return redirect(url_for("ids.authors_id_get", id=clean_id, **request.args))
    elif is_orcid(id):
        clean_orcid = normalize_orcid(id)
        if not clean_orcid:
            return abort(404)
        full_orcid = f"https://orcid.org/{clean_orcid}"
        # the profile holding it as its primary ORCID (score 2 or 3) beats one that only observed it (1)
        query = Q(
            "bool",
            should=[
                Q("constant_score", filter=Q("term", ids__orcid=full_orcid), boost=2),
                Q("constant_score", filter=Q("term", ids__observed_orcids=full_orcid)),
            ],
        )
        s = s.query(query)
    elif id.startswith("ror:") or ("ror.org" in id):
        # oxjob #2437: an organization author by its ROR ID (ids.ror); the profile with the most works
        clean_ror = normalize_ror(id)
        if not clean_ror:
            return abort(404)
        s = s.filter(Q("term", ids__ror=f"https://ror.org/{clean_ror}"))
    elif id.startswith("scopus:") or id.startswith("https://www.scopus.com"):
        scopus_id = id.replace("scopus:", "")
        clean_scopus = normalize_scopus_id(scopus_id)
        if not clean_scopus:
            return abort(404)
        query = Q("term", ids__scopus__keyword=clean_scopus)
        s = s.filter(query)
    else:
        abort(404)
    response = most_works_first(s).execute()
    if not response:
        if merged_lookup_id:
            merged = redirect_if_merged("ids.authors_id_get", merged_lookup_id, connection)
            if merged:
                return merged
        abort(404)
    authors_schema = AuthorsSchema(
        context={"display_relevance": False}, only=only_fields
    )
    return authors_schema.dump(response[0])


# Institution


@blueprint.route("/institutions/RANDOM")
@blueprint.route("/institutions/random")
def institutions_random_get():
    s = Search(index=settings.INSTITUTIONS_INDEX)
    only_fields = process_id_only_fields(request, InstitutionsSchema)

    random_query = Q("function_score", functions={"random_score": {}})
    s = s.query(random_query).extra(size=1)
    response = s.execute()
    institutions_schema = InstitutionsSchema(
        context={"display_relevance": False}, only=only_fields
    )
    return institutions_schema.dump(response[0])


@blueprint.route("/institutions/<path:id>")
@blueprint.route("/entities/institutions/<path:id>")
def institutions_id_get(id):
    connection = get_data_version_connection(request)

    s = Search(index=settings.INSTITUTIONS_INDEX, using=connection)
    only_fields = process_id_only_fields(request, InstitutionsSchema)
    merged_lookup_id = None

    if is_openalex_id(id):
        clean_id = normalize_openalex_id(id)
        if clean_id != id:
            return redirect(
                url_for("ids.institutions_id_get", id=clean_id, **request.args)
            )
        clean_id = int(clean_id[1:])
        full_openalex_id = f"https://openalex.org/I{clean_id}"
        merged_lookup_id = f"I{clean_id}"
        query = Q("term", ids__openalex=full_openalex_id)
        s = s.filter(query)
    elif id.startswith("mag:"):
        clean_id = id.replace("mag:", "")
        clean_id = f"I{clean_id}"
        return redirect(url_for("ids.institutions_id_get", id=clean_id, **request.args))
    elif id.startswith("ror:") or ("ror.org" in id):
        clean_ror = normalize_ror(id)
        if not clean_ror:
            abort(404)
        full_ror = f"https://ror.org/{clean_ror}"
        query = Q("term", ror=full_ror)
        s = s.filter(query)
    elif id.startswith("wikidata:") or ("wikidata" in id):
        query = wikidata_query("ids.wikidata", id)
        if not query:
            abort(404)
        s = s.filter(query)
    else:
        abort(404)

    response = most_works_first(s).execute()
    if not response.hits:
        if merged_lookup_id:  # merged-away institution: 301 to the survivor (#1037, ZD 4322)
            merged = redirect_if_merged("ids.institutions_id_get", merged_lookup_id, connection)
            if merged:
                return merged
        abort(404)

    institutions_schema = InstitutionsSchema(
        context={"display_relevance": False}, only=only_fields
    )
    return institutions_schema.dump(response[0])


# Concept


@blueprint.route("/concepts/RANDOM")
@blueprint.route("/concepts/random")
def concepts_random_get():
    s = Search(index=settings.CONCEPTS_INDEX)
    only_fields = process_id_only_fields(request, ConceptsSchema)

    random_query = Q("function_score", functions={"random_score": {}})
    s = s.query(random_query).extra(size=1)
    response = s.execute()
    concepts_schema = ConceptsSchema(
        context={"display_relevance": False}, only=only_fields
    )
    return concepts_schema.dump(response[0])


@blueprint.route("/concepts/<path:id>")
@blueprint.route("/entities/concepts/<path:id>")
def concepts_id_get(id):
    connection = get_data_version_connection(request)

    s = Search(index=settings.CONCEPTS_INDEX, using=connection)
    only_fields = process_id_only_fields(request, ConceptsSchema)

    if is_openalex_id(id):
        clean_id = normalize_openalex_id(id)
        if clean_id != id:
            return redirect(url_for("ids.concepts_id_get", id=clean_id, **request.args))
        clean_id = int(clean_id[1:])
        full_openalex_id = f"https://openalex.org/C{clean_id}"
        query = Q("term", ids__openalex=full_openalex_id)
        s = s.filter(query)
    elif id.startswith("mag:"):
        clean_id = id.replace("mag:", "")
        clean_id = f"C{clean_id}"
        return redirect(url_for("ids.concepts_id_get", id=clean_id, **request.args))
    elif id.startswith("wikidata:") or ("wikidata" in id):
        # several concepts can share a Wikidata id (Q420: Biology and Biological sciences)
        query = wikidata_query("wikidata", id)
        if not query:
            abort(404)
        s = s.filter(query)
    else:
        abort(404)
    response = most_works_first(s).execute()
    if not response:
        abort(404)
    concepts_schema = ConceptsSchema(
        context={"display_relevance": False}, only=only_fields
    )
    return concepts_schema.dump(response[0])


@blueprint.route("/concepts/name/<string:name>")
def concepts_name_get(name):
    s = Search(index=settings.CONCEPTS_INDEX)

    query = Q("match_phrase_prefix", display_name=name)
    s = s.query(query)
    response = s.execute()
    if not response:
        abort(404)
    concepts_schema = ConceptsSchema(context={"display_relevance": False})
    return concepts_schema.dump(response[0])


# Funder


@blueprint.route("/funders/RANDOM")
@blueprint.route("/funders/random")
def funders_random_get():
    s = Search(index=settings.FUNDERS_INDEX)
    only_fields = process_id_only_fields(request, FundersSchema)

    random_query = Q("function_score", functions={"random_score": {}})
    s = s.query(random_query).extra(size=1)
    response = s.execute()
    funders_schema = FundersSchema(
        context={"display_relevance": False}, only=only_fields
    )
    return funders_schema.dump(response[0])


@blueprint.route("/funders/<path:id>")
@blueprint.route("/entities/funders/<path:id>")
def funders_id_get(id):
    connection = get_data_version_connection(request)

    s = Search(index=settings.FUNDERS_INDEX, using=connection)
    only_fields = process_id_only_fields(request, FundersSchema)
    merged_lookup_id = None  # set only by the OpenAlex-id branch (oxjob #1907)

    if is_openalex_id(id):
        clean_id = normalize_openalex_id(id)
        if clean_id != id:
            return redirect(url_for("ids.funders_id_get", id=clean_id, **request.args))
        clean_id = int(clean_id[1:])
        full_openalex_id = f"https://openalex.org/F{clean_id}"
        merged_lookup_id = f"F{clean_id}"
        query = Q("term", ids__openalex=full_openalex_id)
        s = s.filter(query)
    elif id.startswith("ror:") or ("ror.org" in id):
        clean_ror = normalize_ror(id)
        if not clean_ror:
            abort(404)
        full_ror = f"https://ror.org/{clean_ror}"
        query = Q("term", ids__ror=full_ror)
        s = s.filter(query)
    elif id.startswith("wikidata:") or ("wikidata" in id):
        query = wikidata_query("ids.wikidata", id)
        if not query:
            abort(404)
        s = s.filter(query)
    elif id.startswith("doi:") or ("doi.org/" in id.lower()):
        # the Funder DOI, stored bare (10.13039/100000001)
        clean_doi = normalize_doi(id, return_none_if_error=True)
        if not clean_doi:
            abort(404)
        s = s.filter(Q("term", ids__doi__keyword=clean_doi))
    elif id.startswith("crossref:"):
        # the Crossref Funder Registry id, a number (100000001)
        crossref_id = id[len("crossref:"):].strip()
        if not crossref_id.isdigit() or len(crossref_id) > 18:
            abort(404)
        s = s.filter(Q("term", ids__crossref=int(crossref_id)))
    else:
        abort(404)
    response = most_works_first(s).execute()
    if not response:
        if merged_lookup_id:
            merged = redirect_if_merged("ids.funders_id_get", merged_lookup_id, connection)
            if merged:
                return merged
        abort(404)
    funders_schema = FundersSchema(
        context={"display_relevance": False}, only=only_fields
    )
    return funders_schema.dump(response[0])


# Publisher


@blueprint.route("/publishers/<path:id>")
@blueprint.route("/entities/publishers/<path:id>")
def publishers_id_get(id):
    connection = get_data_version_connection(request)

    s = Search(index=settings.PUBLISHERS_INDEX, using=connection)
    only_fields = process_id_only_fields(request, PublishersSchema)
    merged_lookup_id = None  # set only by the OpenAlex-id branch (oxjob #1024: merged-away publishers)

    if is_openalex_id(id):
        clean_id = normalize_openalex_id(id)
        if clean_id != id:
            return redirect(
                url_for("ids.publishers_id_get", id=clean_id, **request.args)
            )
        clean_id = int(clean_id[1:])
        full_openalex_id = f"https://openalex.org/P{clean_id}"
        merged_lookup_id = f"P{clean_id}"

        # Use different field name for v2
        if connection == 'walden':
            query = Q("term", id=full_openalex_id)
        else:
            query = Q("term", ids__openalex=full_openalex_id)
        s = s.filter(query)
    elif id.startswith("ror:") or ("ror.org" in id):
        clean_ror = normalize_ror(id)
        if not clean_ror:
            abort(404)
        full_ror = f"https://ror.org/{clean_ror}"
        query = Q("term", ids__ror=full_ror)
        s = s.filter(query)
    elif id.startswith("wikidata:") or ("wikidata" in id):
        query = wikidata_query("ids.wikidata", id)
        if not query:
            abort(404)
        s = s.filter(query)
    else:
        abort(404)

    response = most_works_first(s).execute()

    if not response:
        if merged_lookup_id:  # merged-away publisher: 301 to the record kept (#1024)
            merged = redirect_if_merged("ids.publishers_id_get", merged_lookup_id, connection)
            if merged:
                return merged
        abort(404)
    publishers_schema = PublishersSchema(
        context={"display_relevance": False}, only=only_fields
    )
    return publishers_schema.dump(response[0])


@blueprint.route("/publishers/RANDOM")
@blueprint.route("/publishers/random")
def publishers_random_get():
    s = Search(index=settings.PUBLISHERS_INDEX)
    only_fields = process_id_only_fields(request, PublishersSchema)

    random_query = Q("function_score", functions={"random_score": {}})
    s = s.query(random_query).extra(size=1)
    response = s.execute()
    publishers_schema = PublishersSchema(
        context={"display_relevance": False}, only=only_fields
    )
    return publishers_schema.dump(response[0])


# Source


@blueprint.route("/sources/RANDOM")
@blueprint.route("/sources/random")
@blueprint.route("/journals/random")
def sources_random_get():
    s = Search(index=settings.SOURCES_INDEX)
    only_fields = process_id_only_fields(request, SourcesSchema)

    random_query = Q("function_score", functions={"random_score": {}})
    s = s.query(random_query).extra(size=1)
    response = s.execute()
    sources_schema = SourcesSchema(
        context={"display_relevance": False}, only=only_fields
    )
    return sources_schema.dump(response[0])


@blueprint.route("/sources/<path:id>")
@blueprint.route("/journals/<path:id>", endpoint="journals_id_get")
@blueprint.route("/entities/sources/<path:id>")
def sources_id_get(id):
    connection = get_data_version_connection(request)

    s = Search(index=settings.SOURCES_INDEX, using=connection)
    only_fields = process_id_only_fields(request, SourcesSchema)
    merged_lookup_id = None  # set only by the OpenAlex-id branch (oxjob #1907)

    if is_openalex_id(id):
        clean_id = normalize_openalex_id(id)
        if clean_id != id:
            return redirect(url_for("ids.sources_id_get", id=clean_id, **request.args))
        clean_id = int(clean_id[1:])
        full_openalex_id = f"https://openalex.org/S{clean_id}"
        merged_lookup_id = f"S{clean_id}"

        # Use different field name for v2
        if connection == 'walden':
            query = Q("term", id=full_openalex_id)
        else:
            query = Q("term", ids__openalex=full_openalex_id)
        s = s.filter(query)
    elif id.startswith("mag:"):
        clean_id = id.replace("mag:", "")
        clean_id = f"S{clean_id}"
        return redirect(url_for("ids.sources_id_get", id=clean_id, **request.args))
    elif id.startswith("issn:"):
        clean_issn = normalize_issn(id)
        if not clean_issn:
            abort(404)
        query = Q("term", ids__issn__lower=clean_issn)
        response = most_works_first(s.filter(query)).execute()
        if response:
            record_id = response[0].id
            clean_id = normalize_openalex_id(record_id)
            return redirect(url_for("ids.sources_id_get", id=clean_id, **request.args))
        else:
            abort(404)
    elif id.startswith("issn_l:"):
        clean_issn = normalize_issn(id)
        if not clean_issn:
            abort(404)
        query = Q("term", ids__issn_l__lower=clean_issn)
        response = most_works_first(s.filter(query)).execute()
        if response:
            record_id = response[0].id
            clean_id = normalize_openalex_id(record_id)
            return redirect(url_for("ids.sources_id_get", id=clean_id, **request.args))
        else:
            abort(404)
    else:
        abort(404)
        
    response = s.execute()

    if not response:
        if merged_lookup_id:
            merged = redirect_if_merged("ids.sources_id_get", merged_lookup_id, connection)
            if merged:
                return merged
        abort(404)
    sources_schema = SourcesSchema(
        context={"display_relevance": False}, only=only_fields
    )
    return sources_schema.dump(response[0])


# Topic


@blueprint.route("/topics/RANDOM")
@blueprint.route("/topics/random")
def topics_random_get():
    s = Search(index=settings.TOPICS_INDEX)
    only_fields = process_id_only_fields(request, TopicsSchema)

    random_query = Q("function_score", functions={"random_score": {}})
    s = s.query(random_query).extra(size=1)
    response = s.execute()
    topics_schema = TopicsSchema(context={"display_relevance": False}, only=only_fields)
    return topics_schema.dump(response[0])


@blueprint.route("/topics/<path:id>")
@blueprint.route("/entities/topics/<path:id>")
def topics_id_get(id):
    connection = get_data_version_connection(request)

    s = Search(index=settings.TOPICS_INDEX, using=connection)
    only_fields = process_id_only_fields(request, TopicsSchema)

    if is_openalex_id(id):
        clean_id = normalize_openalex_id(id)
        if clean_id != id:
            return redirect(url_for("ids.topics_id_get", id=clean_id, **request.args))
        clean_id = int(clean_id[1:])
        full_openalex_id = f"https://openalex.org/T{clean_id}"
        query = Q("term", id=full_openalex_id)
        s = s.filter(query)
    else:
        abort(404)
    response = s.execute()
    if not response:
        abort(404)
    topics_schema = TopicsSchema(context={"display_relevance": False}, only=only_fields)
    return topics_schema.dump(response[0])


def award_location(short_id):
    return id_location("ids.awards_id_get", short_id)


def award_search_execute(search):
    try:
        response = search.execute()
        body = response.to_dict()
        shards = body.get("_shards")
        # A response without completeness metadata is malformed, not successful.
        if not isinstance(shards, dict) or "failed" not in shards or "timed_out" not in body:
            raise RuntimeError("award backend response lacks completeness metadata")
        if shards.get("failed") or body.get("timed_out"):
            raise RuntimeError("incomplete award backend response")
        return response
    except Exception:
        logger.exception("award backend lookup failed")
        abort(503)


def award_redirect_target(connection, full_id):
    response = award_search_execute(
        Search(index="merge-awards", using=connection)
        .filter("ids", values=[full_id])
    )
    if not response:
        return None
    if len(response) != 1:
        abort(503)
    target = getattr(response[0], "merge_into_id", None)
    if not isinstance(target, str) or not re.fullmatch(r"https://openalex\.org/G[0-9]+", target):
        abort(503)
    if target == full_id:
        abort(503)
    return target.rsplit("/", 1)[-1]


@blueprint.route("/awards/<path:id>")
def awards_id_get(id):
    connection = "walden"
    only_fields = process_id_only_fields(request, AwardsSchema)
    if not is_award_openalex_id(id):
        abort(404)
    clean_id = normalize_openalex_id(id)
    if clean_id != id:
        return redirect(award_location(clean_id))
    full_openalex_id = f"https://openalex.org/G{int(clean_id[1:])}"
    response = award_search_execute(
        Search(index=settings.AWARDS_INDEX, using=connection)
        .filter(Q("term", id=full_openalex_id))
    )
    if response:
        try:
            awards_schema = AwardsSchema(context={"display_relevance": False}, only=only_fields)
            return awards_schema.dump(response[0])
        except Exception:
            logger.exception("award document serialization failed")
            abort(503)
    target = award_redirect_target(connection, full_openalex_id)
    if target is not None:
        return redirect(award_location(target), code=301)
    abort(404)


def get_by_openalex_external_id(index, schema, id):
    connection = get_data_version_connection(request)

    s = Search(index=index, using=connection)
    only_fields = process_id_only_fields(request, schema)

    if index.startswith("institution-types"):
        entity_name = endpoint_name = "institution-types"
    elif index.startswith("source-types"):
        entity_name = endpoint_name = "source-types"
    elif index.startswith("work-types"):
        entity_name = "work-types"
        endpoint_name = "types"
    elif index.startswith("oa-statuses"):
        entity_name = endpoint_name = "oa-statuses"
    elif index.startswith("source-lists"):
        # split("-")[0] would give "source" and 404 every lookup (oxjob #1205)
        entity_name = endpoint_name = "source-lists"
    elif index.startswith("study-designs"):
        # split("-")[0] would give "study" (oxjob #1312)
        entity_name = endpoint_name = "study-designs"
    elif index.startswith("contributor-roles"):
        # split("-")[0] would give "contributor" (oxjob #2075)
        entity_name = endpoint_name = "contributor-roles"
    elif index.startswith("link-types"):
        # split("-")[0] would give "link"; the ids are https://openalex.org/link-types/<key> (oxjob #2481)
        entity_name = endpoint_name = "link-types"
    elif index.startswith("author-types"):
        # split("-")[0] would give "author" (oxjob #2437)
        entity_name = endpoint_name = "author-types"
    elif index.startswith("work-relationships"):
        # split("-")[0] would give "work"; the ids are https://openalex.org/relationships/<key> (oxjob #2065)
        entity_name = endpoint_name = "relationships"
    else:
        entity_name = endpoint_name = index.split("-")[0]

    clean_id = str(id).lower()
    formatted_id = f"https://openalex.org/{endpoint_name}/{clean_id}"

    query = Q("term", id__lower=formatted_id)
    response = s.filter(query).execute()

    if not response:
        abort(404, description=f"No {endpoint_name} found matching the ID.")

    schema_instance = schema(context={"display_relevance": False}, only=only_fields)
    return schema_instance.dump(response[0])


@blueprint.route("/sdgs/<path:id>")
@blueprint.route("/entities/sdgs/<path:id>")
def sdgs_id_get(id):
    return get_by_openalex_external_id(settings.SDGS_INDEX, SdgsSchema, id)


@blueprint.route("/continents/<path:id>")
@blueprint.route("/entities/continents/<path:id>")
def continents_id_get(id):
    return get_by_openalex_external_id(settings.CONTINENTS_INDEX, ContinentsSchema, id)


@blueprint.route("/countries/<path:id>")
@blueprint.route("/entities/countries/<path:id>")
def countries_id_get(id):
    return get_by_openalex_external_id(settings.COUNTRIES_INDEX, CountriesSchema, id)


@blueprint.route("/institution-types/<path:id>")
@blueprint.route("/entities/institution-types/<path:id>")
def institution_types_id_get(id):
    result = get_by_openalex_external_id(
        settings.INSTITUTION_TYPES_INDEX, InstitutionTypesSchema, id
    )
    if isinstance(result, dict):
        short_id = result.get("id", "").split("/")[-1]
        result["description"] = INSTITUTION_TYPE_DESCRIPTIONS.get(short_id)
    return result


@blueprint.route("/languages/<path:id>")
@blueprint.route("/entities/languages/<path:id>")
def languages_id_get(id):
    return get_by_openalex_external_id(settings.LANGUAGES_INDEX, LanguagesSchema, id)


@blueprint.route("/oa-statuses/<path:id>")
@blueprint.route("/entities/oa-statuses/<path:id>")
def oa_statuses_id_get(id):
    return get_by_openalex_external_id(settings.OA_STATUSES_INDEX, OaStatusesSchema, id)


@blueprint.route("/source-lists/<path:id>")
@blueprint.route("/entities/source-lists/<path:id>")
def source_lists_id_get(id):
    return get_by_openalex_external_id(settings.SOURCE_LISTS_INDEX, SourceListsSchema, id)


@blueprint.route("/study-designs/<path:id>")
@blueprint.route("/entities/study-designs/<path:id>")
def study_designs_id_get(id):
    return get_by_openalex_external_id(settings.STUDY_DESIGNS_INDEX, StudyDesignsSchema, id)


@blueprint.route("/contributor-roles/<path:id>")
@blueprint.route("/entities/contributor-roles/<path:id>")
def contributor_roles_id_get(id):
    return get_by_openalex_external_id(settings.CONTRIBUTOR_ROLES_INDEX, ContributorRolesSchema, id)


# Any id form names a link type: the key (citation), link-types/citation, its old form relationships/citation
# (oxjob #2481) or either full id (a router may collapse the // after https:).
LINK_TYPE_ID_PREFIX = re.compile(r"^(?:https?:/+openalex\.org/)?(?:link-types|relationships)/", re.IGNORECASE)


@blueprint.route("/link-types/<path:id>")
@blueprint.route("/entities/link-types/<path:id>")
def link_types_id_get(id):
    return get_by_openalex_external_id(settings.LINK_TYPES_INDEX, LinkTypesSchema,
                                       LINK_TYPE_ID_PREFIX.sub("", id.strip()))


@blueprint.route("/author-types/<path:id>")
@blueprint.route("/entities/author-types/<path:id>")
def author_types_id_get(id):
    return get_by_openalex_external_id(settings.AUTHOR_TYPES_INDEX, AuthorTypesSchema, id)


@blueprint.route("/indexes/<path:id>")
@blueprint.route("/entities/indexes/<path:id>")
def indexes_id_get(id):
    return get_by_openalex_external_id(settings.INDEXES_INDEX, IndexesSchema, id)


@blueprint.route("/types/<path:id>")
@blueprint.route("/work-types/<path:id>")
@blueprint.route("/entities/work-types/<path:id>")
def types_id_get(id):
    return get_by_openalex_external_id(settings.WORK_TYPES_INDEX, TypesSchema, id)


@blueprint.route("/source-types/<path:id>")
@blueprint.route("/entities/source-types/<path:id>")
def source_types_id_get(id):
    result = get_by_openalex_external_id(
        settings.SOURCE_TYPES_INDEX, SourceTypesSchema, id
    )
    if isinstance(result, dict):
        short_id = result.get("id", "").split("/")[-1]
        result["description"] = SOURCE_TYPE_DESCRIPTIONS.get(short_id)
    return result


@blueprint.route("/domains/<path:id>")
@blueprint.route("/entities/domains/<path:id>")
def domains_id_get(id):
    return get_by_openalex_external_id(settings.DOMAINS_INDEX, DomainsSchema, id)


@blueprint.route("/fields/<path:id>")
@blueprint.route("/entities/fields/<path:id>")
def fields_id_get(id):
    return get_by_openalex_external_id(settings.FIELDS_INDEX, FieldsSchema, id)


@blueprint.route("/subfields/<path:id>")
@blueprint.route("/entities/subfields/<path:id>")
def subfields_id_get(id):
    return get_by_openalex_external_id(settings.SUBFIELDS_INDEX, SubfieldsSchema, id)


@blueprint.route("/keywords/<path:id>")
@blueprint.route("/entities/keywords/<path:id>")
def keywords_id_get(id):
    connection = get_data_version_connection(request)

    s = Search(index=settings.KEYWORDS_INDEX, using=connection)
    only_fields = process_id_only_fields(request, KeywordsSchema)

    clean_id = str(id).lower()
    formatted_id = f"https://openalex.org/keywords/{clean_id}"

    query = Q("term", id__lower=formatted_id)
    response = s.filter(query).execute()
        
    if not response:
        survivor = surviving_keyword(clean_id)
        if survivor:  # merged into another keyword (oxjob #3902)
            return redirect(url_for("ids.keywords_id_get", id=survivor, **request.args), code=301)
        abort(404)
        
    keywords_schema = KeywordsSchema(context={"display_relevance": False}, only=only_fields)
    return keywords_schema.dump(response[0])


@blueprint.route("/v2/keywords/<path:id>")
def keywords_v2_id_get(id):
    s = Search(index="keywords-v1", using="walden")
    only_fields = process_id_only_fields(request, KeywordsSchema)

    clean_id = str(id).lower()
    formatted_id = f"https://openalex.org/keywords/{clean_id}"
    query = Q("term", id=formatted_id)
    s = s.filter(query)

    response = s.execute()
        
    if not response:
        abort(404)
        
    keywords_schema = KeywordsSchema(context={"display_relevance": False}, only=only_fields)
    return keywords_schema.dump(response[0])


@blueprint.route("/licenses/<path:id>")
@blueprint.route("/entities/licenses/<path:id>")
def licenses_id_get(id):
    result = get_by_openalex_external_id(settings.LICENSES_INDEX, LicensesSchema, id)
    if isinstance(result, dict):
        short_id = result.get("id", "").split("/")[-1]
        if short_id in LICENSE_DISPLAY_NAMES:
            result["display_name"] = LICENSE_DISPLAY_NAMES[short_id]
        if short_id in LICENSE_DESCRIPTIONS:
            result["description"] = LICENSE_DESCRIPTIONS[short_id]
    return result


# Location

@blueprint.route("/locations/<path:id>")
@blueprint.route("/v2/locations/<path:id>")
def locations_id_get(id):
    # Accept the canonical URL forms alongside the bare namespaced id, so a paste
    # of `https://openalex.org/locations/doi:...` (or `locations/doi:...`)
    # resolves (oxjob #850). Slash-lenient: routers collapse the `//` after the
    # scheme, so the view sees `https:/openalex.org/...`. The prefix matches
    # case-insensitively but the captured native id keeps its case — native ids
    # are case-significant.
    m = re.match(r"(?i)^(?:https?:/+openalex\.org/)?locations/(.+)$", id)
    if m:
        id = m.group(1)
    s = Search(index=settings.LOCATIONS_INDEX, using="walden")
    only_fields = process_id_only_fields(request, LocationsSchema)

    query = Q("term", id=id)
    s = s.filter(query)

    response = s.execute()
    
    if not response:
        abort(404)
    
    locations_schema = LocationsSchema(
        context={"display_relevance": False}, only=only_fields
    )
    return locations_schema.dump(response[0])

# Universal


# Retired endpoints answer 410 with where to go instead, not the catch-all's
# "OpenAlex ID format not recognized" (oxjob #1108; ZD 21934 and 7365 hit that).
_SEMANTIC_RETIRED = ("This semantic search endpoint is retired. Use "
                     "/works?search.semantic=<your text> instead: "
                     "https://help.openalex.org/api/semantic-search/")
RETIRED_ENDPOINTS = {
    "changefiles": ("The changefiles endpoint was retired in August 2026. Daily "
                    "updates come from the daily snapshot and the API's sync "
                    "filters: https://help.openalex.org/access/sync/"),
    "find/works": _SEMANTIC_RETIRED,
    "discover/works": _SEMANTIC_RETIRED,
}


def retired_endpoint_message(path):
    """The retirement message for a path under a retired endpoint, else None."""
    p = path.strip("/").lower()
    for prefix, message in RETIRED_ENDPOINTS.items():
        if p == prefix or p.startswith(prefix + "/"):
            return message
    return None


@blueprint.route("/<path:openalex_id>")
def universal_get(openalex_id):
    if not openalex_id:
        return {"message": "Don't panic"}, 404

    # Skip if this is an entities route (e.g., /entities/works)
    if openalex_id.startswith("entities/"):
        abort(404)

    retired = retired_endpoint_message(openalex_id)
    if retired:
        return {"error": "Endpoint retired", "message": retired}, 410

    if LINK_TYPE_ID_PREFIX.match(openalex_id):
        # a link type's full id, either name (oxjob #2481): https://openalex.org/relationships/citation
        query = request.query_string.decode()
        return redirect(f"/link-types/{LINK_TYPE_ID_PREFIX.sub('', openalex_id)}" + (f"?{query}" if query else ""),
                        code=301)

    trial = TRIAL_ID.fullmatch(openalex_id)
    if trial and trials_visible():   # a clinical trial, R and digits only (oxjob #3262); hidden until launch
        return redirect(id_location("clinical_trials.clinical_trials_id_get", f"R{int(trial.group(1))}"))

    if not is_openalex_id(openalex_id):
        return {"message": "OpenAlex ID format not recognized"}, 404

    openalex_id = normalize_openalex_id(openalex_id)
    
    # Check awards first since it's a new entity type
    if is_award_openalex_id(openalex_id):
        return redirect(award_location(openalex_id))
    elif is_work_openalex_id(openalex_id):
        return redirect(url_for("ids.works_id_get", id=openalex_id, **request.args))
    elif is_author_openalex_id(openalex_id):
        return redirect(url_for("ids.authors_id_get", id=openalex_id, **request.args))
    elif is_institution_openalex_id(openalex_id):
        return redirect(
            url_for("ids.institutions_id_get", id=openalex_id, **request.args)
        )
    elif is_concept_openalex_id(openalex_id):
        return redirect(url_for("ids.concepts_id_get", id=openalex_id, **request.args))
    elif is_funder_openalex_id(openalex_id):
        return redirect(url_for("ids.funders_id_get", id=openalex_id, **request.args))
    elif is_publisher_openalex_id(openalex_id):
        return redirect(
            url_for("ids.publishers_id_get", id=openalex_id, **request.args)
        )
    elif is_source_openalex_id(openalex_id):
        return redirect(url_for("ids.sources_id_get", id=openalex_id, **request.args))
    elif is_topic_openalex_id(openalex_id):
        return redirect(url_for("ids.topics_id_get", id=openalex_id, **request.args))
    return {"message": "OpenAlex ID format not recognized"}, 404
