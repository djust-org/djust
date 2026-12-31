"""
File upload support for djust LiveView.

Inspired by Phoenix LiveView's upload API:
- allow_upload() to configure upload slots
- consume_uploaded_entries() to process completed uploads
- Binary WebSocket frames for chunked file transfer
- Client-side preview and progress tracking

Usage:
    class ProfileView(LiveView, UploadMixin):
        template_name = 'profile.html'

        def mount(self, request, **kwargs):
            self.allow_upload('avatar', accept='.jpg,.png,.webp',
                              max_entries=1, max_file_size=5_000_000)

        def handle_event(self, event, params):
            if event == 'save':
                for entry in self.consume_uploaded_entries('avatar'):
                    # Use safe_client_name for the storage key (basename-only,
                    # path-traversal-neutralised). entry.client_name is the RAW
                    # attacker-controlled filename — never put it in a path.
                    path = default_storage.save(
                        f'avatars/{entry.safe_client_name}', entry.file)
                    self.avatar_url = path

Security:
    ``entry.client_name`` is the RAW, attacker-controlled original filename.
    Never use it directly in a storage path/key (``default_storage.save``,
    ``os.path.join``, an object-store key) — that is a path/object-key
    injection sink (CWE-22 / CWE-73). Use ``entry.safe_client_name`` for
    paths. For *display*, ``client_name`` is fine through HTML auto-escaping
    (or ``escape()``) — never render it with ``|safe`` (see system check S007).
"""

import io
import logging
import os
import struct
import tempfile
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional, Set, Tuple, Type

try:
    from djust._internal.exposure.providers import UPLOADS_PROVIDER
except ImportError:  # pragma: no cover - loaded standalone, outside the djust package
    # python/tests/test_uploads.py loads this module without djust/__init__.py
    # (no Django/channels). Provider registration only matters for LiveViews,
    # which always import it through the package.
    UPLOADS_PROVIDER = None

logger = logging.getLogger(__name__)

# ============================================================================
# Magic bytes for file type validation
# ============================================================================

MAGIC_BYTES: Dict[str, List[Tuple[bytes, int]]] = {
    # (magic_bytes, offset)
    "image/jpeg": [(b"\xff\xd8\xff", 0)],
    "image/png": [(b"\x89PNG\r\n\x1a\n", 0)],
    "image/gif": [(b"GIF87a", 0), (b"GIF89a", 0)],
    "image/webp": [(b"RIFF", 0), (b"WEBP", 8)],  # Must match both
    "image/svg+xml": [(b"<svg", 0), (b"<?xml", 0)],
    "application/pdf": [(b"%PDF", 0)],
    "application/zip": [(b"PK\x03\x04", 0)],
    "video/mp4": [(b"ftyp", 4)],
    "audio/mpeg": [(b"\xff\xfb", 0), (b"\xff\xf3", 0), (b"\xff\xf2", 0), (b"ID3", 0)],
}

# Extension to MIME type mapping
EXT_TO_MIME: Dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".pdf": "application/pdf",
    ".zip": "application/zip",
    ".mp4": "video/mp4",
    ".mp3": "audio/mpeg",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".json": "application/json",
    ".html": "text/html",
    ".css": "text/css",
    ".js": "application/javascript",
}


# ============================================================================
# Active-content (browser-executable) denylist — Finding #20
# ============================================================================
#
# Formats a browser will *execute* when served inline (script-capable, even
# when their bytes look like a benign "image"). SVG is the canonical trap:
# ``<svg onload=...><script>...</script></svg>`` matches the ``<svg`` /
# ``<?xml`` magic-byte signature so ``validate_magic_bytes`` "validates" it
# as a legitimate image — yet served inline with ``Content-Type:
# image/svg+xml`` it runs script in the app's origin (stored XSS, CWE-79 /
# CWE-434).
#
# These uploads are REJECTED by default, INDEPENDENT of the ``accept`` /
# ``image/*`` wildcard (so the "image/* implicitly includes svg" hole is
# closed), unless the developer opts in via
# ``allow_upload(..., allow_active_content=True)``. When they opt in, THEY
# own the risk: the framework does NOT sanitize SVG/HTML — they must
# sanitize the content, and/or serve it with a hardened Content-Security-
# Policy + ``X-Content-Type-Options: nosniff`` +
# ``Content-Disposition: attachment`` (ideally from a separate origin).
_ACTIVE_CONTENT_MIMES: Set[str] = {
    "image/svg+xml",
    "text/html",
    "application/xhtml+xml",
    "application/javascript",
    "text/javascript",
}

_ACTIVE_CONTENT_EXTENSIONS: Set[str] = {
    ".svg",
    ".svgz",  # gzip-compressed SVG — still served + executed as image/svg+xml
    ".html",
    ".htm",
    ".xhtml",
    ".js",
}


def _safe_basename(name: str) -> str:
    """Canonical, path-safe basename for a client-supplied filename.

    This is the SINGLE source of truth for turning a raw, attacker-controlled
    upload filename into the basename the storage layer will actually use.
    Both :func:`is_active_content` (the active-content gate) and
    :attr:`UploadEntry.safe_client_name` (the storage-key accessor) call it,
    so the gate inspects EXACTLY the name that will be persisted — no drift
    between "what the gate checked" and "what got stored" (parallel-path
    discipline, #1646). Historically these were two separate code paths and a
    trailing-space filename (``"evil.svg "``) made the gate's
    ``Path(...).suffix`` see ``".svg "`` (miss) while the storage normaliser
    collapsed it back to ``evil.svg`` (a real ``.svg`` on disk) — a
    self-inconsistent bypass.

    Steps (in order):

    1. NFKC-normalise so Unicode compatibility lookalikes (fullwidth solidus
       U+FF0F, division slash U+2215, fullwidth full stop U+FF0E, …) collapse
       to their canonical ASCII separators/dots BEFORE the basename/dot passes
       — otherwise a downstream NFKC layer could re-expand them into real
       ``../../`` traversal.
    2. Drop every Unicode control/format/surrogate/private/unassigned char
       (category starts with "C"): NUL + C0/C1 controls, DEL, zero-width
       chars, bidirectional overrides (U+202E — Trojan-source spoofing).
    3. Map backslashes to "/" (``Path(...).name`` does not split on "\\").
    4. Take the basename (strips every directory component).
    5. ``lstrip(".")`` so the result can't be ``""``, ``"."``, ``".."`` or a
       dotfile.
    6. ``rstrip(". ")`` so trailing dots/spaces (which Windows strips at the
       FS layer, and which would otherwise let ``"evil.svg "`` masquerade as a
       non-svg) are removed.
    7. Collapse a now-empty / whitespace-only result to ``"upload"``.
    """
    raw = name or ""
    raw = unicodedata.normalize("NFKC", raw)
    raw = "".join(ch for ch in raw if unicodedata.category(ch)[0] != "C")
    raw = raw.replace("\\", "/")
    base = Path(raw).name
    base = base.lstrip(".")
    base = base.rstrip(". ")
    if not base.strip():
        return "upload"
    return base


def is_active_content(client_name: str, client_type: str) -> bool:
    """Return True if the upload is a browser-executable (active-content)
    file by declared MIME type OR by filename extension.

    A match on EITHER axis is enough — an attacker controls both the MIME
    string and the filename, so the gate must catch a benign-looking MIME
    with a ``.svg`` name AND a benign-looking name with a ``text/html``
    MIME. The check is metadata-only (no byte inspection), so it works
    identically on the register path and the finalize path and on every
    writer/disk-buffer variant.

    Two normalisation steps close end-to-end bypasses an attacker would
    otherwise drive through the metadata:

    - **MIME parameters are stripped** before the membership check. Browsers
      ignore the ``; charset=...`` / ``; boundary=...`` parameter when
      choosing the renderer, so ``"image/svg+xml; charset=utf-8"`` (and
      ``"image/svg+xml;"``) must be treated as ``image/svg+xml``.
    - **The filename is canonicalised via** :func:`_safe_basename` — the SAME
      transform :attr:`UploadEntry.safe_client_name` uses to derive the
      storage key — before its suffix is taken. This makes the gate inspect
      exactly the name that will be persisted, so a trailing-space/dot name
      (``"evil.svg "`` → stored as ``evil.svg``) can't slip past the suffix
      check while still landing on disk as an active-content file.
    """
    mime = (client_type or "").split(";", 1)[0].strip().lower()
    if mime in _ACTIVE_CONTENT_MIMES:
        return True
    # Canonicalise the filename the SAME way the storage layer will (so the
    # gate and safe_client_name can never disagree), then take the suffix.
    ext = Path(_safe_basename(client_name or "")).suffix.strip().lower()
    if ext in _ACTIVE_CONTENT_EXTENSIONS:
        return True
    return False


