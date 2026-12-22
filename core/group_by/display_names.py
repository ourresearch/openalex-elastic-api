import pycountry
from elasticsearch_dsl import Search, Q
from iso4217 import Currency

from core.utils import get_index_name_by_id, normalize_openalex_id
from settings import (
    CLINICAL_TRIALS_INDEX,
    DOMAINS_INDEX,
    FIELDS_INDEX,
    KEYWORDS_INDEX,
    LICENSES_INDEX,
    SOURCES_INDEX,
    SUBFIELDS_INDEX
)


"""
Code to alter display names for group by fields.
"""


# Static mapping of SDG IDs to display names
# These 17 SDGs are permanent and never change
SDG_DISPLAY_NAMES = {
    "https://openalex.org/sdgs/1": "No poverty",
    "https://openalex.org/sdgs/2": "Zero hunger",
    "https://openalex.org/sdgs/3": "Good health and well-being",
    "https://openalex.org/sdgs/4": "Quality education",
    "https://openalex.org/sdgs/5": "Gender equality",
    "https://openalex.org/sdgs/6": "Clean water and sanitation",
    "https://openalex.org/sdgs/7": "Affordable and clean energy",
    "https://openalex.org/sdgs/8": "Decent work and economic growth",
    "https://openalex.org/sdgs/9": "Industry, innovation and infrastructure",
    "https://openalex.org/sdgs/10": "Reduced inequalities",
    "https://openalex.org/sdgs/11": "Sustainable cities and communities",
    "https://openalex.org/sdgs/12": "Responsible consumption and production",
    "https://openalex.org/sdgs/13": "Climate action",
    "https://openalex.org/sdgs/14": "Life below water",
    "https://openalex.org/sdgs/15": "Life on land",
    "https://openalex.org/sdgs/16": "Peace, justice, and strong institutions",
    "https://openalex.org/sdgs/17": "Partnerships for the goals",
    # Also support metadata.un.org URLs which appear in v2
    "https://metadata.un.org/sdg/1": "No poverty",
    "https://metadata.un.org/sdg/2": "Zero hunger",
    "https://metadata.un.org/sdg/3": "Good health and well-being",
    "https://metadata.un.org/sdg/4": "Quality education",
    "https://metadata.un.org/sdg/5": "Gender equality",
    "https://metadata.un.org/sdg/6": "Clean water and sanitation",
    "https://metadata.un.org/sdg/7": "Affordable and clean energy",
    "https://metadata.un.org/sdg/8": "Decent work and economic growth",
    "https://metadata.un.org/sdg/9": "Industry, innovation and infrastructure",
    "https://metadata.un.org/sdg/10": "Reduced inequalities",
    "https://metadata.un.org/sdg/11": "Sustainable cities and communities",
    "https://metadata.un.org/sdg/12": "Responsible consumption and production",
    "https://metadata.un.org/sdg/13": "Climate action",
    "https://metadata.un.org/sdg/14": "Life below water",
    "https://metadata.un.org/sdg/15": "Life on land",
    "https://metadata.un.org/sdg/16": "Peace, justice, and strong institutions",
    "https://metadata.un.org/sdg/17": "Partnerships for the goals",
}


def get_id_display_names(ids, connection='default'):
    """Takes a list of ids and returns a dict with id[display_name]"""
    if not ids or (ids[0] == "unknown" and len(ids) == 1):
        return None

    if ids[0] == "unknown" and len(ids) > 1:
        index_name = get_index_name_by_id(ids[1], connection=connection)
    else:
        index_name = get_index_name_by_id(ids[0], connection=connection)
    s = Search(index=index_name, using=connection)
    s = s.extra(size=500)
    s = s.source(["id", "display_name"])

    results = {}
    or_queries = []
    for openalex_id in ids:
        or_queries.append(Q("term", id=openalex_id))
    combined_or_query = Q("bool", should=or_queries, minimum_should_match=1)
    s = s.query(combined_or_query)
    response = s.execute()

    for item in response:
        results[item.id] = item.display_name
    return results


def get_display_names_clinical_trials(ids, connection='default'):
    """Names of the trials a works group_by on clinical_trials.id lists (oxjob #3262): R ids, which the shared ID
    pattern doesn't read, from the clinical-trials index. A key with no trial (unknown) keeps no name."""
    ids = [i for i in ids or () if i and i != "unknown"]
    if not ids:
        return {}
    s = Search(index=CLINICAL_TRIALS_INDEX, using="walden").filter("terms", id=ids)   # trials live on walden only
    s = s.source(["id", "display_name"]).extra(size=len(ids))
    return {hit.id: getattr(hit, "display_name", None) for hit in s.execute()}


