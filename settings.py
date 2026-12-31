import os

CACHE_TYPE = "RedisCache"
CACHE_DEFAULT_TIMEOUT = 300
CACHE_REDIS_URL = os.environ.get("REDISCLOUD_URL")
DATABRICKS_HOST = os.environ.get("DATABRICKS_HOST")
DATABRICKS_OAUTH_CLIENT_ID = os.environ.get("DATABRICKS_OAUTH_CLIENT_ID")
DATABRICKS_OAUTH_SECRET = os.environ.get("DATABRICKS_OAUTH_SECRET")
DATABRICKS_OAUTH_TOKEN_URL = os.environ.get("DATABRICKS_OAUTH_TOKEN_URL")
DEFAULT_DATA_VERSION = '2'
ENV = os.environ.get("FLASK_ENV", "production")
ES_URL_WALDEN = os.environ.get("ES_URL_WALDEN", "http://elastic:testpass@127.0.0.1:9200")
ES_VECTOR_SEARCH_URL = os.environ.get("ES_VECTOR_SEARCH_URL")
# API key for a vector cluster that signs in with one (Serverless, oxjob #2746). Empty = the URL's own credentials. Set
# it in the same `heroku config:set` as the URL it belongs to; to go back, set the old URL and an empty key in one call.
ES_VECTOR_SEARCH_API_KEY = os.environ.get("ES_VECTOR_SEARCH_API_KEY", "")
DEBUG = ENV == "development"
JSON_SORT_KEYS = False
SECRET_KEY = os.environ.get("SECRET_KEY")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
OPEN_ALEX_API_KEY = os.environ.get("OPEN_ALEX_API_KEY")
USERS_API_URL = os.environ.get("USERS_API_URL")
# Shared secret that exempts the collection resolver's server-to-server reads from
# users-api's per-IP read limit (oxjob #646). Grants no access; see collection_resolver.
COLLECTION_RESOLVER_KEY = os.environ.get("COLLECTION_RESOLVER_KEY")
# Secret the api.openalex.org proxy sends in X-OpenAlex-Origin-Key, and whether a request
# without it is only logged or refused (oxjob #1782; core/origin_key.py). Set on both apps.
ORIGIN_SHARED_SECRET = os.environ.get("ORIGIN_SHARED_SECRET")
ORIGIN_KEY_MODE = os.environ.get("ORIGIN_KEY_MODE")  # unset = "log"
# "serve" runs requests however long they queued (oxjob #1682; core/stale_requests.py). Set on both apps.
STALE_REQUESTS = os.environ.get("STALE_REQUESTS")
if USERS_API_URL and not COLLECTION_RESOLVER_KEY:
    import logging
    logging.getLogger(__name__).error(
        "COLLECTION_RESOLVER_KEY is unset: users-api will rate limit collection "
        "resolves per egress IP (oxjob #646 security review M3)"
    )

# indexes
# Moving to a new authors index: users-api's instant_fixes_worker.py writes people's profile fixes into this one (oxjob #4379).
# Change its INSTANT_FIXES_AUTHORS_INDEX in the same hour, or the fixes go on landing in the old index.
AUTHORS_INDEX_WALDEN = "authors-v23"  # oxjob #3166: rebuilt beside v22 with x_concepts in the documented shape (v22: #1565, v21: #1617)
AUTHORS_INDEX_LEGACY = "authors-v23"
AUTHORS_INDEX_OLD = "authors-v10"
AUTHOR_TYPES_INDEX = "author-types-v1"  # oxjob #2437: human, organization, software-agent; walden builds it
AWARDS_INDEX = "awards-v4"
CONCEPTS_INDEX = "concepts-v9"
CLINICAL_TRIALS_INDEX = "clinical-trials"  # alias: the scratch index, then clinical-trials-v1, swapped in ES (oxjob #3262)
# Clinical trials stay hidden until launch (oxjob #3262): unless this is "1", /clinical-trials and its vocabularies answer
# only admin API keys and 404 for everyone else, and trials are left out of /properties, the config lists and the OQO.
# Two Heroku apps run this code, openalex-elastic-api and openalex-search-api (every search): set it on BOTH. The gate
# scripts and tests/conftest.py default it to "1", so docs/properties-snapshot.json is the launched catalog.
CLINICAL_TRIALS_PUBLIC = os.environ.get("CLINICAL_TRIALS_PUBLIC", "") == "1"
# The works side of clinical trials (`clinical_trials`, `cited_by_clinical_trial_count`) has its own gate (oxjob #3262,
# Launch B; core.release_gate): unset, works answer as before trials existed, whatever ES holds. "1" serves them.
CLINICAL_TRIALS_WORKS_PUBLIC = os.environ.get("CLINICAL_TRIALS_WORKS_PUBLIC", "") == "1"
# The build steps that have run over every trial (fields.json `fills`): only their fields are served, each on every
# record, so "not processed yet" never shows (SCHEMA § 3.11). Add classifiers or later as each
# one finishes; classifiers opens the topic, keyword and SDG filters too (oxjob #4249).
CLINICAL_TRIALS_FILLED_STEPS = frozenset(
    s.strip() for s in os.environ.get("CLINICAL_TRIALS_FILLED_STEPS", "day-one,build,matching,links").split(",") if s.strip())
