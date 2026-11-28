"""Origin check for cookie-authenticated state-changing requests (review D2).

``SameSite=Lax`` stops fully cross-site requests, but not a page on a *same-site* origin (a
sibling subdomain, another port on localhost), and body-less POSTs need no CORS preflight. So
every unsafe request that carries the dashboard session cookie, and no Bearer credential, must
come from this origin:

- ``Sec-Fetch-Site`` (set by the browser, not by page script) must be ``same-origin`` or
  ``none``; ``same-site`` and ``cross-site`` are refused.
- An ``Origin`` listed in the CORS origins is always trusted; otherwise, without
  ``Sec-Fetch-Site`` (older browsers), the ``Origin`` must be this origin.
- Requests with neither header are not from a modern browser page and pass (CLI, SDKs, tests).

Bearer-authenticated calls, SCIM, ``/internal`` callbacks and the SAML ACS (a legitimate
cross-site POST from the identity provider, authenticated by its signed assertion) are exempt.
"""

from __future__ import annotations

import json
from typing import Any

from starlette.datastructures import Headers
from starlette.requests import cookie_parser

_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_EXEMPT_PREFIXES = ("/auth/saml/acs", "/internal/", "/scim/")
_ALLOWED_FETCH_SITES = frozenset({"same-origin", "none"})


class CookieOriginCheckMiddleware:
    def __init__(
        self, app: Any, *, cookie_names: tuple[str, ...], trusted_origins: list[str]
    ) -> None:
        self.app = app
        self.cookie_names = cookie_names
        self.trusted_origins = {o.rstrip("/").lower() for o in trusted_origins if o != "*"}

    def _carries_session_cookie(self, headers: Headers) -> bool:
        raw = headers.get("cookie")
        if not raw:
            return False
        # Starlette's parser, the same one authentication uses (request.cookies). SimpleCookie
        # silently stops at the first malformed cookie (e.g. x=a"b), which hid the session
        # cookie from this check while auth still found it.
        try:
            jar = cookie_parser(raw)
        except Exception:
            return True  # unparsable cookie header: treat as cookie-authenticated
        return any(name in jar for name in self.cookie_names)

    def _allowed(self, scope: dict[str, Any], headers: Headers) -> bool:
        origin = headers.get("origin")
        normalized = origin.rstrip("/").lower() if origin else None
        # A dashboard served from a configured CORS origin is trusted even though the browser
        # labels its requests same-site/cross-site.
        if normalized and normalized in self.trusted_origins:
            return True
        fetch_site = headers.get("sec-fetch-site")
        if fetch_site:
            return fetch_site.strip().lower() in _ALLOWED_FETCH_SITES
        if normalized is None:
            return True
        origin = normalized
        host = headers.get("host")
        own = {f"{scope.get('scheme', 'http')}://{host}".lower()} if host else set()
        return origin in self.trusted_origins or origin in own

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope.get("method") not in _UNSAFE_METHODS:
            await self.app(scope, receive, send)
            return
        path: str = scope.get("path", "")
        headers = Headers(scope=scope)
        authorization = headers.get("authorization", "")
        if (
            path.startswith(_EXEMPT_PREFIXES)
            or authorization.lower().startswith("bearer ")
            or not self._carries_session_cookie(headers)
            or self._allowed(scope, headers)
        ):
            await self.app(scope, receive, send)
            return
        body = json.dumps(
            {
                "detail": "Cross-origin request refused",
                "error": "Cross-origin request refused",
                "code": "VP-403",
                "status": "403",
            }
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
