#!/usr/bin/env python3
"""Fail if a built wheel or sdist ships files nobody loads or exceeds asset budgets.

``pyproject.toml``'s ``[tool.maturin] exclude`` keeps djust's own tests
(``djust/tests/``), the client's source modules (``djust/static/djust/src/``,
concatenated into ``client.js`` by ``scripts/build-client.sh``) and editor
backups out of both artifacts. A glob that matches nothing fails silently, so
CI builds the artifacts and lists them here. The bundles themselves must still
be present, or the excludes went too far.

Since #4518, this script also enforces single-asset and total-archive size
budgets so an unoptimized image (such as the old 682 KB 1024x1024 icon) or an
accidental vendor dump cannot silently bloat shipped wheels and sdists.

Usage::

    python scripts/check-package-contents.py dist/djust-*.whl dist/djust-*.tar.gz
"""

from __future__ import annotations

import os
import re
import sys
import tarfile
import zipfile

FORBIDDEN = [
    (re.compile(r"(^|/)djust/tests/"), "djust's own test suite"),
    (re.compile(r"(^|/)djust/static/djust/src/"), "client source modules (client.js ships them)"),
    (re.compile(r"\.backup$"), "an editor/dev backup (#3295)"),
]

#: All client chunks built by ``scripts/build-client.sh`` (pinned equal to
#: ``djust._internal.transport.client_chunks.CLIENT_CHUNKS`` by ``test_package_excludes.py``).
REQUIRED_CHUNKS = (
    "uploads",
    "virtual-list",
    "cursor-overlay",
    "tutorial",
    "service-worker",
    "component-behaviors",
    "keyboard-nav",
    "error-overlay",
    "dj-style",
    "flip",
    "transitions",
    "infinite-scroll",
    "prefetch",
    "track-static",
    "dialog",
    # #4519
    "js-commands",
    "local-bindings",
    "lazy-hydration",
    "drafts",
    "widgets",
    "streaming",
    "child-view",
    "dj-mutation",
    "form-polish",
    "activity",
    "lazy-fill",
    "colocated-hooks",
    "audio",
    "sticky-scroll",
    "flash",
    "server-functions",
    "dj-layout",
    # #4531
    "offline-queue",
    # #4526
    "hooks",
    "model-binding",
    "loading-states",
    "navigation",
)

REQUIRED = [
    "djust/static/djust/client.js",
    "djust/static/djust/client.min.js",
    # The default injected bundle and every chunk it loads on demand (#4007, #4320).
    "djust/static/djust/client-core.js",
    "djust/static/djust/client-core.min.js",
    *(f"djust/static/djust/chunks/{name}.min.js" for name in REQUIRED_CHUNKS),
    # The readable chunks the core loads under DEBUG.
    *(f"djust/static/djust/chunks/{name}.js" for name in REQUIRED_CHUNKS),
    # The prebuilt widget is collected by Django from an installed release.
    "djust/static/djust/widgets/notes.js",
    "djust/static/djust/widgets/notes.LICENSE.txt",
    # Debug panel and demo favicon icon (#4518).
    "djust/static/images/djust-icon.png",
]

IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".svg"})
NATIVE_EXTENSIONS = frozenset({".so", ".pyd", ".dll", ".dylib"})

#: Size budgets (#4518):
#: - No shipped image asset may exceed 64 KB.
#: - No single non-native file may exceed 1.5 MiB uncompressed.
#: - Total compressed wheel archive <= 9.0 MiB (down from 9.21 MiB pre-#4518).
#: - Total compressed sdist archive <= 6.35 MiB (down from 6.39 MiB pre-#4518).
MAX_IMAGE_BYTES = 64 * 1024
MAX_NON_BINARY_FILE_BYTES = 1_500 * 1024
MAX_WHEEL_BYTES = 9 * 1024 * 1024
MAX_SDIST_BYTES = 6_500 * 1024


def entries(path: str) -> list[tuple[str, int]]:
    """Return ``(member_name, uncompressed_bytes)`` for every file in the archive."""
    if path.endswith(".whl"):
        with zipfile.ZipFile(path) as zf:
            return [(info.filename, info.file_size) for info in zf.infolist() if not info.is_dir()]
    with tarfile.open(path) as tf:
        return [(m.name, m.size) for m in tf.getmembers() if m.isfile()]


def names(path: str) -> list[str]:
    return [name for name, _size in entries(path)]


def _extension(name: str) -> str:
    leaf = name.rsplit("/", 1)[-1]
    if "." not in leaf:
        return ""
    return "." + leaf.rsplit(".", 1)[1].lower()


def check(path: str) -> list[str]:
    members = entries(path)
    listing = [name for name, _size in members]
    errors = [
        "%s: ships %s (%s)" % (path, name, why)
        for name in listing
        for pattern, why in FORBIDDEN
        if pattern.search(name)
    ]
    for required in REQUIRED:
        if not any(name == required or name.endswith("/" + required) for name in listing):
            errors.append("%s: missing %s" % (path, required))

    archive_bytes = os.path.getsize(path)
    if path.endswith(".whl") and archive_bytes > MAX_WHEEL_BYTES:
        errors.append(
            "%s: wheel archive is %.2f MiB, exceeding the %.2f MiB budget (#4518)"
            % (path, archive_bytes / (1024 * 1024), MAX_WHEEL_BYTES / (1024 * 1024))
        )
    elif not path.endswith(".whl") and archive_bytes > MAX_SDIST_BYTES:
        errors.append(
            "%s: sdist archive is %.2f MiB, exceeding the %.2f MiB budget (#4518)"
            % (path, archive_bytes / (1024 * 1024), MAX_SDIST_BYTES / (1024 * 1024))
        )

    for name, size in members:
        ext = _extension(name)
        if ext in IMAGE_EXTENSIONS and size > MAX_IMAGE_BYTES:
            errors.append(
                "%s: image %s is %.1f KB, exceeding the %d KB budget (#4518)"
                % (path, name, size / 1024, MAX_IMAGE_BYTES // 1024)
            )
        if ext not in NATIVE_EXTENSIONS and size > MAX_NON_BINARY_FILE_BYTES:
            errors.append(
                "%s: non-binary file %s is %.1f KB uncompressed, exceeding the %d KB budget (#4518)"
                % (path, name, size / 1024, MAX_NON_BINARY_FILE_BYTES // 1024)
            )

    return errors


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    errors = [error for path in argv for error in check(path)]
    for error in errors[:50]:
        print(error, file=sys.stderr)
    if len(errors) > 50:
        print("... and %d more" % (len(errors) - 50), file=sys.stderr)
    if errors:
        return 1
    for path in argv:
        archive_mb = os.path.getsize(path) / (1024 * 1024)
        print(
            "%s: %d files, %.2f MiB, none excluded by pyproject shipped, all size budgets met"
            % (path, len(names(path)), archive_mb)
        )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
