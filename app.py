import json
import re
import time

import sentry_sdk
from elasticsearch.exceptions import BadRequestError as ESBadRequestError
from elasticsearch.exceptions import ConnectionTimeout as ESConnectionTimeout
from elasticsearch_dsl import connections
from flask import Flask, jsonify, request
from werkzeug.exceptions import HTTPException, NotFound

import awards
import clinical_trials.views
import clinical_trials.vocabularies
import authors
import author_types
import autocomplete
import concepts
import continents
import contributor_roles
import countries
import counts
import domains
import fields
import funder_search
import funders
import ids
import indexes
import institution_types
import institutions
import keywords
import languages
import licenses
import link_types
import links
import locations
import meta
import oa_statuses
import publishers
import relationships
import query_translation
import query_translation.editor_views  # #357 OQL editor support (separate blueprint)
import query_translation.spec_views  # #361 OQL/OQO spec-artifact serving (separate blueprint)
import raw_affiliation_strings
import settings
import sdgs
import snapshots
import sources
import source_lists
import source_types
import study_designs
import subfields
import suggest
import topics
import works
import work_types
from core import release_gate, rerank
from core.collection_resolver import CollectionUrlIdsInQuery
from core.exceptions import APIError, APIQueryParamsError, QueryTimeoutError
from core.origin_key import init_origin_key_check
from core.stale_requests import init_stale_request_check
from core.user_query_errors import user_query_error_message
from extensions import cache
from sentry_setup import init_sentry


def create_app(config_object="settings"):
    app = Flask(__name__)
    app.config.from_object(config_object)

    # oxjob #1682: first, so a request that queued too long to answer in time costs nothing more.
    init_stale_request_check(app)
    # oxjob #1782: note (later refuse) requests that skip the api.openalex.org proxy.
    init_origin_key_check(app)
    # oxjob #3262: clinical trials answer only admin keys until launch, and those answers are never cached
    release_gate.register(app)
    register_blueprints(app)
    register_extensions(app)
    register_errorhandlers(app)
    app.wsgi_app = CollectionUrlIdsInQuery(app.wsgi_app)

    @app.after_request
    def add_cors_headers(response):
        response.headers['Access-Control-Allow-Origin'] = '*'
        response.headers['Access-Control-Allow-Methods'] = 'POST, GET, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = '*'
        return response

    app.after_request(inject_cost_usd)

    return app


def inject_cost_usd(response):
    # A query priced from its plan (oxjob #1530) carries its own cost; the
    # proxy's up-front charge (X-Cost-USD) doesn't apply to it.
    if response.headers.get("X-Credits-Cost") is not None:
        return response
    cost_header = response.headers.get("X-Cost-USD") or request.headers.get("X-Cost-USD")
    if (
        cost_header is not None
        and response.content_type
        and "application/json" in response.content_type
    ):
        try:
            data = response.get_json(silent=True)
            if data and isinstance(data, dict) and "meta" in data:
                cost_usd = float(cost_header)
                # A rerank surcharge on a page that wasn't reranked comes back (oxjob #2034): priced here, settled
                # by the proxy from X-Credits-Cost, as on the OQL door.
                credits = rerank.price_without_surcharge(
                    cost_header, request.headers.get(rerank.SURCHARGE_HEADER), data["meta"])
                if credits is not None:
                    response.headers["X-Credits-Cost"] = str(credits)
                    cost_usd = round(credits / rerank.CREDITS_PER_USD, 6)
                data["meta"]["cost_usd"] = cost_usd
                response.data = json.dumps(data, sort_keys=False)
        except (ValueError, TypeError):
            pass
    return response