def validate_magic_bytes(data: bytes, expected_mime: str) -> bool:
    """
    Validate file content by checking magic bytes against expected MIME type.

    This is **best-effort format validation only** — it confirms the bytes
    look like the declared type when we have a signature for it, and is
    intentionally permissive for MIME types we have no signature for
    (``text/plain``, ``text/csv``, ``application/json``, etc.), so it never
    breaks legitimate non-image uploads. It is NOT a security boundary
    against dangerous file *types*: a script-laden SVG matches the
    ``image/svg+xml`` signature and would "validate" here. Active-content
    (browser-executable) uploads are gated separately and fail-closed by
    default via :func:`is_active_content` / ``allow_active_content`` — see
    the ``_ACTIVE_CONTENT_MIMES`` denylist above.

    Returns True if magic bytes match, or if we don't have magic byte info
    for the MIME type (permissive for unknown types).
    """
    if not data:
        return False

    signatures = MAGIC_BYTES.get(expected_mime)
    if not signatures:
        # No magic bytes defined for this type — allow it
        return True

    # Need enough data to check signatures
    if len(data) < 16:
        return False

    # Special case for WebP: must match RIFF at 0 AND WEBP at 8
    if expected_mime == "image/webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"

    # For other types, any signature match is sufficient
    for magic, offset in signatures:
        if data[offset : offset + len(magic)] == magic:
            return True

    return False


def mime_from_extension(filename: str) -> Optional[str]:
    """Get MIME type from file extension."""
    ext = Path(filename).suffix.lower()
    return EXT_TO_MIME.get(ext)


# ============================================================================
# Upload data structures
# ============================================================================

# Binary frame protocol:
# [1 byte: frame_type] [16 bytes: upload_ref UUID] [payload...]
#
# Frame types:
#   0x01 = chunk data:    [frame_type][ref][4 bytes: chunk_index][chunk_data]
#   0x02 = upload complete: [frame_type][ref]
#   0x03 = cancel:         [frame_type][ref]

FRAME_CHUNK = 0x01
FRAME_COMPLETE = 0x02
FRAME_CANCEL = 0x03

# Header: 1 byte type + 16 bytes UUID
FRAME_HEADER_SIZE = 17

# A chunk frame is the header, a 4-byte big-endian chunk index, then the payload.
UPLOAD_CHUNK_FRAME_OVERHEAD = FRAME_HEADER_SIZE + 4

# 63 KiB payload + 21 B header = 64 533 B < the default ``max_message_size``
# (65 536). Must match ``DEFAULT_CHUNK_SIZE`` in ``static/djust/src/15-uploads.ts``.
DEFAULT_CHUNK_SIZE = 63 * 1024


def parse_upload_frame(data: bytes) -> Optional[Dict[str, Any]]:
    """Parse a binary upload frame from the WebSocket."""
    if len(data) < FRAME_HEADER_SIZE:
        return None

    frame_type = data[0]
    ref_bytes = data[1:17]

    try:
        ref = str(uuid.UUID(bytes=ref_bytes))
    except ValueError:
        return None

    if frame_type == FRAME_CHUNK:
        if len(data) < FRAME_HEADER_SIZE + 4:
            return None
        chunk_index = struct.unpack(">I", data[17:21])[0]
        chunk_data = data[21:]
        return {
            "type": "chunk",
            "ref": ref,
            "chunk_index": chunk_index,
            "data": chunk_data,
        }
    elif frame_type == FRAME_COMPLETE:
        return {"type": "complete", "ref": ref}
    elif frame_type == FRAME_CANCEL:
        return {"type": "cancel", "ref": ref}

    return None


def build_progress_message(ref: str, progress: int, status: str = "uploading") -> Dict[str, Any]:
    """Build a progress update message to send to the client."""
    return {
        "type": "upload_progress",
        "ref": ref,
        "progress": progress,  # 0-100
        "status": status,  # uploading, complete, error, cancelled
    }


#: The ``reason`` values of a view's ``handle_upload_failed(name, entry,
#: reason)`` (#4312): a writer's ``UploadRefused``, the size limit, the slot's
#: ``timeout=``, a cancel by the browser, and anything else.
UPLOAD_FAILURE_REASONS = ("refused", "too_large", "timeout", "cancelled", "error")

#: The entry errors that mean the file went over its size limit.
_TOO_LARGE_ERRORS = ("File size exceeds limit", "File too large")


def upload_failure_reason(entry: "UploadEntry") -> str:
    """The ``handle_upload_failed`` reason of an entry whose error is set:
    ``refused``, ``too_large`` or ``error`` (#4312)."""
    if entry._refused:
        return "refused"
    if entry.error and entry.error.startswith(_TOO_LARGE_ERRORS):
        return "too_large"
    return "error"


# ============================================================================
# UploadWriter — direct-to-destination byte stream
# ============================================================================


class UploadWriter:
    """Base class for direct-to-destination upload writers.

    Subclass this to pipe raw upload chunks directly into S3, GCS, Azure
    Blob, etc. without buffering to disk. A writer instance is created
    lazily per upload on the first chunk.

    Lifecycle (all sync):

        1. __init__(upload_id, filename, content_type, expected_size)
           Instantiated per upload on the first chunk.
        2. open()
           Called exactly once, before the first write_chunk(). May raise to
           reject the upload; the exception is passed to abort().
        3. write_chunk(chunk: bytes)
           Called once per WebSocket binary frame with the raw bytes. May
           raise to abort; the exception is passed to abort().
        4. close() -> Any
           Called on successful upload completion. The return value is stored
           on the UploadEntry as ``writer_result`` and is template-accessible
           (e.g. ``{{ entry.writer_result.url }}``).
        5. abort(error)
           Called on any failure path (open/write_chunk raised, client
           cancelled, transport disconnected, size limit exceeded). The
           error argument is the raw exception object.

    Important guarantees:

    - ``open()`` is called at most once.
    - ``write_chunk()`` is never called before ``open()`` succeeds.
    - After ``close()`` returns, no further methods are invoked.
    - After ``abort()`` returns, no further methods are invoked.
    - Writer instances are isolated per upload — no shared state.
    - ``abort()`` must not raise; any exception is logged and swallowed to
      avoid leaking cleanup failures into the request path.
    """

    def __init__(
        self,
        upload_id: str,
        filename: str,
        content_type: str,
        expected_size: Optional[int] = None,
    ):
        self.upload_id = upload_id
        self.filename = filename
        self.content_type = content_type
        self.expected_size = expected_size

    def open(self) -> None:
        """Called once before the first write_chunk(). Override to set up
        resources (e.g. start an S3 multipart upload)."""
        return None

    def write_chunk(self, chunk: bytes, chunk_index: int = 0) -> None:
        """Called once per WebSocket binary frame. Must be overridden.

        Subclasses MAY drop the ``chunk_index`` parameter (legacy writers
        declare ``write_chunk(self, chunk)``); the upload manager introspects
        the signature via ``_writer_accepts_chunk_index`` and dispatches the
        narrower form for such writers. Those narrower overrides carry a
        ``# type: ignore[override]`` since the dropped trailing default is an
        intentional, supported part of this contract — not an LSP bug.
        """
        raise NotImplementedError("UploadWriter subclasses must implement write_chunk()")

    def close(self) -> Any:
        """Called on upload completion. The return value is stored on
        ``UploadEntry.writer_result`` and surfaced to templates + JS via
        ``get_upload_state``.

        **The return value MUST be JSON-serializable.** The websocket
        state-update pathway serializes every upload entry to the client
        using ``DjangoJSONEncoder``; a non-JSON-serializable return (e.g.
        a live boto3 client object, an open file handle, a custom class
        without ``__json__``) will raise ``TypeError`` when the next state
        update is emitted — *after* the upload has already succeeded.

        Safe return shapes:

        - ``None``
        - Primitive scalars (``str``, ``int``, ``float``, ``bool``)
        - Lists / tuples / dicts of the above (recursively)
        - Objects that ``DjangoJSONEncoder`` can serialize (``datetime``,
          ``Decimal``, ``UUID``, ``Promise``, etc.)

        A good pattern is to return a ``dict`` describing the upload
        outcome — URL, ETag, size, storage key — not the underlying
        client handle.
        """
        return None

    def abort(self, error: BaseException) -> None:
        """Called on any failure path with the raw exception. Override to
        clean up partial state (e.g. S3 AbortMultipartUpload). Must not
        raise."""
        return None


# Cache mapping writer class → accepts-chunk-index? Keeps the per-chunk
# dispatch path fast (no inspect.signature() call on every chunk).
_WRITER_ACCEPTS_CHUNK_INDEX_CACHE: Dict[Type[UploadWriter], bool] = {}


def _writer_accepts_chunk_index(writer: UploadWriter) -> bool:
    """Return True if ``writer.write_chunk`` accepts a ``chunk_index`` kwarg.

    Introspects the bound ``write_chunk`` method once per class and
    caches the result. Resumable writers declare
    ``write_chunk(self, chunk, chunk_index=0)``; legacy writers declare
    ``write_chunk(self, chunk)`` and we keep calling them that way so
    existing third-party writer subclasses keep working.
    """
    import inspect

    cls = type(writer)
    cached = _WRITER_ACCEPTS_CHUNK_INDEX_CACHE.get(cls)
    if cached is not None:
        return cached
    try:
        sig = inspect.signature(writer.write_chunk)
    except (TypeError, ValueError):
        _WRITER_ACCEPTS_CHUNK_INDEX_CACHE[cls] = False
        return False
    accepts = "chunk_index" in sig.parameters or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    _WRITER_ACCEPTS_CHUNK_INDEX_CACHE[cls] = accepts
    return accepts