def get_display_names_trial_mesh(ids, connection='default'):
    """MeSH descriptor names for a trials group_by on mesh.descriptor_ui or conditions_mesh.descriptor_ui: the index
    stores each descriptor's ui beside its name, so one trial holding the ui names it (#3860: the groups showed
    D001943 as their own name). One terms agg, one hit per ui."""
    ids = [i for i in ids or () if i and i != "unknown"]
    if not ids:
        return {}
    s = Search(index=CLINICAL_TRIALS_INDEX, using="walden").filter("terms", **{"mesh.descriptor_ui": ids}).extra(size=0)
    s.aggs.bucket("ui", "terms", field="mesh.descriptor_ui", include=ids, size=len(ids)).metric(
        "hit", "top_hits", size=1, _source=["mesh.descriptor_ui", "mesh.descriptor_name"])
    names = {}
    for bucket in s.execute().aggregations.ui.to_dict()["buckets"]:
        for hit in bucket["hit"]["hits"]["hits"]:
            for m in hit["_source"].get("mesh") or []:
                if m.get("descriptor_ui") == bucket["key"] and m.get("descriptor_name"):
                    names[bucket["key"]] = m["descriptor_name"]
    return names


def get_display_names_repositories(ids, connection='default'):
    """Names of the ids whose source is a repository; every other id (a journal,
    an ebook platform, an aggregator, a source no longer in the index) is left
    out, so the `repository` group_by can drop it (oxjob #106, ZD 1148)."""
    ids = [openalex_id for openalex_id in ids if openalex_id and openalex_id != "unknown"]
    if not ids:
        return {}
    s = Search(index=SOURCES_INDEX, using=connection)
    s = s.extra(size=len(ids))
    s = s.source(["id", "display_name"])
    s = s.filter("terms", id=ids).filter("term", type="repository")
    response = s.execute()
    return {item.id: item.display_name for item in response}


def get_display_names_host_organization(ids, connection='default'):
    """Host organization is a special case because it can be an institution or a publisher."""
    institution_ids = []
    publisher_ids = []
    for openalex_id in ids:
        clean_id = normalize_openalex_id(openalex_id)
        if clean_id and clean_id.startswith("I"):
            institution_ids.append(openalex_id)
        elif clean_id and clean_id.startswith("P"):
            publisher_ids.append(openalex_id)
    institution_names = get_id_display_names(institution_ids, connection)
    publisher_names = get_id_display_names(publisher_ids, connection)

    # merge the two dictionaries
    results = {}
    if institution_names:
        results.update(institution_names)
    if publisher_names:
        results.update(publisher_names)
    return results


def get_display_names_sdgs(ids, connection='default'):
    """
    Returns display names for SDG IDs using the in-memory cache/static mapping.
    No index queries needed since there are only 17 SDGs that never change.
    Multiple queries to works index would be needed if we used the SDG IDs in the works index.
    """
    results = {}
    for sdg_id in ids:
        if sdg_id in SDG_DISPLAY_NAMES:
            results[sdg_id] = SDG_DISPLAY_NAMES[sdg_id]
    return results


def _closed_vocab_display_names(entity_type, ids):
    """Display names for full-URL ids of a closed vocabulary, read from its
    config/<entity_type>.yaml `values`. No index query: the vocabulary is fixed and
    `get_id_display_names` can't route a slug id (it would raise "not a valid
    OpenAlex ID")."""
    from core.entities import get_entity_type

    ent = get_entity_type(entity_type)
    names = {
        f"https://openalex.org/{row['id']}": row["display_name"]
        for row in (ent.values if ent and ent.values else [])
    }
    return {i: names[i] for i in ids if i in names}


def get_display_names_study_designs(ids, connection='default'):
    """Study-design ids, named from config/study-designs.yaml (oxjob #1312)."""
    return _closed_vocab_display_names("study-designs", ids)


def get_display_names_contributor_roles(ids, connection='default'):
    """Contributor-role ids, named from config/contributor-roles.yaml (oxjob #2075)."""
    return _closed_vocab_display_names("contributor-roles", ids)


def get_display_names_trial_vocabularies(ids, connection='default'):
    """Trial-status, intervention-type and investigator-role ids (oxjob #3262), named from
    clinical_trials/vocabularies.json; other contributor roles from config/contributor-roles.yaml."""
    from clinical_trials.vocabularies import display_names
    from core.release_gate import trials_visible

    names = display_names(ids)
    if names and not trials_visible():   # asks the gate only when a value is a trial one
        names = {}
    rest = [i for i in ids if i not in names]
    if rest:
        names.update(_closed_vocab_display_names("contributor-roles", rest))
    return names


