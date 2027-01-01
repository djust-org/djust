"""Zero-dependency LSP 3.17 JSON-RPC 2.0 protocol helpers for ``djust lsp`` (#4532)."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import Any, BinaryIO, Dict, List, Optional
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname


class DiagnosticSeverity(IntEnum):
    ERROR = 1
    WARNING = 2
    INFORMATION = 3
    HINT = 4


class CompletionItemKind(IntEnum):
    TEXT = 1
    METHOD = 2
    FUNCTION = 3
    CONSTRUCTOR = 4
    FIELD = 5
    VARIABLE = 6
    CLASS = 7
    INTERFACE = 8
    MODULE = 9
    PROPERTY = 10
    KEYWORD = 14
    SNIPPET = 15


class InsertTextFormat(IntEnum):
    PLAIN_TEXT = 1
    SNIPPET = 2


@dataclass(frozen=True)
class Position:
    line: int
    character: int

    def to_dict(self) -> Dict[str, int]:
        return {"line": max(0, self.line), "character": max(0, self.character)}


@dataclass(frozen=True)
class Range:
    start: Position
    end: Position

    def to_dict(self) -> Dict[str, Any]:
        return {"start": self.start.to_dict(), "end": self.end.to_dict()}


@dataclass(frozen=True)
class Location:
    uri: str
    range: Range

    def to_dict(self) -> Dict[str, Any]:
        return {"uri": self.uri, "range": self.range.to_dict()}


@dataclass(frozen=True)
class Diagnostic:
    range: Range
    message: str
    severity: DiagnosticSeverity = DiagnosticSeverity.ERROR
    code: str = ""
    source: str = "djust"
    data: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "range": self.range.to_dict(),
            "severity": int(self.severity),
            "source": self.source,
            "message": self.message,
        }
        if self.code:
            out["code"] = self.code
        if self.data is not None:
            out["data"] = self.data
        return out


@dataclass(frozen=True)
class CompletionItem:
    label: str
    kind: CompletionItemKind = CompletionItemKind.TEXT
    detail: str = ""
    documentation: str = ""
    insert_text: Optional[str] = None
    insert_text_format: InsertTextFormat = InsertTextFormat.PLAIN_TEXT
    sort_text: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "label": self.label,
            "kind": int(self.kind),
        }
        if self.detail:
            out["detail"] = self.detail
        if self.documentation:
            out["documentation"] = {"kind": "markdown", "value": self.documentation}
        if self.insert_text is not None:
            out["insertText"] = self.insert_text
            out["insertTextFormat"] = int(self.insert_text_format)
        if self.sort_text is not None:
            out["sortText"] = self.sort_text
        return out


@dataclass(frozen=True)
class Hover:
    contents: str
    range: Optional[Range] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "contents": {"kind": "markdown", "value": self.contents},
        }
        if self.range is not None:
            out["range"] = self.range.to_dict()
        return out


@dataclass(frozen=True)
class TextEdit:
    range: Range
    new_text: str

    def to_dict(self) -> Dict[str, Any]:
        return {"range": self.range.to_dict(), "newText": self.new_text}


@dataclass(frozen=True)
class CodeAction:
    title: str
    kind: str = "quickfix"
    edits: Dict[str, List[TextEdit]] = field(default_factory=dict)
    is_preferred: bool = False

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "title": self.title,
            "kind": self.kind,
            "isPreferred": self.is_preferred,
        }
        if self.edits:
            out["edit"] = {
                "changes": {
                    uri: [edit.to_dict() for edit in uri_edits]
                    for uri, uri_edits in self.edits.items()
                }
            }
        return out


def file_uri_to_path(uri: str) -> Optional[Path]:
    """Convert a ``file://`` URI to a resolved local :class:`Path`."""
    if not uri:
        return None
    if not uri.startswith("file://"):
        return Path(uri).resolve()
    parsed = urlparse(uri)
    raw = url2pathname(unquote(parsed.path))
    if parsed.netloc and parsed.netloc != "localhost":
        raw = f"//{parsed.netloc}{raw}"
    return Path(raw).resolve()


def path_to_file_uri(path: Path | str) -> str:
    """Convert a local filesystem path to a canonical ``file://`` URI."""
    resolved = Path(path).resolve()
    return resolved.as_uri()


class MalformedMessage(ValueError):
    """A message that could not be read. The stream is at the start of the next one."""


def read_message(stream: BinaryIO) -> Optional[Dict[str, Any]]:
    """Read one LSP JSON-RPC 2.0 message framed with ``Content-Length`` headers.

    Returns ``None`` on EOF. Raises :class:`MalformedMessage` for a header or a
    body that is not a JSON-RPC message; the caller can go on reading.
    """
    content_length: Optional[int] = None
    bad_header = ""
    started = False
    while True:
        raw_line = stream.readline()
        if not raw_line:
            return None
        line = raw_line.decode("ascii", errors="replace").strip()
        if not line:
            if started:
                break
            continue
        started = True
        if line.lower().startswith("content-length:"):
            value = line.split(":", 1)[1].strip()
            if value.isdecimal():
                content_length = int(value)
            else:
                bad_header = line
    if content_length is None:
        raise MalformedMessage(bad_header or "message without Content-Length")
    body = stream.read(content_length)
    if len(body) < content_length:
        return None
    try:
        decoded = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise MalformedMessage("body is not JSON") from exc
    if not isinstance(decoded, dict):
        raise MalformedMessage("body is not a JSON object")
    return decoded


def write_message(stream: BinaryIO, payload: Dict[str, Any]) -> None:
    """Write one LSP JSON-RPC 2.0 message with ``Content-Length`` framing."""
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
    stream.write(header)
    stream.write(encoded)
    stream.flush()


def normalize_path(path: Path | str) -> str:
    """Canonical string path suitable as a dictionary key."""
    return os.path.normcase(str(Path(path).resolve()))


_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")


def split_lines(text: str) -> List[str]:
    """``text`` as lines with their ends, broken only where LSP breaks them.

    ``str.splitlines()`` also breaks at form feeds and Unicode separators, which
    shifts every later line number.
    """
    return _LINE_RE.findall(text)


def utf16_length(text: str) -> int:
    """Length in UTF-16 code units, which LSP columns count."""
    return len(text) if text.isascii() else len(text) + sum(1 for c in text if ord(c) > 0xFFFF)


def utf16_index(text: str, units: int) -> int:
    """The string index ``units`` UTF-16 code units into ``text``, at most its length."""
    if text.isascii():
        return min(units, len(text))
    for index, char in enumerate(text):
        if units <= 0:
            return index
        units -= 2 if ord(char) > 0xFFFF else 1
    return len(text)