class BufferedUploadWriter(UploadWriter):
    """UploadWriter helper that accumulates chunks until a configurable
    threshold, then emits fixed-size parts.

    Clients send whatever chunk size they send (today: 64 KB). S3 multipart
    upload requires each part except the last to be >= 5 MB. Subclass
    ``BufferedUploadWriter`` and override ``on_part(part, part_num)`` and
    ``on_complete()`` to get 5-MB-aligned parts without worrying about the
    raw client chunk size.

    Example (S3)::

        from pathlib import Path
        from uuid import uuid4

        class S3Writer(BufferedUploadWriter):
            buffer_threshold = 5 * 1024 * 1024  # 5 MB — S3 MPU min

            def open(self):
                # SECURITY: self.filename is client-supplied and attacker-
                # controlled. Scope to a server-generated namespace; never
                # use self.filename verbatim as a destination key/path.
                safe = Path(self.filename).name
                self._key = f"uploads/{uuid4()}-{safe}"
                self._s3 = boto3.client("s3")
                self._mpu = self._s3.create_multipart_upload(
                    Bucket="my-bucket", Key=self._key
                )
                self._parts = []

            def on_part(self, part, part_num):
                resp = self._s3.upload_part(
                    Bucket="my-bucket",
                    Key=self._key,
                    UploadId=self._mpu["UploadId"],
                    PartNumber=part_num,
                    Body=part,
                )
                self._parts.append({"ETag": resp["ETag"], "PartNumber": part_num})

            def on_complete(self):
                self._s3.complete_multipart_upload(
                    Bucket="my-bucket",
                    Key=self._key,
                    UploadId=self._mpu["UploadId"],
                    MultipartUpload={"Parts": self._parts},
                )
                return {"key": self._key, "url": f"s3://my-bucket/{self._key}"}

            def abort(self, error):
                if getattr(self, "_mpu", None):
                    self._s3.abort_multipart_upload(
                        Bucket="my-bucket",
                        Key=self._key,
                        UploadId=self._mpu["UploadId"],
                    )
    """

    # Default threshold = S3 multipart upload minimum part size.
    buffer_threshold: int = 5 * 1024 * 1024

    def __init__(
        self,
        upload_id: str,
        filename: str,
        content_type: str,
        expected_size: Optional[int] = None,
    ):
        super().__init__(upload_id, filename, content_type, expected_size)
        self._buf = bytearray()
        self._part_num = 0
        self._finalized = False

    def write_chunk(self, chunk: bytes) -> None:  # type: ignore[override]
        """Buffer the chunk; emit full parts while buffer exceeds threshold.

        Raises ``RuntimeError`` if called after ``close()`` has returned —
        the upload manager is contracted not to do this (post-close calls
        are treated as a framework bug, not a user error).
        """
        if self._finalized:
            raise RuntimeError(
                "write_chunk() called on a finalized BufferedUploadWriter — "
                "the upload manager is expected to stop dispatching after close()"
            )
        self._buf.extend(chunk)
        threshold = self.buffer_threshold
        while len(self._buf) >= threshold:
            part = bytes(self._buf[:threshold])
            del self._buf[:threshold]
            self._part_num += 1
            self.on_part(part, self._part_num)

    def close(self) -> Any:
        """Flush any remaining buffered bytes as a final partial part,
        then call on_complete() and return its value.

        Repeated ``close()`` calls are a no-op — once finalized, the writer
        returns the same ``on_complete()`` snapshot without re-emitting the
        final partial part.
        """
        if self._finalized:
            return self.on_complete()
        if self._buf:
            self._part_num += 1
            final_part = bytes(self._buf)
            self._buf = bytearray()
            self.on_part(final_part, self._part_num)
        self._finalized = True
        return self.on_complete()

    def on_part(self, part: bytes, part_num: int) -> None:
        """Override to handle each part (S3-min-sized except the last)."""
        return None

    def on_complete(self) -> Any:
        """Override to finalize the upload and return a result (e.g. URL)."""
        return None


def _clamp_chunk_size(name: str, chunk_size: int) -> int:
    """Return ``chunk_size`` limited so a chunk frame fits ``max_message_size``.

    The client sends each chunk as one binary frame of
    ``UPLOAD_CHUNK_FRAME_OVERHEAD + len(chunk)`` bytes, and
    ``LiveViewConsumer.receive`` rejects any frame over ``max_message_size``
    (0 means no limit). An oversized slot would fail every multi-chunk upload
    (#3287), so clamp it and say so.
    """
    from djust.config import config as djust_config

    max_message_size = djust_config.get("max_message_size", 65536)
    if not max_message_size:
        return chunk_size
    limit = max(1, max_message_size - UPLOAD_CHUNK_FRAME_OVERHEAD)
    if chunk_size > limit:
        logger.warning(
            "Upload slot '%s': chunk_size %d + %d B frame header exceeds max_message_size %d; "
            "using chunk_size %d",
            name,
            chunk_size,
            UPLOAD_CHUNK_FRAME_OVERHEAD,
            max_message_size,
            limit,
        )
        return limit
    return chunk_size


@dataclass
class UploadConfig:
    """Configuration for an upload slot."""

    name: str
    accept: str = ""  # Comma-separated extensions: ".jpg,.png"
    max_entries: int = 1
    max_file_size: int = 10_000_000  # 10MB default
    chunk_size: int = DEFAULT_CHUNK_SIZE  # 63KB: payload + header fits max_message_size
    auto_upload: bool = True  # Start upload immediately on file selection
    accepted_extensions: Set[str] = field(default_factory=set)
    accepted_mimes: Set[str] = field(default_factory=set)
    writer: Optional[Type[UploadWriter]] = None  # If set, bypass disk buffering
    # v0.5.7 (#821) — opt-in resumable upload protocol flag, reported to
    # the client in the upload config. It does NOT wrap anything: chunk
    # state is persisted (and survives a WS disconnect) only when
    # ``writer`` is a ResumableUploadWriter built with ``with_inner()``.
    # With resumable=True and any other writer, a resume request gets
    # ``not_found`` and the client restarts from byte 0 (#2972).
    # See docs/adr/010-resumable-uploads.md.
    resumable: bool = False
    # Finding #20 — opt-in to accept browser-executable "active content"
    # (SVG, HTML, XHTML, JS). REJECTED by default because such files run
    # script in the app's origin when served inline (stored XSS). When
    # True, the developer takes ownership: djust does NOT sanitize the
    # content — sanitize it yourself and/or serve with a hardened CSP +
    # ``X-Content-Type-Options: nosniff`` + ``Content-Disposition:
    # attachment`` (ideally from a separate origin). The gate is
    # independent of ``accept`` — an ``image/*`` slot still rejects SVG
    # unless this is True.
    allow_active_content: bool = False
    # #4118 — seconds an upload may take from its registration. An upload
    # still unfinished then is cancelled (its writer aborted, its entry
    # dropped) and the browser is told. ``None`` (default): no limit.
    timeout: Optional[float] = None
    # #4312 — call the view's ``handle_upload_progress(name, entry)`` at each
    # 10% step the browser is sent (each step once). Off by default.
    progress_hook: bool = False

    def __post_init__(self) -> None:
        if self.accept:
            for part in self.accept.split(","):
                part = part.strip().lower()
                if part.startswith("."):
                    self.accepted_extensions.add(part)
                    mime = EXT_TO_MIME.get(part)
                    if mime:
                        self.accepted_mimes.add(mime)
                elif "/" in part:
                    self.accepted_mimes.add(part)

    def validate_extension(self, filename: str) -> bool:
        """Check if filename extension is in accepted list."""
        if not self.accepted_extensions:
            return True  # No restriction
        ext = Path(filename).suffix.lower()
        return ext in self.accepted_extensions

    def validate_mime(self, mime_type: str) -> bool:
        """Check if MIME type is accepted."""
        if not self.accepted_mimes:
            return True
        # Support wildcards like "image/*"
        for accepted in self.accepted_mimes:
            if accepted == mime_type:
                return True
            if accepted.endswith("/*"):
                category = accepted.split("/")[0]
                if mime_type.startswith(category + "/"):
                    return True
        return False


