from collections import OrderedDict

from elasticsearch_dsl import Q

import settings
from autocomplete.shared import author_initials_query, is_year_query, name_prefix_query
from core.author_names import author_name_spellings
from core.name_search import name_spellings


def get_indices(data_version='1'):
    entities_to_indeces = {
        "author": settings.AUTHORS_INDEX_LEGACY if data_version != '2' else settings.AUTHORS_INDEX_WALDEN,
        "concept": settings.CONCEPTS_INDEX,
        "countries": settings.COUNTRIES_INDEX,
        "institution": settings.INSTITUTIONS_INDEX,
        "funder": settings.FUNDERS_INDEX,
        "keyword": settings.KEYWORDS_INDEX,
        "language": settings.LANGUAGES_INDEX,
        "license": settings.LICENSES_INDEX,
        "publisher": settings.PUBLISHERS_INDEX,
        "sdgs": settings.SDGS_INDEX,
        "source": settings.SOURCES_INDEX,
        "topic": settings.TOPICS_INDEX,
        "work": settings.WORKS_INDEX,
        "work_type": settings.WORK_TYPES_INDEX,
    }
    return entities_to_indeces


def create_filter_result(filter_key, return_value):
    return OrderedDict(
        {
            "id": return_value,
            "display_name": return_value,
            "cited_by_count": 0,
            "entity_type": "filter",
            "external_id": None,
            "filter_key": filter_key,
        }
    )


def get_filter_results(q):
    if not q:
        return []

    filter_results = []

    # special cases
    if is_year_query(q):
        filter_results.append(create_filter_result("publication_year", q))

    # general
    filters = [
        {
            "name": "has_abstract",
            "matches": [
                {"query": "has abstract", "min_len": 5, "value": True},
                {"query": "no abstract", "min_len": 5, "value": False},
            ],
        },
        {
            "name": "has_doi",
            "matches": [
                {"query": "has doi", "min_len": 5, "value": True},
                {"query": "no doi", "min_len": 4, "value": False},
            ],
        },
        {
            "name": "has_fulltext",
            "matches": [
                {"query": "has fulltext", "min_len": 5, "value": True},
                {"query": "no fulltext", "min_len": 4, "value": False},
            ],
        },
        {
            "name": "has_ai_disclosure",  # oxjob #2788
            "matches": [
                {"query": "has ai disclosure", "min_len": 6, "value": True},
                {"query": "no ai disclosure", "min_len": 5, "value": False},
            ],
        },
        {
            "name": "has_orcid",
            "matches": [
                {"query": "has orcid", "min_len": 5, "value": True},
                {"query": "no orcid", "min_len": 4, "value": False},
            ],
        },
        {
            "name": "has_pmid",
            "matches": [
                {"query": "has pmid", "min_len": 5, "value": True},
                {"query": "no pmid", "min_len": 4, "value": False},
            ],
        },
        {
            "name": "has_pmcid",
            "matches": [
                {"query": "has pmcid", "min_len": 5, "value": True},
                {"query": "no pmcid", "min_len": 4, "value": False},
            ],
        },
        {
            "name": "has_arxiv",
            "matches": [
                {"query": "has arxiv", "min_len": 5, "value": True},
                {"query": "no arxiv", "min_len": 4, "value": False},
            ],
        },
        {
            "name": "has_pdf_url",
            "matches": [
                {"query": "has pdf url", "min_len": 5, "value": True},
                {"query": "no pdf url", "min_len": 4, "value": False},
            ],
        },
        {
            "name": "is_paratext",
            "matches": [
                {"query": "paratext", "min_len": 3, "value": True},
                {"query": "not paratext", "min_len": 6, "value": False},
                {"query": "no paratext", "min_len": 5, "value": False},
            ],
        },
        {
            "name": "is_traditional",
            "matches": [
                {"query": "traditional", "min_len": 5, "value": True},
                {"query": "not traditional", "min_len": 7, "value": False},
            ],
        },
        {
            "name": "is_retracted",
            "matches": [
                {"query": "retracted", "min_len": 3, "value": True},
                {"query": "not retracted", "min_len": 5, "value": False},
            ],
        },
        {
            "name": "is_pulled",  # oxjob #2264
            "matches": [
                {"query": "pulled", "min_len": 3, "value": True},
                {"query": "not pulled", "min_len": 5, "value": False},
            ],
        },
        {
            "name": "open_access.is_oa",
            "matches": [
                {"query": "open access", "min_len": 3, "value": True},
                {"query": "closed access", "min_len": 5, "value": False},
                {"query": "not open access", "min_len": 6, "value": False},
            ],
        },
    ]

    # oa statuses
    statuses = [
        "closed",
        "bronze",
        "hybrid",
        "green",
        "gold",
    ]
    for status in statuses:
        if len(q) >= 3 and status.startswith(q.lower()):
            filter_results.append(create_filter_result("oa_status", status))

    for filter in filters:
        for match in filter["matches"]:
            if len(q) >= match["min_len"] and match["query"].startswith(q.lower()):
                filter_results.append(
                    create_filter_result(filter["name"], match["value"])
                )

    return filter_results


def build_full_search_query(q, s, sort):
    name_fields = [
        "display_name", "alternate_titles", "abbreviated_title", "display_name_acronyms", "display_name_alternatives",
    ]
    matches = name_prefix_query(name_fields + ["description"], [q])
    other_spellings = [spelling for spelling in name_spellings(q) if spelling != q]
    if other_spellings:
        # `The University of Ox` finds institutions, sources, publishers and funders named
        # without the article, as their own autocompletes do (oxjob #3430).
        name_indexes = [
            settings.INSTITUTIONS_INDEX, settings.SOURCES_INDEX, settings.PUBLISHERS_INDEX, settings.FUNDERS_INDEX,
        ]
        matches = matches | Q(
            "bool", must=[name_prefix_query(name_fields, other_spellings)], filter=[Q("terms", _index=name_indexes)]
        )
    author_name, other_initials = author_name_spellings(q)
    author_matches = []
    if author_name != " ".join(q.split()):
        author_matches.append(name_prefix_query(["display_name", "display_name_alternatives"], [author_name]))
    if other_initials:
        author_matches.append(author_initials_query(q, other_initials))
    if author_matches:
        # `Montine TJ` finds T. J. Montine, as the authors' own autocomplete does (oxjob #4051).
        matches = matches | Q(
            "bool", should=author_matches, minimum_should_match=1,
            filter=[Q("terms", _index=[settings.AUTHORS_INDEX_LEGACY, settings.AUTHORS_INDEX_WALDEN])],
        )
    s = s.filter(matches)
    # do not show repository
    s = s.exclude("term", type="repository")
    s = s.sort(sort)
    return s