def get_display_names_keywords_licenses_topics(ids, connection='default'):
    if not ids or (ids[0] == "unknown" and len(ids) == 1):
        return None

    index = f"{FIELDS_INDEX},{SUBFIELDS_INDEX},{DOMAINS_INDEX},{KEYWORDS_INDEX},{LICENSES_INDEX}"
    s = Search(index=index, using=connection)
    s = s.extra(size=500)
    s = s.source(["id", "display_name"])

    results = {}
    or_queries = []
    for integer_id in ids:
        or_queries.append(Q("term", id=integer_id))
    combined_or_query = Q("bool", should=or_queries, minimum_should_match=1)
    s = s.query(combined_or_query)
    response = s.execute()

    for item in response:
        results[item.id] = item.display_name
    return results


def get_relationship_display_name(key, entity_type="relationships"):
    """The name of a parent-child relationship key (`data-series` -> "Data series"), from the
    closed vocabulary in config/relationships.yaml (oxjob #2065), or config/link-types.yaml, its
    new name (oxjob #2481); the key itself if unknown."""
    from core.entities import get_entity_type

    ent = get_entity_type(entity_type)
    for row in (ent.values if ent and ent.values else []):
        if row["id"] == f"{entity_type}/{key}":
            return row["display_name"]
    return key


# group_by key -> the vocabulary its rows are named from
# parent_works.relationship is the old name of parent_works.link_type and reads the same field (oxjob #2481)
LINK_TYPE_GROUP_BYS = {"parent_works.relationship": "link-types", "parent_works.link_type": "link-types",
                       "pull_notice_works.link_type": "link-types"}  # oxjob #2264


def get_key_display_name(b, group_by):
    if b.key == "unknown":
        return "unknown"

    if group_by in LINK_TYPE_GROUP_BYS:
        return get_relationship_display_name(b.key, LINK_TYPE_GROUP_BYS[group_by])
    if group_by == "authorships.author.type":  # oxjob #2437: bare author-types keys (`software-agent`)
        return get_relationship_display_name(b.key, "author-types")
    if group_by == "publication_date_precision":  # oxjob #1709: day, month, year -> Day, Month, Year
        return b.key.capitalize()

    if group_by.endswith("country_code") or group_by.endswith("countries"):
        from core.country_names import get_country_name

        return get_country_name(b.key)

    if group_by == "apc_payment.provenance":
        if b.key == "doaj":
            return "Directory of Open Access Journals (DOAJ) at https://doaj.org"
        if b.key == "openapc":
            return "OpenAPC at https://openapc.net"

    if group_by.endswith("currency"):
        return Currency(b.key).currency_name

    if group_by == "language":
        if b.key.lower() == "zh-cn":
            return "Chinese"
        language = pycountry.languages.get(alpha_2=b.key.lower())
        return language.name if language else None

    # Default case
    return b.key if "key_as_string" not in b else b.key_as_string


def get_display_name_mapping(keys, group_by, connection='default'):
    display_name_functions = {
        "clinical_trials.id": get_display_names_clinical_trials,   # works' trial links (oxjob #3262)
        "mesh.descriptor_ui": get_display_names_trial_mesh,   # trials' MeSH terms (also conditions_mesh.)
        "host_organization": get_display_names_host_organization,
        "host_organization_lineage": get_display_names_host_organization,
        "domain.id": get_display_names_keywords_licenses_topics,
        "subfield.id": get_display_names_keywords_licenses_topics,
        "subfields.id": get_display_names_keywords_licenses_topics,
        "field.id": get_display_names_keywords_licenses_topics,
        "fields.id": get_display_names_keywords_licenses_topics,
        "keywords.id": get_display_names_keywords_licenses_topics,
        "sustainable_development_goals.id": get_display_names_sdgs,
        "study_designs.id": get_display_names_study_designs,
        # the clinical-trials vocabularies (oxjob #3262); contributor roles: the trial roles, then the rest
        "status.id": get_display_names_trial_vocabularies,
        "interventions.type.id": get_display_names_trial_vocabularies,
        "contributor_roles.id": get_display_names_trial_vocabularies,
        "license": get_display_names_keywords_licenses_topics,
        "license_id": get_display_names_keywords_licenses_topics,
    }

    if group_by == "repository":
        return get_display_names_repositories(keys, connection)

    for key, func in display_name_functions.items():
        if group_by.endswith(key):
            return func(keys, connection)

    return get_id_display_names(keys, connection)


def requires_display_name_conversion(group_by):
    endings = (
        ".id",
        "host_organization",
        "repository",
        "journal",
        # an institution's or publisher's IDs, whatever the list: without it the group_by shows the raw
        # https://openalex.org/I... URL as the name (oxjobs #256, #3262)
        "lineage",
        "ids",
        "license",
        "license_id",
        "mesh.descriptor_ui",   # trials: D001943 -> Breast Neoplasms
    )
    return group_by.endswith(endings)