@dataclass
class UploadEntry:
    """Represents a single uploaded file."""

    ref: str
    upload_name: str  # The upload slot name (e.g., 'avatar')
    client_name: str  # Original filename
    client_type: str  # MIME type from client
    client_size: int  # Expected size from client
    _chunks: Dict[int, bytes] = field(default_factory=dict, repr=False)
    _temp_path: Optional[str] = field(default=None, repr=False)
    _total_received: int = field(default=0, repr=False)
    _complete: bool = field(default=False, repr=False)
    _error: Optional[str] = field(default=None, repr=False)
    _created_at: float = field(default_factory=time.time, repr=False)
    # #4118 — when the ``timeout=`` clock started (registration or resume), on
    # the monotonic clock the event loop's timers use, so a wall-clock step
    # neither fires nor postpones a deadline.
    _started: float = field(default_factory=time.monotonic, repr=False)
    # Writer path — populated when the upload slot was configured with a
    # writer= kwarg. writer_instance holds the live per-upload writer;
    # writer_result holds the value returned from writer.close() and is
    # template-accessible as entry.writer_result.
    writer_instance: Optional[UploadWriter] = field(default=None, repr=False)
    writer_result: Any = field(default=None, repr=False)
    _writer_opened: bool = field(default=False, repr=False)
    _writer_aborted: bool = field(default=False, repr=False)
    # Django session key of the connection that registered the upload. A
    # resumable writer records it so only that session can resume the upload
    # or read its status.
    _session_key: Optional[str] = field(default=None, repr=False)
    # The explicit (ADR-038) owner that registered the upload (#4175): the
    # mount binding's principal digest (session, user, tenant) and view. A
    # resumable writer records it, and chunk / complete / cancel frames and a
    # resume from any other owner are refused. ``None`` when the connection has
    # no mount binding; the key is then the session alone.
    _owner: Optional[Dict[str, str]] = field(default=None, repr=False)
    # #4312 — True when the error is a writer's ``UploadRefused`` (the
    # ``refused`` reason of ``handle_upload_failed``).
    _refused: bool = field(default=False, repr=False)
    # #4312 — the last 10% step (``progress // 10``, 10 at 100%) the browser
    # was sent: each step is sent, and the progress hook run, once.
    _progress_step: int = field(default=0, repr=False)

    def next_progress_step(self) -> bool:
        """Whether the upload has reached a 10% step it has not reported yet;
        records it when so (#4312). A step is reported once, 100% included,
        however many chunks it takes to cross it."""
        step = self.progress // 10
        if step <= self._progress_step:
            return False
        self._progress_step = step
        return True

    @property
    def data(self) -> bytes:
        """Get the complete file data as bytes."""
        if self._temp_path and os.path.exists(self._temp_path):
            with open(self._temp_path, "rb") as f:
                return f.read()
        # Reassemble from chunks
        result = bytearray()
        for i in sorted(self._chunks.keys()):
            result.extend(self._chunks[i])
        return bytes(result)

    @property
    def file(self) -> io.BytesIO:
        """Get the file as a file-like object (BytesIO)."""
        return io.BytesIO(self.data)

    @property
    def safe_client_name(self) -> str:
        """Path-safe basename derived from the client-supplied filename.

        SECURITY: ``client_name`` is the RAW, attacker-controlled original
        filename. Never interpolate it into a storage destination key/path
        (e.g. ``default_storage.save(f'avatars/{entry.client_name}', ...)``):
        a value like ``../../../etc/x`` raises ``SuspiciousFileOperation`` on
        ``FileSystemStorage`` (DoS) and is a *valid* key on object stores
        (S3/GCS/Azure), letting the attacker overwrite or mis-place objects
        (CWE-22 path traversal / CWE-73 external control of file name/path).

        Use ``safe_client_name`` for any path/key. It returns a basename only,
        with directory components, control bytes, and ``..``/dotfile tricks
        neutralised — mirroring the intent of Django's ``Storage.get_valid_name``
        and werkzeug's ``secure_filename``, while keeping ordinary names
        readable (``my report (1).png`` is preserved). Falls back to
        ``"upload"`` if nothing safe remains.

        For *display* (Content-Disposition, UI), ``client_name`` is fine as
        long as it goes through HTML auto-escaping (or ``escape()``); never
        render it with ``|safe`` (see system check S007).

        The canonicalisation lives in the module-level :func:`_safe_basename`
        helper so the active-content gate (:func:`is_active_content`) inspects
        EXACTLY the basename this property yields — one transform, no drift
        between "what the gate checked" and "what got stored" (#1646).
        """
        return _safe_basename(self.client_name or "")

    @property
    def progress(self) -> int:
        """Upload progress as percentage (0-100)."""
        if self.client_size == 0:
            return 100
        return min(100, int(self._total_received / self.client_size * 100))

    @property
    def complete(self) -> bool:
        return self._complete

    @property
    def error(self) -> Optional[str]:
        return self._error

    def add_chunk(self, chunk_index: int, data: bytes) -> None:
        """Add a chunk of data."""
        self._chunks[chunk_index] = data
        self._total_received += len(data)

    def finalize(self, temp_dir: str) -> bool:
        """
        Write chunks to temp file and validate.

        Returns True if validation passed.
        """
        # Reassemble data
        data = self.data

        # Size check
        if len(data) > self.client_size * 1.1:  # 10% tolerance for encoding
            self._error = f"File too large: {len(data)} bytes (max {self.client_size})"
            return False

        # Magic bytes validation
        expected_mime = self.client_type or mime_from_extension(self.client_name)
        if expected_mime and not validate_magic_bytes(data, expected_mime):
            self._error = f"File content doesn't match expected type: {expected_mime}"
            return False

        # Write to temp file
        try:
            fd, path = tempfile.mkstemp(dir=temp_dir, suffix=Path(self.client_name).suffix)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            self._temp_path = path
            self._chunks.clear()  # Free memory
            self._complete = True
            return True
        except OSError as e:
            self._error = f"Failed to write temp file: {e}"
            return False

    def cleanup(self) -> None:
        """Remove temp file."""
        if self._temp_path and os.path.exists(self._temp_path):
            try:
                os.unlink(self._temp_path)
            except OSError:
                pass  # Best-effort cleanup; temp file may already be removed
        self._chunks.clear()


#: Longest refusal message sent to the browser (#4118).
_MAX_REFUSAL_MESSAGE = 200


def _upload_refusal_message(exc: BaseException) -> Optional[str]:
    """The browser-facing message of a writer refusal, or None for a fault.

    Only an :class:`UploadRefused` is a refusal. The other ``UploadError``
    subclasses are infrastructure faults (credentials, network, quota) whose
    messages name the vendor, so they stay on the server. The refusal's
    ``message`` attribute is the text the writer wrote for people; it is
    trimmed to one line of at most ``_MAX_REFUSAL_MESSAGE`` characters. An
    empty or non-string message counts as a fault.
    """
    from djust.contrib.uploads.errors import UploadRefused as _UploadRefused

    if not isinstance(exc, _UploadRefused):
        return None
    message = getattr(exc, "message", None)
    if not isinstance(message, str):
        return None
    message = " ".join(message.split())
    if not message:
        return None
    if len(message) > _MAX_REFUSAL_MESSAGE:
        message = message[: _MAX_REFUSAL_MESSAGE - 1] + "\u2026"
    return message


# ============================================================================
# Upload Manager (per-session state)
# ============================================================================


#: The default ``owner`` of :meth:`UploadManager.add_chunk` /
#: ``complete_upload`` / ``cancel_upload``: a call by the framework or the
#: view's own code, which no owner check refuses. A client frame passes the
#: connection's owner (``None`` when the connection has no mount binding), #4175.
SERVER_CALL: Any = object()

#: The push event that carries an ``upload_progress`` message decided inside a
#: turn (``UploadMixin.cancel_upload``), delivered at the turn's end (#4118).
UPLOAD_PROGRESS_PUSH_EVENT = "djust:upload_progress"

#: What the browser is told when the view cancels an upload (#4118).
SERVER_CANCEL_MESSAGE = "Upload cancelled by the server."


