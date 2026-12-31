"""Server declarations for browser widgets owned by the djust hook runtime."""

import re
from collections.abc import Mapping
from typing import Any

from django.conf import settings

WIDGET_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
WIDGET_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,127}")
ACTION_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
ASSET_PATH = re.compile(r"(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.js")
BUILTIN_ASSETS = {"notes-editor": "djust/widgets/notes.js"}
MAX_PROPS_BYTES = 65_536


def widget_assets() -> tuple[dict[str, str], list[str]]:
    """Return trusted static paths and setting errors without evaluating templates."""
    assets = dict(BUILTIN_ASSETS)
    configured: Any = getattr(settings, "DJUST_WIDGETS", {})
    if not isinstance(configured, Mapping):
        return assets, ["DJUST_WIDGETS must map widget names to JavaScript static paths."]
    errors = []
    for name, path in configured.items():
        if not isinstance(name, str) or not WIDGET_NAME.fullmatch(name):
            errors.append("DJUST_WIDGETS contains an invalid widget name.")
        elif name in BUILTIN_ASSETS:
            errors.append(f"DJUST_WIDGETS cannot replace the built-in widget {name!r}.")
        elif not isinstance(path, str) or not ASSET_PATH.fullmatch(path):
            errors.append(f"Widget {name!r} requires a relative JavaScript static path.")
        else:
            assets[name] = path
    return assets, errors


def widget_asset_urls() -> dict[str, str]:
    """Use the same hashed and versioned URLs as djust's client bundle."""
    from djust._internal.transport.client_chunks import static_url, versioned_url

    assets, _ = widget_assets()
    return {name: versioned_url(static_url(path)) for name, path in assets.items()}
