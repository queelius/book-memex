"""One database session per web request (audit book-B-B20).

``Library.session`` is a thread-local ``scoped_session`` (``db/session.py``),
and the web server runs sync handlers on a pool of worker threads that each
serve many requests. Left alone, a thread's session lived across requests and
kept the pooled connection its last query checked out. The pool holds 15
connections, so a burst of concurrent requests to sync handlers left 15
connections held by idle sessions and the next request waited 30 s for a
connection, then failed (measured: 30 concurrent `GET /api/marginalia` gave
15 held connections and a TimeoutError). Unflushed changes from a failed
request could also ride along into the next commit made on that thread.

So each route handler starts with a fresh session (:func:`release_thread_session`
in the routers' ``get_library``) and closes it when it returns
(:class:`RequestSessionRoute`), both on the handler's own thread. Handlers
build their response models before returning, so nothing lazy-loads later.
"""

from __future__ import annotations

import functools
import inspect

from fastapi.routing import APIRoute


def release_thread_session() -> None:
    """Close and discard the calling thread's session, if the DB is open."""
    from .db.session import get_scoped_session

    try:
        registry = get_scoped_session()
    except RuntimeError:  # no library opened in this process
        return
    registry.remove()


def with_request_session(endpoint):
    """Wrap a route handler so its thread's session is closed when it returns."""
    if getattr(endpoint, "_releases_session", False):
        return endpoint  # include_router re-creates routes from wrapped endpoints
    if inspect.iscoroutinefunction(endpoint):
        @functools.wraps(endpoint)
        async def async_wrapper(*args, **kwargs):
            try:
                return await endpoint(*args, **kwargs)
            finally:
                release_thread_session()
        async_wrapper._releases_session = True
        return async_wrapper

    @functools.wraps(endpoint)
    def wrapper(*args, **kwargs):
        try:
            return endpoint(*args, **kwargs)
        finally:
            release_thread_session()
    wrapper._releases_session = True
    return wrapper


class RequestSessionRoute(APIRoute):
    """APIRoute whose handler releases the request's session on return."""

    def __init__(self, path, endpoint, **kwargs):
        super().__init__(path, with_request_session(endpoint), **kwargs)
