"""What the model may ask an open MCP App to do, once its user approves.

Each action is one ``@event_handler`` method of the view, offered to the model
as a tool of its own. A call runs nothing: it shows the request in the page, and
the page's user approves or declines it. The arguments shown are kept here and
are the ones that run; the page sends back only the request's id and the answer.
"""

from __future__ import annotations

import inspect
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional

#: The first line of the text the model gets, and how its page reads it back.
VIEW_ID_LINE = "View id: %s"
_VIEW_ID = re.compile(r"[A-Za-z0-9_-]{22}")
#: Client refs count from 1. A frame that answers one of these is none of the
#: page's own events.
_FIRST_REF = 1 << 40
#: A request nobody answered for this long can no longer be approved.
REQUEST_TTL_S = 300.0
#: How long the model's call waits for the user, where the chat client lets the
#: page work meanwhile. Clients give up on a call after a minute or so.
ANSWER_WAIT_S = 45.0
#: How long the answer then waits for the page to say what it shows.
SHOWN_WAIT_S = 2.0
#: The most of the page's text the model gets.
_MAX_SHOWN = 4000


def new_view_id() -> str:
    return secrets.token_urlsafe(16)


def is_view_id(value: Any) -> bool:
    return isinstance(value, str) and _VIEW_ID.fullmatch(value) is not None


def tool_parameters(function: Any, skip: int) -> List[inspect.Parameter]:
    """``function``'s named parameters after the first ``skip``: a tool's arguments."""
    function = inspect.unwrap(function)
    named = [
        parameter.replace(kind=inspect.Parameter.KEYWORD_ONLY)
        for parameter in inspect.signature(function).parameters.values()
        if parameter.kind not in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD)
    ][skip:]
    # Evaluated one by one: ``request: HttpRequest`` often names an import
    # that exists for the type checker only.
    return [
        parameter.replace(
            annotation=eval(parameter.annotation, function.__globals__)  # noqa: S307  # nosec B307 - the project's own source
        )
        if isinstance(parameter.annotation, str)
        else parameter
        for parameter in named
    ]


def arguments_model(name: str, parameters: List[inspect.Parameter]) -> Any:
    """The pydantic model that validates a tool's arguments."""
    from pydantic import create_model

    fields: Dict[str, Any] = {
        parameter.name: (
            Any if parameter.annotation is parameter.empty else parameter.annotation,
            ... if parameter.default is parameter.empty else parameter.default,
        )
        for parameter in parameters
    }
    return create_model(name, **fields)


class Action:
    """One event handler the model may ask for."""

    def __init__(self, view_class: type, name: str) -> None:
        handler = getattr(view_class, name, None)
        if "event_handler" not in getattr(handler, "_djust_decorators", {}):
            raise ValueError("%s has no @event_handler %r" % (view_class.__name__, name))
        self.name = name
        self.parameters = tool_parameters(handler, skip=1)  # self
        if {"view_id", "mcp_context"} & {parameter.name for parameter in self.parameters}:
            raise ValueError("%r: an action cannot have a parameter view_id or mcp_context" % name)
        self._arguments = arguments_model("ActionArguments", self.parameters)
        self.description = inspect.cleandoc(getattr(handler, "__doc__", None) or "")
        #: What the user is asked: the docstring's first line, or the name.
        first = self.description.split("\n")[0].strip().rstrip(".")
        self.title = first or name.replace("_", " ").strip().capitalize()

    def params(self, arguments: Mapping[str, Any]) -> Dict[str, Any]:
        """Validated arguments, as JSON values."""
        values = self._arguments.model_validate(dict(arguments)).model_dump(mode="json")
        return dict(values)


@dataclass
class Request:
    """One action the model asked for, in the process that holds the view."""

    action: str
    params: Dict[str, Any]
    id: str = field(default_factory=lambda: secrets.token_urlsafe(8))
    ref: int = field(default_factory=lambda: _FIRST_REF + secrets.randbits(12))
    asked: float = field(default_factory=time.monotonic)
    #: Approved, and its handler has not answered yet.
    running: bool = False
    ran: bool = False
    #: What came of it, for the model; None while nobody knows.
    result: Optional[str] = None
    #: The page's text after it ran; None until the page says.
    shown: Optional[str] = None
    #: Calls of the model that wait for it, and whether one was told.
    waiting: int = 0
    told: bool = False

    @property
    def open(self) -> bool:
        """Whether the user can still approve it."""
        return not self.running and self.result is None and not self.expired

    @property
    def expired(self) -> bool:
        return time.monotonic() - self.asked > REQUEST_TTL_S

    def matches(self, action: str, params: Mapping[str, Any]) -> bool:
        return self.action == action and self.params == params

    def note_page(self, text: Any) -> None:
        if self.result is not None and self.ran and self.shown is None and isinstance(text, str):
            self.shown = text[:_MAX_SHOWN]

    def answer(self) -> str:
        """What the model's call returns now."""
        if self.result is None:
            if self.running:
                return "The user approved it. It is still running."
            return (
                "The user was asked in the open page and has not answered yet. Nothing "
                "was done. To learn the answer, make the same call again; the user is "
                "not asked twice."
            )
        if self.shown:
            return "%s\n\nThe page now shows:\n%s" % (self.result, self.shown)
        return self.result


APPROVED = "The user approved it, and it was done."
DECLINED = "The user declined. Nothing was done. Do not ask again unless they want it."
FAILED = "The user approved it, but it failed: %s"
EXPIRED = "The user did not answer in time. Nothing was done."
CLOSED = "The page was closed before the user answered. Nothing was done."
CUT_OFF = "The user approved it, and the page was closed while it ran. It may have been done."
BUSY = "Another request waits for the user's answer in this page. Nothing was asked."
MOVED = "The page shows another view now, which does not offer this action. Nothing was done."
NOT_OPEN = "that view is not open; show it again and use the new view id"
