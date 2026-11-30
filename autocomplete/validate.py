from core.exceptions import APIQueryParamsError


def validate_entity_autocomplete_params(request):
    valid_params = [
        "q",
        "filter",
        "mailto",
        "search",
        "hide_zero",
        "author_hint",
        "data_version",
        "data-version",
        "include_xpac",
        "include-xpac",
        "corpus",
        "include_components",  # oxjob #2724
        "include-components",
        "include_parts",  # its old name, until 1 March 2027
        "include-parts",
        "include_pulled",  # oxjob #2264
        "include-pulled",
        "api-key",
        "api_key",
    ]
    for arg in request.args:
        if arg not in valid_params and arg != "bypass_cache":
            raise APIQueryParamsError(
                f"{arg} is not a valid parameter for the entity autocomplete endpoint. Valid parameters are: {', '.join(valid_params)}."
            )
    data_version = request.args.get('data_version') or request.args.get('data-version')
    if data_version == '1':
        raise APIQueryParamsError(
            "data-version=1 is deprecated and no longer supported. "
            "Please remove the data-version parameter to use the current version of the API."
        )


def validate_full_autocomplete_params(request):
    valid_params = [
        "author_hint",
        "entity_type",
        "hide_works",
        "mailto",
        "q",
        "data_version",
        "data-version",
        "include_xpac",
        "include-xpac",
        "corpus",
        "include_components",  # oxjob #2724
        "include-components",
        "include_parts",  # its old name, until 1 March 2027
        "include-parts",
        "include_pulled",  # oxjob #2264
        "include-pulled",
        "api-key",
        "api_key",
    ]
    for arg in request.args:
        if arg not in valid_params and arg != "bypass_cache":
            raise APIQueryParamsError(
                f"{arg} is not a valid parameter for the full autocomplete endpoint. Valid parameters are: {', '.join(valid_params)}."
            )
    data_version = request.args.get('data_version') or request.args.get('data-version')
    if data_version == '1':
        raise APIQueryParamsError(
            "data-version=1 is deprecated and no longer supported. "
            "Please remove the data-version parameter to use the current version of the API."
        )