class UploadManager:
    """
    Manages upload state for a single LiveView session.

    Handles:
    - Upload slot configuration
    - Chunk reassembly
    - Temp file management
    - Cleanup on disconnect
    """

    def __init__(self, temp_dir: Optional[str] = None):
        self._configs: Dict[str, UploadConfig] = {}
        self._entries: Dict[str, UploadEntry] = {}  # ref -> UploadEntry
        self._name_to_refs: Dict[str, List[str]] = {}  # upload_name -> [refs]
        # Made when the first file is written: every page GET builds a manager,
        # and only a live view is torn down.
        self._temp_dir = temp_dir
        self._csrf_token: Optional[str] = None
        # #4118 — the event-loop timers that enforce ``timeout=``, by ref.
        self._deadline_handles: Dict[str, Any] = {}
        # Entries handed to a handler whose temp files are still to be deleted.
        self._consumed: List[UploadEntry] = []
        # The last entry of a ``consume_entries()`` that stopped early: when, slot, entry.
        self._unfinished: Optional[Tuple[float, str, UploadEntry]] = None

    def configure(
        self,
        name: str,
        accept: str = "",
        max_entries: int = 1,
        max_file_size: int = 10_000_000,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        auto_upload: bool = True,
        writer: Optional[Type[UploadWriter]] = None,
        resumable: bool = False,
        allow_active_content: bool = False,
        timeout: Optional[float] = None,
        progress_hook: bool = False,
    ) -> UploadConfig:
        """Configure an upload slot."""
        chunk_size = _clamp_chunk_size(name, chunk_size)
        if timeout is not None and (
            isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0
        ):
            raise ValueError("allow_upload(timeout=) must be a positive number of seconds")
        if not isinstance(progress_hook, bool):
            raise ValueError("allow_upload(progress_hook=) must be True or False")
        config = UploadConfig(
            name=name,
            accept=accept,
            max_entries=max_entries,
            max_file_size=max_file_size,
            chunk_size=chunk_size,
            auto_upload=auto_upload,
            writer=writer,
            resumable=resumable,
            allow_active_content=allow_active_content,
            timeout=timeout,
            progress_hook=progress_hook,
        )
        self._configs[name] = config
        if name not in self._name_to_refs:
            self._name_to_refs[name] = []
        return config

    # ------------------------------------------------------------------
    # Writer path
    # ------------------------------------------------------------------

    def _safe_abort_writer(self, entry: UploadEntry, error: BaseException) -> None:
        """Call writer.abort(error), swallowing (but logging) any exception.

        abort() is a cleanup hook and must never itself propagate — a
        failing S3 AbortMultipartUpload is a cleanup problem, not a
        correctness problem for the rest of the view.
        """
        writer = entry.writer_instance
        if writer is None or entry._writer_aborted:
            return
        entry._writer_aborted = True
        try:
            writer.abort(error)
        except Exception:  # noqa: BLE001 — abort() must never raise
            logger.exception("UploadWriter.abort() raised for upload %s", entry.ref)

    @staticmethod
    def _writer_failed(entry: UploadEntry, exc: BaseException, stage: str, generic: str) -> None:
        """Record a writer failure on ``entry`` and log it (#4118).

        An :class:`UploadRefused` is a refusal the writer chose to make (a
        size or content policy): it is logged at WARNING without a traceback,
        and its own ``message`` becomes the entry's error, which the browser
        receives. Its ``sdk_exc`` and ``str()`` are never used. Any other
        exception, the other ``UploadError`` subclasses included, is a fault:
        logged with its traceback, and the browser gets only the fixed
        ``generic`` text.
        """
        refusal = _upload_refusal_message(exc)
        if refusal is not None:
            entry._error = refusal
            entry._refused = True
            from .._log_utils import sanitize_for_log

            logger.warning(
                "UploadWriter %s refused upload %s: %s",
                stage,
                entry.ref,
                sanitize_for_log(refusal),
            )
            return
        entry._error = generic
        logger.exception("UploadWriter %s raised for upload %s: %s", stage, entry.ref, exc)

    def _add_chunk_via_writer(
        self,
        entry: UploadEntry,
        config: UploadConfig,
        data: bytes,
        chunk_index: int = 0,
    ) -> bool:
        """Route a chunk through the writer. Returns True on success.

        Lazily instantiates the writer and calls open() on the first chunk.
        On any exception from open() or write_chunk(), calls writer.abort()
        and marks the entry failed.

        ``chunk_index`` is forwarded to writers whose ``write_chunk``
        signature accepts it (e.g. :class:`~djust.uploads.resumable.
        ResumableUploadWriter`). Writers with the base
        ``write_chunk(self, chunk)`` signature see the raw bytes only.
        """
        writer_cls = config.writer
        assert writer_cls is not None  # caller guards
        if entry.writer_instance is None:
            from .resumable import ResumableUploadWriter

            writer_kwargs: Dict[str, Any] = {}
            if issubclass(writer_cls, ResumableUploadWriter):
                writer_kwargs["session_key"] = entry._session_key
                writer_kwargs["owner"] = entry._owner
            try:
                entry.writer_instance = writer_cls(
                    upload_id=entry.ref,
                    filename=entry.client_name,
                    content_type=entry.client_type,
                    expected_size=entry.client_size,
                    **writer_kwargs,
                )
            except Exception as exc:  # noqa: BLE001
                # A raw exception message never reaches the client (writer
                # implementations may embed IAM ARNs, bucket names or
                # endpoint URLs); only an UploadError's own message does.
                self._writer_failed(
                    entry, exc, "instantiation", "Upload writer failed to initialize"
                )
                return False
        if not entry._writer_opened:
            try:
                entry.writer_instance.open()
            except Exception as exc:  # noqa: BLE001
                self._writer_failed(entry, exc, "open()", "Upload writer failed to initialize")
                self._safe_abort_writer(entry, exc)
                return False
            entry._writer_opened = True
        try:
            # Forward chunk_index to writers that accept it (e.g.
            # ResumableUploadWriter). Base UploadWriter subclasses with
            # ``write_chunk(self, chunk)`` keep the original 1-arg
            # signature — we detect the accept-chunk-index variant via
            # a quick signature peek and cache the result on the
            # writer class to keep the per-chunk path fast.
            writer = entry.writer_instance
            if _writer_accepts_chunk_index(writer):
                writer.write_chunk(data, chunk_index=chunk_index)
            else:
                writer.write_chunk(data)
        except Exception as exc:  # noqa: BLE001
            self._writer_failed(entry, exc, "write_chunk()", "Upload writer rejected chunk")
            self._safe_abort_writer(entry, exc)
            return False
        entry._total_received += len(data)
        return True

    def _finalize_writer(self, entry: UploadEntry) -> bool:
        """Call writer.close() and store the return value on
        entry.writer_result. Returns True on success.

        The return value is validated as JSON-serializable (see
        ``UploadWriter.close`` docstring). A non-serializable return is
        logged at ERROR level and the upload is aborted, so a bad writer
        implementation surfaces immediately instead of causing a
        downstream state-update failure.
        """
        import json as _json

        from django.core.serializers.json import DjangoJSONEncoder

        writer = entry.writer_instance
        if writer is None:
            return False
        try:
            result = writer.close()
        except Exception as exc:  # noqa: BLE001
            self._writer_failed(entry, exc, "close()", "Upload writer failed to finalize")
            self._safe_abort_writer(entry, exc)
            return False

        # Defensive: validate close() return is JSON-serializable before
        # storing it on the entry. If it's not, the next state update
        # would raise TypeError AFTER the upload has already succeeded —
        # surface the misconfiguration loudly here instead.
        try:
            _json.dumps(result, cls=DjangoJSONEncoder)
        except (TypeError, ValueError) as exc:
            entry._error = (
                "UploadWriter.close() returned a non-JSON-serializable value. "
                "Return a dict / list / primitive describing the outcome, "
                "not a client handle."
            )
            logger.error(
                "UploadWriter.close() return not JSON-serializable for upload %s (writer=%s): %s",
                entry.ref,
                type(writer).__name__,
                exc,
            )
            self._safe_abort_writer(entry, exc)
            return False

        entry.writer_result = result
        entry._complete = True
        return True

    def get_config(self, name: str) -> Optional[UploadConfig]:
        return self._configs.get(name)

    def register_entry(
        self,
        upload_name: str,
        ref: str,
        client_name: str,
        client_type: str,
        client_size: int,
        session_key: Optional[str] = None,
        owner: Optional[Dict[str, str]] = None,
    ) -> Optional[UploadEntry]:
        """
        Register a new upload entry. Called when client announces a file selection.

        ``session_key`` is the registering connection's Django session key.
        Resumable uploads store it as the upload's owner; without one the
        upload cannot be resumed. ``owner`` is an explicit view's binding
        (``resumable.upload_owner``, #4175): only a connection with the same
        owner may send the upload's frames or resume it.

        Returns the entry, or None if validation fails.
        """
        config = self._configs.get(upload_name)
        if not config:
            logger.warning("No upload config for '%s'", upload_name)
            return None

        # An upload past its deadline frees its place before the count. Over
        # the WebSocket the consumer has already expired (and told the browser
        # about) every overdue upload just before calling this, so nothing is
        # dropped here unannounced; a direct caller gets the same place-freeing
        # its timers would have done.
        self.expire_overdue()

        # Check max entries: every entry the slot holds, finished or not
        # (#4118), as documented; a finished entry holds its place until it
        # is consumed or cancelled.
        if self._held_count(upload_name) >= config.max_entries:
            logger.warning("Max entries (%d) reached for '%s'", config.max_entries, upload_name)
            return None

        # Check file size
        if client_size > config.max_file_size:
            logger.warning("File too large: %d > %d", client_size, config.max_file_size)
            return None

        # Check extension
        if not config.validate_extension(client_name):
            logger.warning("Extension not accepted: %s", client_name)
            return None

        # Check MIME
        if client_type:
            if not config.validate_mime(client_type):
                logger.warning("MIME type not accepted: %s", client_type)
                return None
        elif config.accepted_mimes and not config.accepted_extensions:
            # No type was sent and the slot lists types only: the extension says it.
            guessed = mime_from_extension(client_name)
            if guessed is None or not config.validate_mime(guessed):
                logger.warning("No MIME type sent for %s, extension not accepted", client_name)
                return None

        # Finding #20 — reject browser-executable active content (SVG, HTML,
        # XHTML, JS) by default. This gate is INDEPENDENT of the accept /
        # image/* wildcard above, so an `accept="image/*"` slot still rejects
        # a script-laden `evil.svg` even though it passes validate_mime
        # (image/svg+xml matches image/*) and would later pass the
        # `<svg`/`<?xml` magic-byte check. Opt out per-slot via
        # allow_upload(..., allow_active_content=True), taking ownership of
        # sanitization / serving hygiene.
        if not config.allow_active_content and is_active_content(client_name, client_type):
            logger.warning(
                "Active-content upload rejected (name=%s, type=%s) — set "
                "allow_active_content=True on the upload slot to permit "
                "browser-executable files (you must then sanitize/serve them safely)",
                client_name,
                client_type,
            )
            return None

        entry = UploadEntry(
            ref=ref,
            upload_name=upload_name,
            client_name=client_name,
            client_type=client_type,
            client_size=client_size,
            _session_key=session_key,
            _owner=owner,
        )
        self._entries[ref] = entry
        self._name_to_refs.setdefault(upload_name, []).append(ref)
        return entry

    @staticmethod
    def _owner_refuses(entry: UploadEntry, ref: str, owner: Any) -> bool:
        """Whether a frame from ``owner`` must be refused for ``entry`` (#4175).

        An upload an explicit view registered answers only its own owner. A
        refusal is logged and changes nothing: the entry is not failed and its
        writer is not aborted, so a stranger's frame cannot kill the upload.
        ``SERVER_CALL`` (the default) is the framework or the view's own code,
        never refused.
        """
        if owner is SERVER_CALL:
            return False
        if entry._owner is not None and entry._owner != owner:
            from .._log_utils import sanitize_for_log

            logger.warning(
                "Upload frame refused for %s: this connection does not own the upload",
                sanitize_for_log(ref),
            )
            return True
        return False

    def _drop_deadline_if_failed(self, ref: str) -> None:
        """A failed upload needs no timer any more (#4118)."""
        entry = self._entries.get(ref)
        if entry is not None and entry.error is not None:
            self._drop_deadline(ref)

    def add_chunk(
        self, ref: str, chunk_index: int, data: bytes, owner: Any = SERVER_CALL
    ) -> Optional[int]:
        """
        Add a chunk to an upload.

        Returns progress (0-100) or None if ref not found or the chunk
        was rejected (size limit, writer error, another owner).

        When the upload slot is configured with writer=, the chunk is
        piped to the writer and nothing is buffered to RAM or disk.
        """
        progress = self._add_chunk(ref, chunk_index, data, owner)
        if progress is None:
            self._drop_deadline_if_failed(ref)
        return progress

    def _add_chunk(self, ref: str, chunk_index: int, data: bytes, owner: Any) -> Optional[int]:
        """:meth:`add_chunk` without the failed upload's timer cleanup."""
        entry = self._entries.get(ref)
        if not entry:
            return None
        if self._owner_refuses(entry, ref, owner):
            return None

        # Fast-path: once an upload has been aborted (size limit, writer
        # rejection, etc.) any in-flight chunks from the client still
        # arrive for some round-trips before the client observes the
        # error. Drop them at a single DEBUG log rather than re-entering
        # the abort path / writer teardown for every trailing chunk.
        # (#824: a real "stop sending" push-event to the client is a
        # separate, larger work item — tracked as a follow-up.)
        if entry._error is not None or entry._writer_aborted:
            logger.debug(
                "Dropping chunk for already-aborted upload %s (error=%r)",
                ref,
                entry._error,
            )
            return None

        config = self._configs.get(entry.upload_name)
        if config and entry._total_received + len(data) > config.max_file_size:
            err = ValueError(
                "File size exceeds limit (%d bytes)" % config.max_file_size,
            )
            entry._error = "File size exceeds limit"
            if config.writer is not None:
                self._safe_abort_writer(entry, err)
            return None

        if config is not None and config.writer is not None:
            if not self._add_chunk_via_writer(entry, config, data, chunk_index=chunk_index):
                return None
            return entry.progress

        entry.add_chunk(chunk_index, data)
        return entry.progress

    def complete_upload(self, ref: str, owner: Any = SERVER_CALL) -> Optional[UploadEntry]:
        """
        Mark upload as complete and finalize.

        For writer-configured slots, calls writer.close() and stores its
        return value on entry.writer_result. For disk-buffered slots,
        writes chunks to a temp file and runs magic-byte validation.

        Returns the entry if successful, None if finalization failed or
        ``owner`` does not own the upload.
        """
        entry = self._complete_upload(ref, owner)
        if entry is None:
            self._drop_deadline_if_failed(ref)
        return entry

    def _complete_upload(self, ref: str, owner: Any) -> Optional[UploadEntry]:
        """:meth:`complete_upload` without the failed upload's timer cleanup."""
        entry = self._entries.get(ref)
        if not entry:
            return None
        if self._owner_refuses(entry, ref, owner):
            return None

        config = self._configs.get(entry.upload_name)

        # Finding #20 — defense-in-depth: re-check the active-content gate at
        # finalize. register_entry() is the primary gate and runs first in
        # the normal flow (upload_register precedes the binary complete
        # frame), but a chunked upload that reached complete by any path that
        # skipped register must NOT be able to bypass the denylist
        # (parallel-path discipline). Gate is metadata-only so it applies to
        # both the writer and disk-buffered finalize paths.
        allow_active = config.allow_active_content if config is not None else False
        if not allow_active and is_active_content(entry.client_name, entry.client_type):
            entry._error = "Active-content upload rejected"
            logger.warning(
                "Active-content upload rejected at finalize (ref=%s, name=%s, type=%s)",
                ref,
                entry.client_name,
                entry.client_type,
            )
            if config is not None and config.writer is not None:
                self._safe_abort_writer(
                    entry, ValueError("active-content upload rejected at finalize")
                )
            return None

        # Every announced byte must be here: a file with a missing chunk is not
        # the file. The buffered path counts what it holds, so a chunk sent
        # twice does not stand in for one that never came.
        uses_writer = config is not None and config.writer is not None
        received = (
            entry._total_received if uses_writer else sum(len(c) for c in entry._chunks.values())
        )
        if received < entry.client_size:
            entry._error = (
                f"Upload incomplete: {received} of {entry.client_size} bytes arrived; try again."
            )
            logger.warning(
                "Incomplete upload refused (ref=%s, received=%d, announced=%d)",
                ref,
                received,
                entry.client_size,
            )
            if uses_writer:
                self._safe_abort_writer(entry, ValueError("incomplete upload"))
            entry._chunks.clear()
            return None

        if config is not None and config.writer is not None:
            if self._finalize_writer(entry):
                self._drop_deadline(ref)
                return entry
            logger.warning("Upload writer finalize failed for %s: %s", ref, entry.error)
            return None

        if self._temp_dir is None:
            self._temp_dir = tempfile.mkdtemp(prefix="djust_uploads_")
        if entry.finalize(self._temp_dir):
            self._drop_deadline(ref)
            return entry
        else:
            logger.warning("Upload validation failed for %s: %s", ref, entry.error)
            return None

    def resume_entry(
        self, ref: str, session_key: Optional[str], owner: Optional[Dict[str, str]] = None
    ) -> Optional[UploadEntry]:
        """Re-attach an upload suspended when its session closed (#2972).

        Called for an ``upload_resume`` whose state check succeeded. Takes the
        parked entry (and its live writer) for ``session_key`` and registers
        it here, so the client's remaining chunks continue the same writer.
        Returns None — and the caller answers ``not_found``, so the client
        starts over — when nothing is parked for this session in this
        process, this view has no matching upload slot, or the parked upload
        belongs to another ``owner`` (an explicit view's binding, #4175).
        """
        from .resumable import (
            ResumableUploadWriter,
            claim_suspended_upload,
            park_suspended_upload,
        )

        if ref in self._entries:
            return None
        entry = claim_suspended_upload(ref, session_key)
        if entry is None:
            return None
        config = self._configs.get(entry.upload_name)
        writer_cls = config.writer if config is not None else None
        # ``with_inner()`` builds a new class per call, and views commonly call
        # it in mount(), so compare the wrapped inner writer class rather than
        # the wrapper's identity.
        same_writer = (
            isinstance(writer_cls, type)
            and issubclass(writer_cls, ResumableUploadWriter)
            and isinstance(entry.writer_instance, ResumableUploadWriter)
            and writer_cls._inner_writer_cls is type(entry.writer_instance)._inner_writer_cls
        )
        if (
            config is None
            or not same_writer
            or self._held_count(entry.upload_name) >= config.max_entries
            or entry._owner != owner
        ):
            # Another view (or another owner, #4175) may own the slot: leave
            # it parked for that one.
            park_suspended_upload(entry)
            return None
        # The time limit runs again from the resume.
        entry._started = time.monotonic()
        self._entries[ref] = entry
        self._name_to_refs.setdefault(entry.upload_name, []).append(ref)
        return entry

    def _held_count(self, upload_name: str) -> int:
        """Entries the slot holds against ``max_entries`` (#4118).

        In flight and finished entries both count, until consumed or
        cancelled. An entry that failed (its error set) does not: the user
        can try again without the view first clearing the failure.
        """
        refs = self._name_to_refs.get(upload_name, [])
        return sum(1 for r in refs if r in self._entries and self._entries[r].error is None)

    def timeout_message(self, ref: str) -> str:
        """The browser-facing text for an upload stopped by ``timeout=``."""
        entry = self._entries.get(ref)
        config = self._configs.get(entry.upload_name) if entry is not None else None
        if config is not None and config.timeout is not None:
            return "Upload timed out after %g seconds." % config.timeout
        return "Upload timed out."

    def remaining(self, ref: str, now: Optional[float] = None) -> Optional[float]:
        """Seconds left before ``ref`` passes its slot's ``timeout=`` (zero or
        less when it has), or None for an upload with no deadline: unknown,
        finished, failed, or on a slot without ``timeout=``.

        ``now`` is on the :func:`time.monotonic` clock.
        """
        entry = self._entries.get(ref)
        if entry is None or entry.complete or entry.error is not None:
            return None
        config = self._configs.get(entry.upload_name)
        if config is None or config.timeout is None:
            return None
        now = time.monotonic() if now is None else now
        return entry._started + config.timeout - now

    def is_overdue(self, ref: str, now: Optional[float] = None) -> bool:
        """Whether the upload ``ref`` is unfinished past its slot's ``timeout=``.

        ``now`` is on the :func:`time.monotonic` clock.
        """
        left = self.remaining(ref, now)
        return left is not None and left <= 0

    def expire_overdue(self, now: Optional[float] = None) -> List[Tuple[str, str]]:
        """Cancel every upload past its slot's ``timeout=`` (#4118).

        Each one's writer is aborted and its entry dropped, as by
        :meth:`cancel_upload`. Returns ``(ref, message)`` for each, so the
        caller can tell the browser. ``now`` is on the :func:`time.monotonic`
        clock.
        """
        now = time.monotonic() if now is None else now
        expired = []
        for ref in [r for r in self._entries if self.is_overdue(r, now)]:
            message = self.timeout_message(ref)
            logger.warning("Upload %s cancelled: %s", ref, message)
            self._cancel(ref, TimeoutError(message))
            expired.append((ref, message))
        return expired

    def set_deadline_handle(self, ref: str, handle: Any) -> None:
        """Keep the event-loop timer enforcing ``ref``'s timeout, so it is
        cancelled when the upload ends or the session closes."""
        old = self._deadline_handles.pop(ref, None)
        if old is not None:
            old.cancel()
        self._deadline_handles[ref] = handle

    def _drop_deadline(self, ref: str) -> None:
        handle = self._deadline_handles.pop(ref, None)
        if handle is not None:
            handle.cancel()

    def cancel_upload(self, ref: str, owner: Any = SERVER_CALL) -> None:
        """Cancel and clean up an upload.

        For writer-configured slots, calls writer.abort() with a
        ConnectionAbortedError so the writer can release server-side
        resources (e.g. S3 AbortMultipartUpload). A cancel from a connection
        that does not own the upload (#4175) is refused and changes nothing.
        """
        existing = self._entries.get(ref)
        if existing is not None and self._owner_refuses(existing, ref, owner):
            return
        self._cancel(ref, ConnectionAbortedError("upload cancelled"))

    def _cancel(self, ref: str, reason: BaseException) -> Optional[UploadEntry]:
        """Drop ``ref``'s entry, aborting its writer with ``reason`` if the
        upload is unfinished. Returns the dropped entry, or None."""
        self._drop_deadline(ref)
        entry = self._entries.pop(ref, None)
        if entry:
            if entry.writer_instance is not None and not entry._complete:
                self._safe_abort_writer(entry, reason)
            entry.cleanup()
            refs = self._name_to_refs.get(entry.upload_name, [])
            if ref in refs:
                refs.remove(ref)
        return entry

    def consume_entries(self, upload_name: str) -> Generator[UploadEntry, None, None]:
        """
        Consume completed upload entries for a given upload slot.

        Yields UploadEntry objects and removes them from the manager.
        This is the primary API for processing uploads in event handlers.

        An entry is consumed once it has been yielded, also when the caller stops
        early (``break``, ``return``, ``next()``). One that was being processed when
        the handler raised goes back to its slot (:meth:`restore_unfinished_entry`).
        """
        self._clean_consumed()
        refs = self._name_to_refs.get(upload_name, [])
        consumed: List[str] = []
        exhausted = False

        # Over a copy: the list can change while a handler holds the
        # generator (an entry cancelled meanwhile), which must not skip one.
        try:
            for ref in list(refs):
                entry = self._entries.get(ref)
                if entry and entry.complete:
                    consumed.append(ref)
                    yield entry
            exhausted = True
        finally:
            for ref in consumed:
                entry = self._entries.pop(ref, None)
                if entry:
                    self._consumed.append(entry)
                if ref in refs:
                    refs.remove(ref)
            if exhausted:
                self._clean_consumed()
            elif self._consumed:
                # The caller may still be reading the last entry, as after
                # ``entry = next(...)``: its file goes at the next consume or cleanup.
                self._unfinished = (time.perf_counter(), upload_name, self._consumed[-1])

    def _clean_consumed(self) -> None:
        """Delete the temp files of entries that were consumed."""
        self._unfinished = None
        while self._consumed:
            self._consumed.pop().cleanup()

    def restore_unfinished_entry(self, since: float) -> None:
        """Put back the entry a handler was processing when it raised.

        ``since`` is when that handler started (``time.perf_counter()``): an entry an
        earlier handler took with ``break`` or ``next()`` is not put back.
        """
        if self._unfinished is None or self._unfinished[0] < since:
            return
        _, upload_name, entry = self._unfinished
        self._unfinished = None
        self._consumed.remove(entry)
        self._entries[entry.ref] = entry
        self._name_to_refs.setdefault(upload_name, []).insert(0, entry.ref)

    def get_entries(self, upload_name: str) -> List[UploadEntry]:
        """Get all entries (including in-progress) for an upload slot."""
        refs = self._name_to_refs.get(upload_name, [])
        return [self._entries[r] for r in refs if r in self._entries]

    def get_upload_state(self) -> Dict[str, Any]:
        """
        Get upload state for template rendering.

        Returns a dict suitable for template context:
        {
            'avatar': {
                'config': {...},
                'entries': [...],
                'errors': [...]
            }
        }
        """
        state = {}
        for name, config in self._configs.items():
            entries = self.get_entries(name)
            state[name] = {
                "config": {
                    "name": config.name,
                    "accept": config.accept,
                    "max_entries": config.max_entries,
                    "max_file_size": config.max_file_size,
                    "chunk_size": config.chunk_size,
                    "auto_upload": config.auto_upload,
                    "resumable": config.resumable,
                },
                "entries": [
                    {
                        "ref": e.ref,
                        "client_name": e.client_name,
                        "client_type": e.client_type,
                        "client_size": e.client_size,
                        "progress": e.progress,
                        "complete": e.complete,
                        "error": e.error,
                        "writer_result": e.writer_result,
                    }
                    for e in entries
                ],
                "errors": [e.error for e in entries if e.error],
            }
        return state

    def cleanup(self) -> None:
        """Clean up all uploads and temp directory.

        Called when the session closes (WebSocket disconnect, or the view is
        replaced). An incomplete upload is aborted, EXCEPT one written by a
        :class:`~djust.uploads.resumable.ResumableUploadWriter`: that one is
        suspended, keeping its resume state until the TTL so the client can
        resume it after reconnecting (#2972).
        """
        for handle in self._deadline_handles.values():
            handle.cancel()
        self._deadline_handles.clear()
        self._clean_consumed()
        for entry in self._entries.values():
            if entry.writer_instance is not None and not entry._complete:
                # Imported here, and only for a live writer: the module is also
                # loaded standalone (without its package) by some tests.
                from .resumable import (
                    ResumableUploadWriter,
                    park_suspended_upload,
                    sweep_suspended_uploads,
                )

                sweep_suspended_uploads()

                writer = entry.writer_instance
                if (
                    isinstance(writer, ResumableUploadWriter)
                    and not entry._writer_aborted
                    and entry._error is None
                    and entry._session_key is not None
                ):
                    try:
                        writer.suspend()
                        park_suspended_upload(entry)
                        continue
                    except Exception:  # noqa: BLE001 — fall back to the abort below
                        logger.exception("suspending resumable upload %s failed", entry.ref)
                self._safe_abort_writer(entry, ConnectionAbortedError("session closed"))
            entry.cleanup()
        self._entries.clear()
        self._name_to_refs.clear()

        # Remove temp directory if empty
        try:
            if self._temp_dir and os.path.isdir(self._temp_dir):
                os.rmdir(self._temp_dir)
        except OSError:
            pass  # Directory not empty, leave it


