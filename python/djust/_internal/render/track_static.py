"""Server-side stale-asset check for ``dj-track-static`` (#2966).

On a reconnect the client sends the ``[dj-track-static]`` URLs its page loaded
(``track_static`` on the mount frame). A URL is reported stale when it names a
hashed file of the CURRENT ``ManifestStaticFilesStorage`` manifest's asset at
an older hash: the manifest still has the asset under its original name, but
maps it to a different hashed name. That is exactly "a deploy changed this
file", and it needs no page render, no GET and no session write.

Opt-in, for an app that versions a static URL by its query (``app.css?v=<hash>``)
or by any other deterministic ``storage.url()`` (#4383): with
``DJUST_TRACK_STATIC_COMPARE_URLS = True`` (or ``track_static_compare_urls = True``
on the storage class), a tracked URL under ``STATIC_URL`` is also reported when
``staticfiles_storage.url(<name>)`` now answers a different URL. It is off by
default because a storage that signs its URLs (S3 with ``querystring_auth``)
answers a new query on every call, and every reconnect would report every asset.

Anything this cannot judge is never reported, because a false positive on a
``dj-track-static="reload"`` element reloads the page on every reconnect:

* a storage without a manifest (``StaticFilesStorage``, DEBUG setups);
* a URL outside ``STATIC_URL`` or with no recognisable hash;
* a hashed name whose original is not in the manifest.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, List
from urllib.parse import unquote, urlsplit

logger = logging.getLogger("djust._track_static")

#: Bounds on the client-supplied list (the mount frame is untrusted input).
MAX_TRACKED_URLS = 64
MAX_URL_LENGTH = 2048

# ``HashedFilesMixin.hashed_name``: ``<root>.<hash><ext>`` for ``<root><ext>``.
_HASHED_BASENAME_RE = re.compile(r"^(?P<root>.+)\.(?P<hash>[0-9a-f]{6,64})(?P<ext>\.[^./]*)?$")


def _manifest() -> "dict[str, str] | None":
    from django.contrib.staticfiles.storage import staticfiles_storage

    hashed = getattr(staticfiles_storage, "hashed_files", None)
    if isinstance(hashed, dict) and hashed:
        return hashed
    return None


#: ``(manifest, size, current hashed names)`` for the last manifest seen
#: (review of #3163, M2): the value set is built once per manifest object, not
#: once per reconnecting mount. The size is part of the key so a manifest
#: mutated in place (``collectstatic`` in the same process) is rebuilt.
_CURRENT_NAMES: "tuple[Any, int, frozenset] | None" = None


def _current_names(manifest: "dict[str, str]") -> frozenset:
    """The hashed names ``manifest`` currently maps to, cached per manifest."""
    global _CURRENT_NAMES
    cached = _CURRENT_NAMES
    if cached is not None and cached[0] is manifest and cached[1] == len(manifest):
        return cached[2]
    names = frozenset(manifest.values())
    _CURRENT_NAMES = (manifest, len(manifest), names)
    return names


def _static_name(url: str) -> "str | None":
    """The storage name ``url`` points at under ``STATIC_URL``, or ``None``."""
    from django.conf import settings

    static_url = getattr(settings, "STATIC_URL", None)
    if not static_url:
        return None
    base = urlsplit(static_url)
    target = urlsplit(url)
    if base.netloc and target.netloc != base.netloc:
        return None
    if not base.netloc and target.netloc:
        # The client sends a same-origin URL as its path, so a host here is
        # another origin's asset, not one this storage serves.
        return None
    prefix = base.path if base.path.endswith("/") else base.path + "/"
    if not target.path.startswith(prefix):
        return None
    return unquote(target.path[len(prefix) :])


def _compare_urls() -> bool:
    """Whether the opt-in ``storage.url()`` comparison is on (#4383)."""
    from django.conf import settings
    from django.contrib.staticfiles.storage import staticfiles_storage

    if getattr(settings, "DJUST_TRACK_STATIC_COMPARE_URLS", False) is True:
        return True
    return getattr(staticfiles_storage, "track_static_compare_urls", False) is True


def _url_changed(url: str, name: str) -> bool:
    """``storage.url(name)`` now answers something other than ``url``.

    Compared as path plus query, and as the host too when both carry one: a
    same-origin URL arrives from the client as its path and query.
    """
    from django.contrib.staticfiles.storage import staticfiles_storage

    try:
        now = staticfiles_storage.url(name)
    except Exception as exc:  # noqa: BLE001 - a name the storage cannot answer is not judged
        from djust._internal.exposure.diagnostics import log_failure

        log_failure(logger, exc, "track_static: storage.url(%r) failed", name, level="debug")
        return False
    if not isinstance(now, str) or not now:
        return False
    sent, current = urlsplit(url), urlsplit(now)
    if sent.netloc and current.netloc and sent.netloc != current.netloc:
        return True
    return (sent.path, sent.query) != (current.path, current.query)


def stale_static_urls(urls: Any) -> List[str]:
    """The URLs in ``urls`` that name an older build of a current asset.

    The manifest check (an older hashed name) always runs when the storage has
    a manifest; the ``storage.url()`` comparison runs only when opted in.
    """
    if not isinstance(urls, list) or not urls:
        return []
    manifest = _manifest()
    compare = _compare_urls()
    if manifest is None and not compare:
        return []
    current = _current_names(manifest) if manifest is not None else frozenset()
    stale: List[str] = []
    for url in urls[:MAX_TRACKED_URLS]:
        if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH:
            continue
        name = _static_name(url)
        if not name:
            continue
        if name in current:
            continue
        if manifest is None or name in manifest:
            if compare and _url_changed(url, name) and url not in stale:
                stale.append(url)
            continue
        directory, basename = os.path.split(name)
        m = _HASHED_BASENAME_RE.match(basename)
        if m is None:
            continue
        original = os.path.join(directory, m.group("root") + (m.group("ext") or ""))
        now = manifest.get(original)
        if not isinstance(now, str):
            continue
        now_match = _HASHED_BASENAME_RE.match(os.path.basename(now))
        # Same hash shape as the current build, different hash: a redeploy.
        if now_match is None or len(now_match.group("hash")) != len(m.group("hash")):
            continue
        if url not in stale:
            stale.append(url)
    return stale
