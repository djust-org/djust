"""The project's static files, for an MCP App page that may load nothing.

The sandbox blocks every request the page would make, but shows ``data:``
images. So the page asks for the images it is about to show over the same tool
its events use, and a stylesheet gets its images when the page is built.

Only static files are given out, which any visitor of the site can fetch, and
only types a page shows: never source files that happen to lie beside them.
"""

from __future__ import annotations

import base64
import logging
import posixpath
import re
from typing import Dict, Optional, Sequence
from urllib.parse import unquote, urljoin, urlsplit

logger = logging.getLogger(__name__)

#: What is given out, by extension. Fonts are not: the sandbox's default policy
#: refuses them even as ``data:``.
_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}
#: The largest file given out, and the most in one reply: it is held in memory
#: here, in the chat client and in the page.
MAX_FILE_BYTES = 1024 * 1024
MAX_REPLY_BYTES = 4 * 1024 * 1024
#: The most files one call may ask for.
MAX_FILES = 64

_CSS_URL = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^"'()\s]+))\s*\)""", re.IGNORECASE)


def static_prefix() -> str:
    """``STATIC_URL`` when it is a path of this site, else "": files on another
    host are loaded from there, with ``csp``."""
    from django.conf import settings

    url = str(settings.STATIC_URL or "")
    return url if url.startswith("/") and not url.startswith("//") else ""


def read_static(name: str) -> Optional[bytes]:
    """A static file as collected (by its hashed name too), or as
    ``collectstatic`` would find it. None when there is none."""
    from django.contrib.staticfiles import finders
    from django.contrib.staticfiles.storage import staticfiles_storage
    from django.core.exceptions import ImproperlyConfigured, SuspiciousFileOperation

    try:
        try:
            if staticfiles_storage.exists(name):
                with staticfiles_storage.open(name) as handle:
                    return bytes(handle.read())
        except (ImproperlyConfigured, NotImplementedError):
            pass  # no STATIC_ROOT: nothing is collected
        path = finders.find(name)
        if not path:
            return None
        with open(path, "rb") as handle:
            return handle.read()
    except (OSError, SuspiciousFileOperation, ValueError):
        return None


def data_uri(url: str) -> Optional[str]:
    """The static file at ``url`` (a path under ``STATIC_URL``) as a ``data:`` URI."""
    prefix = static_prefix()
    path = unquote(urlsplit(url).path)
    if not prefix or not path.startswith(prefix):
        return None
    name = path[len(prefix) :]
    kind = _TYPES.get(posixpath.splitext(name)[1].lower())
    # As the finders and storages take it: a plain relative path.
    if kind is None or name != posixpath.normpath(name) or name.startswith(("/", "..")):
        return None
    content = read_static(name)
    if content is None:
        return None
    if len(content) > MAX_FILE_BYTES:
        logger.warning(
            "MCP App: static file %s is larger than %d KB and is not shown",
            name,
            MAX_FILE_BYTES // 1024,
        )
        return None
    return "data:%s;base64,%s" % (kind, base64.b64encode(content).decode("ascii"))


def data_uris(urls: Sequence[str]) -> Dict[str, Optional[str]]:
    """What :func:`data_uri` gives for each of ``urls``; one that would make the
    reply too large is left out, for the page to ask again."""
    found: Dict[str, Optional[str]] = {}
    size = 0
    for url in list(dict.fromkeys(urls))[:MAX_FILES]:
        uri = data_uri(url)
        size += len(uri or "")
        if found and size > MAX_REPLY_BYTES:
            break
        found[url] = uri
    return found


def inline_css_images(css: str, name: str) -> str:
    """``css``, the static file ``name``, with the images it names in place."""
    prefix = static_prefix()
    if not prefix:
        return css
    known: Dict[str, Optional[str]] = {}

    def replace(match: "re.Match[str]") -> str:
        url = next(group for group in match.groups() if group is not None)
        if urlsplit(url).scheme or url.startswith(("//", "#")) or not url:
            return match.group(0)
        target = urljoin(prefix + name, url)
        if target not in known:
            known[target] = data_uri(target)
        uri = known[target]
        return match.group(0) if uri is None else 'url("%s")' % uri

    return _CSS_URL.sub(replace, css)