#: Entry fields the explicit ``uploads`` provider renders (ADR-038 E2-6).
#:
#: * ``writer_result`` is excluded: it is whatever a custom writer's
#:   ``close()`` returned (an object-store key, URL or response), a
#:   server-side value no template needs by default. An application that
#:   wants to show it passes it deliberately from ``get_uploads()``.
#: * The raw ``client_name`` is excluded: it is the attacker-controlled
#:   original filename, directory components and control characters
#:   included. Templates get ``safe_client_name``, the same sanitized
#:   basename ``UploadEntry.safe_client_name`` gives storage code, which is
#:   enough to label a progress row.
_RENDERED_ENTRY_FIELDS = (
    "ref",
    "client_type",
    "client_size",
    "progress",
    "complete",
    "error",
)


def _render_upload_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    rendered = {key: entry[key] for key in _RENDERED_ENTRY_FIELDS}
    rendered["safe_client_name"] = _safe_basename(entry["client_name"] or "")
    return rendered


# ============================================================================
# UploadMixin — mix into LiveView classes
# ============================================================================


class UploadMixin:
    """
    Mixin that adds file upload support to a LiveView.

    Usage:
        class MyView(LiveView, UploadMixin):
            def mount(self, request, **kwargs):
                self.allow_upload('avatar', accept='.jpg,.png', max_entries=1,
                                  max_file_size=5_000_000)

            def save(self):
                for entry in self.consume_uploaded_entries('avatar'):
                    # entry.client_name, entry.client_type, entry.data, entry.file
                    save_file(entry)
    """

    _upload_manager: Optional[UploadManager] = None
    # ADR-038 E2-6: under the explicit policy, ``uploads`` is a registered,
    # render-only provider key (see ``_get_upload_context``). Legacy views
    # have no ``uploads`` context, exactly as before.
    _djust_context_providers = (UPLOADS_PROVIDER,) if UPLOADS_PROVIDER is not None else ()

    def _ensure_upload_manager(self) -> UploadManager:
        if self._upload_manager is None:
            # Explicit views resume uploads in flight too (#4175, replacing
            # ADR-038 D-g): the record is bound to the mount's owner.
            self._upload_manager = UploadManager()
        return self._upload_manager

    def allow_upload(
        self,
        name: str,
        accept: str = "",
        max_entries: int = 1,
        max_file_size: int = 10_000_000,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        auto_upload: bool = True,
        writer: Optional[Type[UploadWriter]] = None,
        resumable: bool = False,
        allow_active_content: bool = False,
        timeout: Optional[float] = None,
        progress_hook: bool = False,
    ) -> UploadConfig:
        """
        Configure a named upload slot.

        Args:
            name: Upload slot name (referenced in templates as dj-upload="name")
            accept: Comma-separated accepted file extensions (e.g., ".jpg,.png")
            max_entries: Maximum number of files this slot holds at once:
                uploads in flight and finished uploads not yet consumed (or
                cancelled) both count. A failed upload does not.
            max_file_size: Maximum file size in bytes (default 10MB)
            chunk_size: Chunk size for transfer (default 63KB). Clamped so a
                chunk frame fits the ``max_message_size`` setting.
            auto_upload: Start upload immediately on selection
            allow_active_content: Permit browser-executable "active content"
                (SVG, HTML, XHTML, JS). **Defaults to False** — such files
                are rejected because, served inline, they execute script in
                the app's origin (stored XSS / CWE-79). This gate is
                independent of ``accept``: an ``accept="image/*"`` slot still
                rejects ``.svg`` / ``image/svg+xml`` unless this is True.
                Setting True transfers the risk to you: djust does NOT
                sanitize the content. Sanitize SVG/HTML yourself and/or serve
                it with a hardened Content-Security-Policy,
                ``X-Content-Type-Options: nosniff`` and
                ``Content-Disposition: attachment`` (ideally from a separate
                origin) so a malicious upload can't run in the app's origin.
            writer: Optional ``UploadWriter`` subclass. When set, chunks
                bypass disk buffering and are piped directly through the
                writer's ``write_chunk()`` (e.g. straight to S3). See
                ``UploadWriter`` and ``BufferedUploadWriter`` in
                ``djust.uploads``. When omitted (default), uploads are
                buffered to a temp file and validated by magic bytes.
            timeout: Seconds an upload may take, counted from the browser's
                registration of the file (from the resume, for a resumed
                upload). An upload unfinished by then is cancelled: its
                writer is aborted, its entry dropped, and the browser's
                ``uploadFile()`` promise rejects with "Upload timed out after
                N seconds.". ``None`` (default) sets no limit.
            progress_hook: Call the view's ``handle_upload_progress(name,
                entry)`` at each 10% step the browser is sent (each step
                once), as a turn of the view with a render (#4312). Off by
                default; the view must define ``handle_upload_progress``.

        Returns:
            UploadConfig object
        """
        if progress_hook is True and not callable(getattr(self, "handle_upload_progress", None)):
            from django.core.exceptions import ImproperlyConfigured

            raise ImproperlyConfigured(
                "allow_upload(%r, progress_hook=True) needs a handle_upload_progress(name, "
                "entry) method on %s" % (name, type(self).__name__)
            )
        mgr = self._ensure_upload_manager()
        cfg = mgr.configure(
            name=name,
            accept=accept,
            max_entries=max_entries,
            max_file_size=max_file_size,
            chunk_size=chunk_size,
            auto_upload=auto_upload,
            writer=writer,
            resumable=resumable,
            allow_active_content=allow_active_content,
            timeout=timeout,
            progress_hook=progress_hook,
        )
        return cfg

    def consume_uploaded_entries(self, name: str) -> Generator[UploadEntry, None, None]:
        """
        Consume completed upload entries for the named slot.

        Yields UploadEntry objects. After iteration, entries are cleaned up.

        Args:
            name: Upload slot name

        Yields:
            UploadEntry objects with .client_name, .client_type, .data, .file
        """
        if self._upload_manager:
            yield from self._upload_manager.consume_entries(name)

    def cancel_upload(self, name: str, ref: str) -> None:
        """Cancel a specific upload by ref.

        The upload's writer is aborted and its entry dropped. The browser is
        told at the end of the turn (#4118): its ``uploadFile()`` promise
        rejects with "Upload cancelled by the server." and stops sending
        chunks, and ``djust:upload:progress`` fires with status
        ``cancelled``.
        """
        if not self._upload_manager:
            return
        entry = self._upload_manager._cancel(ref, ConnectionAbortedError("upload cancelled"))
        if entry is None:
            return
        push = getattr(self, "push_event", None)
        if callable(push):
            message = build_progress_message(ref, 0, "cancelled")
            message["error"] = SERVER_CANCEL_MESSAGE
            push(UPLOAD_PROGRESS_PUSH_EVENT, message)

    def get_uploads(self, name: str) -> List[UploadEntry]:
        """Get all entries (including in-progress) for an upload slot."""
        if self._upload_manager:
            return self._upload_manager.get_entries(name)
        return []

    def _get_upload_context(self) -> Dict[str, Any]:
        """Render-only upload state for an explicit view's template context.

        ADR-038 E2-6: the explicit render context calls this for the
        registered ``djust.uploads`` provider. The value is ``get_upload_state()`` with each entry
        projected through :func:`_render_upload_entry`, which drops
        ``writer_result`` and the raw ``client_name``. Nothing here is
        persisted, sent as client state or exported to debug tools. A
        ``ResumableUploadWriter`` upload in flight resumes after a reconnect
        (#4175); other entries in flight start over.
        """
        if not self._upload_manager:
            return {}
        state = self._upload_manager.get_upload_state()
        return {
            "uploads": {
                name: {
                    "config": dict(info["config"]),
                    "entries": [_render_upload_entry(entry) for entry in info["entries"]],
                    "errors": list(info["errors"]),
                }
                for name, info in state.items()
            }
        }

    def _cleanup_uploads(self) -> None:
        """Clean up all uploads. Called on disconnect."""
        if self._upload_manager:
            self._upload_manager.cleanup()
            self._upload_manager = None


