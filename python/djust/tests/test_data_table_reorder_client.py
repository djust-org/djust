"""Dragging a data_table column, with the real client: the page ends in the order the view renders.

The table script moved the header and cells itself and then sent the new order. The view's patch
is a diff against the page as the server last drew it, so it applied the move a second time.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.backends.db import SessionStore
from django.test import RequestFactory

import djust.components
from djust import LiveView
from djust.components.mixins.data_table import DataTableMixin
from djust.decorators import event_handler
from djust.tests._auto_recover_bridge import Browser, ws_connect, ws_forward
from djust.websocket import LiveViewConsumer

SCRIPT = Path(djust.components.__file__).parent / "static/djust_components/data-table.js"
ROWS = [{"id": n, "a": "a%d" % n, "b": "b%d" % n, "c": "c%d" % n} for n in (1, 2)]
TAG = "{%% load djust_components %%}<html><body><div dj-root>{%% data_table %s %%}</div></body></html>"


def _columns(keys):
    return [{"key": key, "label": key.upper()} for key in keys]


class OwnHandlerTable(LiveView):
    """A view that keeps the order itself."""

    exposure_policy = "explicit"
    login_required = False
    template = TAG % 'rows=rows columns=columns reorderable=True reorder_event="reordered"'

    def mount(self, request, **kwargs):
        self.order = "abc"

    @event_handler
    def reordered(self, value: str = ""):
        self.order = value.replace(",", "")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        return {**context, "rows": ROWS, "columns": _columns(self.order)}


class MixinTable(DataTableMixin, LiveView):
    """``DataTableMixin`` answers the reorder."""

    exposure_policy = "explicit"
    login_required = False
    table_columns = _columns("abc")
    template = TAG % "rows=table_rows columns=table_columns reorderable=True"

    def mount(self, request, **kwargs):
        self.init_table_state()
        self.table_rows = ROWS


DRAG = """
(function (from, to) {
  const th = (key) => document.querySelector('thead th[data-col-key="' + key + '"]');
  const fire = (el, type) => {
    const event = new Event(type, {bubbles: true, cancelable: true});
    event.dataTransfer = {setData() {}};
    el.dispatchEvent(event);
  };
  const source = th(from);
  fire(source, 'dragstart'); fire(th(to), 'drop'); fire(source, 'dragend');
  return null;
})(%s, %s)
"""
TABLE = """
JSON.stringify([
  Array.from(document.querySelectorAll('thead th'), e => e.getAttribute('data-col-key')).join(''),
  ...Array.from(document.querySelectorAll('thead tr, tbody tr'),
    r => Array.from(r.children, e => e.textContent.trim()).join(' ')),
])
"""


def _shown(order):
    return [order, " ".join(order.upper())] + [
        " ".join("%s%d" % (key, n) for key in order) for n in (1, 2)
    ]


@pytest.fixture(autouse=True)
def _allow_this_module(settings):
    settings.LIVEVIEW_ALLOWED_MODULES = ["djust", __name__]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("view_class", [OwnHandlerTable, MixinTable])
@pytest.mark.parametrize(
    "drag, order", [(("a", "c"), "bca"), (("c", "a"), "cab"), (("a", "b"), "bac")]
)
async def test_a_dragged_column_lands_where_the_view_renders_it(view_class, drag, order):
    def page():
        session = SessionStore()
        session.create()
        request = RequestFactory().get("/4178/")
        request.user, request.session, request.tenant = AnonymousUser(), session, None
        return view_class.as_view()(request).content.decode(), session

    html, session = await sync_to_async(page)()
    browser = await Browser.open(html, "ws")
    try:
        socket_id, socket = await ws_connect(browser, session, LiveViewConsumer)
        await browser.eval(SCRIPT.read_text(encoding="utf-8") + "\nnull")
        assert json.loads(await browser.eval(TABLE)) == _shown("abc")
        await browser.eval(DRAG % tuple(json.dumps(key) for key in drag))
        frame = await browser.expect(
            lambda m: m["op"] == "ws_send" and json.loads(m["data"]).get("type") == "event",
            "the reorder event",
        )
        assert json.loads(frame["data"])["params"]["value"] == ",".join(order)
        await ws_forward(browser, socket_id, socket, frame)
        assert json.loads(await browser.eval(TABLE)) == _shown(order)
        await socket.disconnect()
    finally:
        await browser.close()