CONTINENTS_INDEX = "continents-v1"
CONTRIBUTOR_ROLES_INDEX = "contributor-roles-v1"  # oxjob #2075, #2512: the 14 CRediT roles plus editor and translator; walden builds it
COUNTRIES_INDEX = "countries-v2"
DOMAINS_INDEX = "domains-v2"
FIELDS_INDEX = "fields-v2"
FUNDERS_INDEX = "funders-v3"
INDEXES_INDEX = "indexes-v1"
INSTITUTION_TYPES_INDEX = "institution-types-v1"
INSTITUTIONS_INDEX = "institutions"  # alias -> institutions-v9: names folded, "Universite de Montreal" finds it (oxjob #1882)
KEYWORDS_INDEX = "keywords-v1"
LANGUAGES_INDEX = "languages-v3"
LINK_TYPES_INDEX = "link-types-v1"  # oxjob #2481: /link-types, the new name of /relationships; walden builds it
LICENSES_INDEX = "licenses-v1"
LOCATIONS_INDEX = "locations"  # alias -> locations-v4 (oxjob #2040)
OA_STATUSES_INDEX = "oa-statuses-v1"
PUBLISHERS_INDEX = "publishers-v6"
SDGS_INDEX = "sdgs-v2"
SOURCES_INDEX = "sources"  # alias -> sources-v4: names folded (oxjob #1882)
SOURCE_LISTS_INDEX = "source-lists-v1"
SOURCE_TYPES_INDEX = "source-types-v3"
STUDY_DESIGNS_INDEX = "study-designs-v1"
SUBFIELDS_INDEX = "subfields-v2"
TOPICS_INDEX = "topics-v5"  # v5: keywords are keyword objects + legacy_keywords (oxjob #1307)
WORK_TYPES_INDEX = "work-types-v1"
# oxjob #2065: the kinds of parent-child link between works (/relationships); walden builds it
WORK_RELATIONSHIPS_INDEX = "work-relationships-v1"
LINKS_INDEX = "links"  # alias of links-v1; walden notebooks/elastic/sync_links (oxjob #1490)
WORKS_INDEX = "works"  # alias; rebuilds swap the concrete index in Elasticsearch, never here (oxjob #1456)
# Alias, not an index (oxjob #1433 Fix 4): it points at works-vectors-v2 (int8_hnsw) on the old vector deployment and
# at works-vectors-v3 (bbq_disk) on the new one, so moving ES_VECTOR_SEARCH_URL is the whole switch.
WORKS_VECTOR_INDEX = "works-vectors"
# Semantic search kNN tuning for works-vectors-v3 (bbq_disk), oxjob #1433 Fix 4. Unset (0) = today's behavior, right for
# v2 (int8_hnsw); all three are set in Heroku config together with the ES_VECTOR_SEARCH_URL switch, never ahead of it
# (num_candidates 1,000 on v2 took 6.5 s p50).
# num_candidates: on bbq_disk it sets how much of the index each query visits; 300 lifts recall@50 from 0.80 to 0.86 on
# real queries (p95 1.2 s). 0 keeps max(2k, 75).
VECTOR_NUM_CANDIDATES = int(os.environ.get("VECTOR_NUM_CANDIDATES", "0"))
# Pre-filter kNN (id filters, and the fallback after the post-filter pools): a filter matching at most this many works
# is scored exactly (script_score) instead of by kNN, and larger ones visit this percentage of each shard's vectors.
VECTOR_EXACT_MAX_MATCHES = int(os.environ.get("VECTOR_EXACT_MAX_MATCHES", "0"))
VECTOR_PREFILTER_VISIT_PERCENTAGE = float(os.environ.get("VECTOR_PREFILTER_VISIT_PERCENTAGE", "0"))
USE_VECTOR_INDEX = os.environ.get("USE_VECTOR_INDEX", "false").lower() == "true"
SEMANTIC_TEXT_BOOST = os.environ.get("SEMANTIC_TEXT_BOOST", "true").lower() == "true"