def register_blueprints(app):
    """Register Flask blueprints."""
    app.register_blueprint(awards.views.blueprint)
    app.register_blueprint(clinical_trials.views.blueprint)
    app.register_blueprint(clinical_trials.vocabularies.blueprint)
    app.register_blueprint(authors.views.blueprint)
    app.register_blueprint(author_types.views.blueprint)
    app.register_blueprint(autocomplete.views.blueprint)
    app.register_blueprint(concepts.views.blueprint)
    app.register_blueprint(continents.views.blueprint)
    app.register_blueprint(contributor_roles.views.blueprint)
    app.register_blueprint(countries.views.blueprint)
    app.register_blueprint(counts.views.blueprint)
    app.register_blueprint(domains.views.blueprint)
    app.register_blueprint(fields.views.blueprint)
    app.register_blueprint(funder_search.views.blueprint)
    app.register_blueprint(funders.views.blueprint)
    app.register_blueprint(ids.views.blueprint)
    app.register_blueprint(indexes.views.blueprint)
    app.register_blueprint(institution_types.views.blueprint)
    app.register_blueprint(institutions.views.blueprint)
    app.register_blueprint(keywords.views.blueprint)
    app.register_blueprint(languages.views.blueprint)
    app.register_blueprint(licenses.views.blueprint)
    app.register_blueprint(link_types.views.blueprint)
    app.register_blueprint(links.views.blueprint)
    app.register_blueprint(locations.views.blueprint)
    app.register_blueprint(meta.views.blueprint)
    app.register_blueprint(oa_statuses.views.blueprint)
    app.register_blueprint(publishers.views.blueprint)
    app.register_blueprint(query_translation.views.blueprint)
    app.register_blueprint(query_translation.editor_views.blueprint)  # #357 OQL editor support
    app.register_blueprint(query_translation.spec_views.blueprint)  # #361 OQL/OQO spec artifacts
    app.register_blueprint(raw_affiliation_strings.views.blueprint)
    app.register_blueprint(sdgs.views.blueprint)
    app.register_blueprint(snapshots.views.blueprint)
    app.register_blueprint(relationships.views.blueprint)
    app.register_blueprint(sources.views.blueprint)
    app.register_blueprint(source_lists.views.blueprint)
    app.register_blueprint(source_types.views.blueprint)
    app.register_blueprint(study_designs.views.blueprint)
    app.register_blueprint(subfields.views.blueprint)
    app.register_blueprint(suggest.views.blueprint)
    app.register_blueprint(topics.views.blueprint)
    app.register_blueprint(works.views.blueprint)
    app.register_blueprint(work_types.views.blueprint)
    return None


def register_extensions(app):
    init_sentry()  # oxjob #1685: per-app DSN, environment/release/server_name, user errors filtered
    # oxjob #521: ES client timeout 15s -> 7s. The query timeout is a soft 5s
    # (returns partial), so a 15s client wait just pins a Heroku worker on doomed
    # queries long after the proxy (9s) gave up, exhausting workers -> H12s. 7s lets
    # the worker return cleanly just after the 5s query budget.
    # oxjob #1433: vector 15s -> 7s, for the same reason. The proxy gives up at 9s, so a slower semantic search can
    # never reach its caller, and while the vector cluster was overloaded (13 and 15 Oct) every search ran on to the
    # 12s gunicorn kill, keeping the cluster busy with searches nobody was waiting for. Closing the connection at 7s
    # lets Elasticsearch cancel the search; vector_index.py turns the timeout into a 503 the proxy's ladder counts.
    # oxjob #1682: http_compress asks ES for gzip. Elastic Cloud bills every response byte
    # as data out (~16 TB/day, 99% of it search responses to this app); gzip cuts it ~6x.
    # Measured from a dyno: 25-result pages unchanged, 100-200-result pages +~20 ms.
    # oxjob #1930: 24 connections a worker (the client's default 10 blocks past them). A set's reference lists are
    # read shard by shard, 24 single-shard requests in flight (KU's 29,137 works since 2020: 1.7-2.7 s; 4.2 s with
    # 10). A gunicorn worker serves one request at a time, so the pool only opens what that request uses.
    # oxjob #2016: request bodies gzipped at level 1, not 9 (core/es_node.py): a set's 659K ids cost ~0.8 s of CPU a
    # request at 9, ~0.05 s at 1; responses come gzipped as before.
    from core.es_node import FastGzipNode, api_key_kwargs
    connections.create_connection('default', hosts=[settings.ES_URL_WALDEN], timeout=7, http_compress=True,
                                  connections_per_node=24, node_class=FastGzipNode)
    connections.create_connection('walden', hosts=[settings.ES_URL_WALDEN], timeout=7, http_compress=True,
                                  connections_per_node=24, node_class=FastGzipNode)
    if settings.ES_VECTOR_SEARCH_URL:
        # oxjob #2746: the Serverless vector project signs in with an API key instead of URL credentials.
        connections.create_connection('vector', hosts=[settings.ES_VECTOR_SEARCH_URL], timeout=7, http_compress=True,
                                      node_class=FastGzipNode,
                                      **api_key_kwargs(settings.ES_VECTOR_SEARCH_URL, settings.ES_VECTOR_SEARCH_API_KEY))
    cache.init_app(app)


