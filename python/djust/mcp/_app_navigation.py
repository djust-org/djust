"""Where an MCP App page is: the URL its view sees.

The page has no address of its own, so the server keeps one for it. A link, a
``dj-patch`` or a redirect names a target; :func:`target` works out what it
means from where the page is, as a browser would, and the app decides whether
the view stays, another one is mounted, or the link opens outside the chat.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Union
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlsplit


@dataclass
class Page:
    """A view and the URL it is shown at."""

    view: str
    url: str
    params: Dict[str, Any] = field(default_factory=dict)

    @property
    def uri(self) -> str:
        query = urlencode(self.params, doseq=True)
        return self.url + ("?" + query if query else "")


def _query(text: str) -> Dict[str, Union[str, List[str]]]:
    """A query string as the client reads one: a repeated key becomes a list."""
    found = parse_qs(text, keep_blank_values=True)
    return {key: values[0] if len(values) == 1 else values for key, values in found.items()}


def _given(params: Any) -> Dict[str, Any]:
    """Parameters a view passed to ``live_patch`` / ``live_redirect``."""
    kept: Dict[str, Any] = {}
    for key, value in params.items() if isinstance(params, Mapping) else ():
        values = [v for v in (value if isinstance(value, list) else [value]) if v not in (None, "")]
        if values:
            kept[str(key)] = [str(v) for v in values] if len(values) > 1 else str(values[0])
    return kept


def target(
    page: Page, host: str, to: str, *, merge: bool = False, params: Any = None
) -> Union[Page, str, None]:
    """What ``to`` names, seen from ``page``: a :class:`Page` of this site
    (its ``view`` still that of ``page``), the URL of another site, or None.

    ``merge`` keeps the query parameters ``to`` does not name, as ``dj-patch``
    does; ``params`` are added to its query.
    """
    try:
        full = urljoin("https://%s%s" % (host, page.uri), to.strip().replace("\\", "/"))
        parts = urlsplit(full)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    if parts.netloc != host:
        return full
    path = parts.path or "/"
    if merge and not to.startswith("/"):
        path = page.url
    query: Dict[str, Any] = {**(page.params if merge else {}), **_query(parts.query)}
    return Page(page.view, path, {**query, **_given(params)})


def view_at(path: str) -> Optional[type]:
    """The LiveView class the project's URLs give for ``path``."""
    from django.urls import Resolver404, resolve

    from ..live_view import LiveView

    try:
        view = getattr(resolve(unquote(path)).func, "view_class", None)
    except (Resolver404, ValueError):
        return None
    return view if isinstance(view, type) and issubclass(view, LiveView) else None
