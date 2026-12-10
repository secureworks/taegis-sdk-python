"""Taegis SDK Retry Middleware for retryable GraphQL query errors."""

from typing import Any, NamedTuple

import backoff
from aiohttp import ClientHandlerType, ClientRequest, ClientResponse
from gql.transport.exceptions import TransportQueryError

from taegis_sdk_python.middlewares.retry._default import (
    config_max_time,
    config_max_tries,
)

RETRYABLE_SUBCODES = (
    "EVENTSx1201",
    "EVENTSx1203",
)


class _Attempt(NamedTuple):
    """A single handler attempt and the GraphQL errors found in its body."""

    response: ClientResponse
    errors: list


def _error_extensions(error: Any) -> dict:
    if isinstance(error, dict):
        extensions = error.get("extensions")
    else:
        extensions = getattr(error, "extensions", None)
    return extensions if isinstance(extensions, dict) else {}


def is_retryable_query_error(errors: list | None) -> bool:
    """Whether any GraphQL error carries a known retryable message."""
    return any(
        any(c == _error_extensions(e).get("subcode") for c in RETRYABLE_SUBCODES)
        for e in errors or []
    )


def retry_after(errors: list | None) -> float | None:
    """Seconds from extensions `retryAfter`, only when `httpStatus` is also present."""
    for error in errors or []:
        extensions = _error_extensions(error)
        if extensions.get("httpStatus") and extensions.get("retryAfter") is not None:
            try:
                return float(extensions["retryAfter"])
            except (TypeError, ValueError):
                continue
    return None


def errors_from_exception(exc: TransportQueryError) -> list:
    """GraphQL errors carried by a TransportQueryError."""
    return list(exc.errors or [])


async def _read_errors(response: ClientResponse) -> list:
    # aiohttp caches the body, so downstream consumers can still read it.
    try:
        payload = await response.json(content_type=None)
    except Exception:  # pylint: disable=broad-except
        return []
    if isinstance(payload, dict) and isinstance(payload.get("errors"), list):
        return payload["errors"]
    return []


def _should_retry_after(attempt: _Attempt) -> bool:
    return is_retryable_query_error(attempt.errors) and (
        retry_after(attempt.errors) is not None
    )


def _should_retry_default(attempt: _Attempt) -> bool:
    return is_retryable_query_error(attempt.errors) and (
        retry_after(attempt.errors) is None
    )


@backoff.on_predicate(
    backoff.runtime,
    predicate=_should_retry_after,
    value=lambda a: retry_after(a.errors),
    jitter=None,
    max_time=config_max_time,  # ty: ignore[invalid-argument-type]
    max_tries=config_max_tries,  # ty: ignore[invalid-argument-type]
)
@backoff.on_predicate(
    backoff.expo,
    _should_retry_default,
    max_time=config_max_time,  # ty: ignore[invalid-argument-type]
    max_tries=config_max_tries,  # ty: ignore[invalid-argument-type]
)
async def _attempt(req: ClientRequest, handler: ClientHandlerType) -> _Attempt:
    response = await handler(req)
    return _Attempt(response, await _read_errors(response))


async def retry_query_error_middleware(
    req: ClientRequest, handler: ClientHandlerType
) -> ClientResponse:
    """Retry HTTP requests whose GraphQL response is a retryable TransportQueryError.

    Retries when a GraphQL error message is one of:

    * Service temporarily unavailable due to high load. Please wait 5 minutes and try again.
    * Tenant search query limit exceeded

    If the error extensions include both "httpStatus" and "retryAfter", the
    "retryAfter" value (seconds) is used as the backoff timer. Otherwise
    exponential backoff using the configured ``backoff.retry`` settings is used.

    Parameters
    ----------
    req : ClientRequest
    handler : ClientHandlerType

    Returns
    -------
    ClientResponse
    """
    return (await _attempt(req, handler)).response