# ============================================================================
# Object-storage error taxonomy (re-exported from djust.contrib.uploads.errors)
# ============================================================================
# Surfaces ``UploadError`` and friends at ``djust.uploads.UploadError`` so
# application code can ``except UploadError`` without importing the
# contrib subpackage (which may pull in optional vendor SDKs in its own
# submodules). The contrib package is the source of truth; this import
# is purely re-export for API convenience.

from djust.contrib.uploads.errors import (  # noqa: E402  — re-export
    UploadCredentialError,
    UploadError,
    UploadNetworkError,
    UploadQuotaError,
    UploadRefused,
)

__all__ = [
    # Pre-existing public surface
    "UploadWriter",
    "BufferedUploadWriter",
    "UploadConfig",
    "UploadEntry",
    "UploadManager",
    "UploadMixin",
    "validate_magic_bytes",
    "is_active_content",
    "mime_from_extension",
    "parse_upload_frame",
    "build_progress_message",
    "UPLOAD_FAILURE_REASONS",
    "upload_failure_reason",
    # v0.5.7 — object-storage error taxonomy (#820, #822)
    "UploadError",
    "UploadNetworkError",
    "UploadCredentialError",
    "UploadQuotaError",
    "UploadRefused",
]

# Re-export resumable bits so ``from djust.uploads import
# ResumableUploadWriter`` works — the submodules are the source of
# truth, this is just convenience.
try:
    from .resumable import ResumableUploadWriter, resolve_resume_request  # noqa: F401  — re-export

    __all__.extend(["ResumableUploadWriter", "resolve_resume_request"])
except ImportError:
    # Resumable subsystem depends on nothing optional today, but guard
    # the import so a partial install can't break the base package.
    pass

try:
    from .storage import (  # noqa: F401  — re-export
        InMemoryUploadState,
        RedisUploadState,
        UploadStateStore,
        UploadStateTooLarge,
        get_default_store,
        set_default_store,
    )

    __all__.extend(
        [
            "InMemoryUploadState",
            "RedisUploadState",
            "UploadStateStore",
            "UploadStateTooLarge",
            "get_default_store",
            "set_default_store",
        ]
    )
except ImportError:
    # Storage submodule depends on nothing optional today (Redis client
    # is imported lazily by RedisUploadState), but guard the import so a
    # partial install can't break the base package. Intentionally silent
    # — this is a best-effort re-export, not a required code path.
    pass