def register_errorhandlers(app):
    """Register error handlers."""

    def handle_exception(err):
        """Return custom JSON when APIError or its children are raised"""
        response = {"error": err.description, "message": ""}
        if len(err.args) > 0:
            response["message"] = err.args[0]
        # Machine-readable code where an error defines one (e.g. a collection the
        # caller can't read, oxjob #646). Additive: older errors carry none.
        if getattr(err, "error_code", None):
            response["code"] = err.error_code
        # Add some logging so that we can monitor different types of errors
        app.logger.error("{}: {}".format(err.description, response["message"]))
        headers = {}
        # 503s get a Retry-After hint so polite clients back off rather than
        # hammering during a users-api blip (security review M5).
        if err.code == 503:
            headers["Retry-After"] = "30"
        return jsonify(response), err.code, headers

    app.errorhandler(APIError)(handle_exception)

    def handle_es_timeout(err):
        """Elasticsearch didn't answer within the client timeout (7 s). Still sent to
        Sentry, where these timeouts are a health signal (a handled error isn't)."""
        sentry_sdk.capture_exception(err)  # a no-op when Sentry isn't set up
        return handle_exception(QueryTimeoutError(
            "This query took too long and was stopped before it finished. Narrow it "
            "(a shorter year range, a smaller institution or topic, fewer group_by "
            "fields) and try again."
        ))

    app.errorhandler(ESConnectionTimeout)(handle_es_timeout)

    def handle_es_bad_request(err):
        """Elasticsearch rejected the request. When it rejected the user's own search
        text, answer a JSON 400 that says what to fix (core/user_query_errors.py).
        Anything else is our bug: re-raised, so it stays a 500 and reaches Sentry."""
        message = user_query_error_message(err)
        if message is None:
            raise err
        app.logger.warning("search text rejected by Elasticsearch: %s", str(err)[:500])
        return handle_exception(APIQueryParamsError(message))

    app.errorhandler(ESBadRequestError)(handle_es_bad_request)

    def handle_http_exception(err):
        """Werkzeug's own errors (every `abort(404)` / `abort(503)`, most in ids/views.py;
        a 405, a malformed body) answered as JSON like every other API error, instead of
        Werkzeug's HTML page. The docs promise JSON (help.openalex.org/api/errors:
        `404 "Work W9999999999 not found"`); ZD 5750 asked for it (oxjob #1093)."""
        if err.code is None or err.code < 400 or err.response is not None:
            return err  # redirects, and an abort() that carries its own response
        response = err.get_response()  # keeps the status and headers (Allow on a 405)
        message = err.description
        if err.code == 404 and message == NotFound.description:
            message = not_found_message(request.path)
        response.data = json.dumps({"error": err.name, "message": message})
        response.content_type = "application/json"
        if err.code == 503:
            response.headers.setdefault("Retry-After", "30")
        return response

    app.errorhandler(HTTPException)(handle_http_exception)


# Record type named in a 404 message, by the path's first part (aliases included).
NOT_FOUND_NAMES = {
    "works": "Work", "authors": "Author", "people": "Author", "sources": "Source", "journals": "Source",
    "institutions": "Institution", "topics": "Topic", "keywords": "Keyword", "concepts": "Concept",
    "publishers": "Publisher", "funders": "Funder", "awards": "Award", "domains": "Domain",
    "fields": "Field", "subfields": "Subfield", "sdgs": "SDG", "countries": "Country",
    "continents": "Continent", "languages": "Language", "licenses": "License",
    "institution-types": "Institution type", "source-types": "Source type", "work-types": "Work type",
    "types": "Work type", "locations": "Location", "oa-statuses": "OA status",
    "study-designs": "Study design", "source-lists": "Source list", "indexes": "Index",
    "contributor-roles": "Contributor role", "link-types": "Link type", "author-types": "Author type",
    "clinical-trials": "Clinical trial", "trial-statuses": "Trial status",
    "intervention-types": "Intervention type",
}


def not_found_message(path):
    """'Work W9999999999 not found' for a record lookup (also /entities/x/ and /v2/x/);
    else 'Nothing found at <path>'."""
    m = re.match(r"^/(?:entities/|v2/)?([a-z-]+)/(.+)$", path)
    if m and m.group(1) in NOT_FOUND_NAMES and not release_gate.hidden_name(m.group(1)):
        return "{} {} not found".format(NOT_FOUND_NAMES[m.group(1)], m.group(2)[:300])
    return "Nothing found at {}".format(path[:300])


if __name__ == '__main__':
    app = create_app()
    app.run()