# Citation rescoring parameters for semantic search.
# See core/vector_index.py hydrate_results() for how these are used.
CITATION_PIVOT = int(os.environ.get("CITATION_PIVOT", "100"))
CITATION_MAX_BOOST = float(os.environ.get("CITATION_MAX_BOOST", "0.5"))
CITATION_KNN_FLOOR = float(os.environ.get("CITATION_KNN_FLOOR", "0.5"))
# Works keyword search citation boost (oxjob #1521): "sat" = 1 + CITATION_MAX_BOOST * c / (c + CITATION_PIVOT),
# "sqrt" = the old 1 + sqrt(c). Set CITATION_SCALING=sqrt to revert in a minute.
CITATION_SCALING = os.environ.get("CITATION_SCALING", "sat").lower()
# How a plain works search is written (oxjob #4131): "today" = 4-6 same-field clauses ORed with the cross-field one;
# "lean" = the cross-field clause alone, title and abstract matches only as optional score boosts. A cursor walk keeps
# the query it started with (core/search_variants.py), so either setting is safe to change at any time.
WORKS_SEARCH_SHAPE = os.environ.get("WORKS_SEARCH_SHAPE", "today").lower()
# A Boolean or quoted works search with a second spelling (US / U.S., CO2 / CO 2, a curly apostrophe; oxjob #4131):
# "copies" = the whole query again in the other spelling; "folded" = each word beside its other spelling, in one query.
WORKS_SEARCH_SPELLINGS = os.environ.get("WORKS_SEARCH_SPELLINGS", "copies").lower()
# "elided" = a stemmed works search filtered to French, Italian or Catalan also finds a word behind its elided article
# (`éducation` in "l'éducation", oxjob #3960; core/elided_articles.py). Goes away with the works-v45 index.
WORKS_ELIDED_ARTICLES = os.environ.get("WORKS_ELIDED_ARTICLES", "off").lower()
# A works list request with ?select= asks Elasticsearch only for the _source fields those names read (oxjob #4131;
# works/schemas.py source_fields), instead of nearly the whole record. Off = the request as before.
WORKS_SELECT_SOURCE = os.environ.get("WORKS_SELECT_SOURCE", "false").lower() in ("1", "true")
# Top-level search= / default.search also match keywords (title + abstract + fulltext + keywords, oxjob #1521).
SEARCH_KEYWORDS = os.environ.get("SEARCH_KEYWORDS", "true").lower() == "true"
# rerank=true (oxjob #1521): Jev reorders the top RERANK_WINDOW results of a relevance-sorted works search.
RERANK_ENABLED = os.environ.get("RERANK_ENABLED", "true").lower() == "true"
RERANK_WINDOW = 100
RERANK_TIMEOUT_S = float(os.environ.get("RERANK_TIMEOUT_S", "0.6"))
RERANK_CACHE_SECONDS = 24 * 3600
# A reranked page fetches its records by ID alone, with the relevance scores of the search that found them, instead of
# running the whole text query a second time (oxjob #4131). Off = the second query as before.
RERANK_FETCH_BY_ID = os.environ.get("RERANK_FETCH_BY_ID", "false").lower() in ("1", "true")

# oxjob #2500 (card C4d4933a67b, decided 14 Dec 2026): a list search an API caller sends by POST / (a query too long for
# a URL, e.g. a systematic-review strategy) gets this many seconds of Elasticsearch time instead of #521's 5. Searches
# from openalex.org's OQL page keep 5. Default 5 = off. Set 10 on BOTH Heroku apps only after the search cluster's
# busiest hour stays under 70% CPU for three days after the step-down (#1642, #1682); set 5 again to turn it off.
POST_LIST_SEARCH_TIMEOUT_S = float(os.environ.get("POST_LIST_SEARCH_TIMEOUT_S", "5"))

