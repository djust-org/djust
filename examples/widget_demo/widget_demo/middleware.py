"""Supply the page nonce used by djust's client and widget loader."""

from collections.abc import Callable
from secrets import token_urlsafe

from django.http import HttpRequest, HttpResponse


class ScriptCSPMiddleware:
    """Require nonced scripts and permit their dynamically loaded modules."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        nonce = token_urlsafe(24)
        request.csp_nonce = nonce
        response = self.get_response(request)
        if response.headers.get("Content-Type", "").startswith("text/html"):
            response.headers["Content-Security-Policy"] = (
                f"script-src 'nonce-{nonce}' 'strict-dynamic'; object-src 'none'; base-uri 'none'"
            )
        return response