# Repeated ES searches served from Redis (oxjob #1682, #2864; core/es_response_cache.py):
# off | shadow | on | switchback (on and shadow in alternating hours: the on-vs-off test).
# Set it on BOTH Heroku apps (openalex-elastic-api and openalex-search-api). It stays off without its own
# ES_RESPONSE_CACHE_URL: never the shared REDISCLOUD_URL, whose plan caps network at 400 GB a month.
ES_RESPONSE_CACHE_URL = os.environ.get("ES_RESPONSE_CACHE_URL")
ES_RESPONSE_CACHE = os.environ.get("ES_RESPONSE_CACHE", "off").lower()
if ES_RESPONSE_CACHE not in ("shadow", "on", "switchback") or not ES_RESPONSE_CACHE_URL:
    ES_RESPONSE_CACHE = "off"
ES_RESPONSE_CACHE_SECONDS = int(os.environ.get("ES_RESPONSE_CACHE_SECONDS", "600"))
ES_RESPONSE_CACHE_MAX_BYTES = int(os.environ.get("ES_RESPONSE_CACHE_MAX_BYTES", "2000000"))  # compressed
ES_RESPONSE_CACHE_VERIFY = float(os.environ.get("ES_RESPONSE_CACHE_VERIFY", "0.005"))  # share of hits checked
JEV_URL = os.environ.get("JEV_URL", "https://api.typesafe.ai/v1/systemone")
JEV_MODEL = os.environ.get("JEV_MODEL", "jev-1.13.0")
TYPESAFE_API_KEY = os.environ.get("TYPESAFE_API_KEY")
GROUPBY_VALUES_INDEX = "groupby_values"
RAW_AFFILIATION_STRINGS_INDEX = "raw-affiliation-strings-v3"

DO_NOT_GROUP_BY = [
    "biblio.first_page",
    "biblio.last_page",
    "cited_by",
    "cited_by_clinical_trial",
    "display_name",
    "doi",
    "ids.mag",
    "ids.pmid",
    "ids.pmcid",
    "ids.arxiv",
    "ids.isbn",
    "mag",
    "pmid",
    "pmcid",
    "isbn",
    "arxiv",
    "related_to",
]

EXTERNAL_ID_FIELDS = [
    "has_doi",
    "has_issn",
    "has_orcid",
    "has_pmid",
    "has_pmcid",
    "has_arxiv",
    "has_orcid",
    "has_ror",
    "has_wikidata",
    "primary_location.source.has_issn",
    # an exists test like the one above; a term on "true" matched no work (oxjob #1859)
    "locations.source.has_issn",
]

CONTINENT_PARAMS = {
    "africa": "Q15",
    "antarctica": "Q51",
    "asia": "Q48",
    "europe": "Q46",
    "north_america": "Q49",
    "oceania": "Q55643",
    "south_america": "Q18",
}


CONTINENT_NAMES = [
    {"display_name": "Africa", "id": "Q15", "param": "africa"},
    {"display_name": "Antarctica", "id": "Q51", "param": "antarctica"},
    {"display_name": "Asia", "id": "Q48", "param": "asia"},
    {"display_name": "Europe", "id": "Q46", "param": "europe"},
    {"display_name": "North America", "id": "Q49", "param": "north_america"},
    {"display_name": "Oceania", "id": "Q55643", "param": "oceania"},
    {"display_name": "South America", "id": "Q18", "param": "south_america"},
]

VERSIONS = ["null", "acceptedVersion", "submittedVersion", "publishedVersion"]

MAX_IDS_IN_FILTER = 100

# Snapshots
SNAPSHOTS_READER_ROLE_ARN = os.environ.get("SNAPSHOTS_READER_ROLE_ARN")
SNAPSHOTS_CREDENTIALS_ENABLED = (
    os.environ.get("SNAPSHOTS_CREDENTIALS_ENABLED", "False").lower() == "true"
)
SNAPSHOTS_SESSION_DURATION_SECONDS = int(
    os.environ.get("SNAPSHOTS_SESSION_DURATION_SECONDS", "43200")
)

# Query-time join filters (oxjob #1526, core/join_resolver.py): the most related-entity ids one
# filter value may resolve to (all 260K sources fit), and how long a resolved id list is cached.
MAX_JOIN_IDS = 300000
JOIN_CACHE_SECONDS = 6 * 3600
JOIN_CACHE_MAX_IDS = 60000
