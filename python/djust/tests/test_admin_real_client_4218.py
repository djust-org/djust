"""#4218 with the real client: the built ``client.js`` in jsdom, against the admin pages.

``_auto_recover_bridge`` runs the client in jsdom and relays every frame it
sends to the real server. Here its fetches are answered by the admin route
the URL names, as the person signed in, so what the page sends is exactly
what a browser on the HTTP fallback would send.
"""

from __future__ import annotations

import datetime
import json
import uuid
from typing import Any, Tuple
from urllib.parse import urlsplit

from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from django import forms
from django.conf import settings
from channels.testing import WebsocketCommunicator
from django.contrib.sessions.backends.db import SessionStore
from django.db import connection, models
from django.test import Client, RequestFactory
from django.urls import path, resolve

from djust import LiveView
from djust.admin_ext import DjustAdminSite, DjustModelAdmin
from djust.forms import ModelFormMixin

from djust.tests._auto_recover_bridge import Browser
from djust.tests.test_admin_change_form_4218 import (  # noqa: F401  (fixture)
    LIST,
    RADIO_LIST,
    REQUIRED,
    _seed,
    site_urls,
)
from djust_rentals.models import Property

pytestmark = pytest.mark.admin

TYPE = """
(function (values) {
  for (const [name, value] of Object.entries(values)) {
    const el = document.querySelector('[name="' + name + '"]');
    if (el.type === 'checkbox') { if (el.checked !== value) el.click(); continue; }
    if (el.type === 'radio') {
      document.querySelector('[name="' + name + '"][value="' + value + '"]').click();
      continue;
    }
    el.value = value;
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
  }
  return null;
})(%s)
"""

INVALID = (
    "JSON.stringify(Array.from(document.querySelectorAll('form[dj-submit] :invalid'), e => e.name))"
)

PRESS = """
(function (name) {
  const form = document.querySelector('form[dj-submit]');
  const button = name ? form.querySelector('button[type="submit"][name="' + name + '"]')
                      : form.querySelector('button[type="submit"]:not([name])');
  button.click();
  return null;
})(%s)
"""


class Admin:
    """The signed-in person: their browser session and the admin routes."""

    def __init__(self, user: Any, key: str) -> None:
        self.user, self.key = user, key

    def page(self, url: str) -> str:
        browser = Client()
        browser.cookies[settings.SESSION_COOKIE_NAME] = self.key
        response = browser.get(url)
        assert response.status_code == 200, response.status_code
        return response.content.decode()

    def post(self, url: str, fetch: dict) -> Tuple[int, str]:
        """The page POST, answered by the admin route for ``url`` (the page the client is on)."""
        headers = {
            "HTTP_" + name.upper().replace("-", "_"): value
            for name, value in (fetch.get("headers") or {}).items()
            if name.lower() != "content-type"
        }
        request = RequestFactory().post(
            url, data=fetch["body"] or "{}", content_type="application/json", **headers
        )
        request.user, request.session, request.tenant = self.user, SessionStore(self.key), None
        match = resolve(urlsplit(url).path)
        response = match.func(request, *match.args, **match.kwargs)
        return response.status_code, response.content.decode()


async def _admin(django_user_model) -> Admin:
    user = await sync_to_async(django_user_model.objects.create_superuser)("root", password="pw")
    browser = Client()
    await sync_to_async(browser.force_login)(user)
    return Admin(user, browser.cookies[settings.SESSION_COOKIE_NAME].value)


async def _answer(browser: Browser, admin: Admin, url: str) -> dict:
    """Answer the page's next POST; returns the frame the server answered."""
    fetch = await browser.expect(lambda m: m["op"] == "fetch", "the page POST")
    status, body = await sync_to_async(admin.post)(url, fetch)
    await browser.tell(op="fetch_reply", id=fetch["id"], status=status, body=body)
    return {
        "event": fetch["headers"].get("X-Djust-Event"),
        "params": json.loads(fetch["body"]),
        "status": status,
        "answer": json.loads(body),
    }


async def _save_on(admin: Admin, url: str, typed: dict, button: str | None) -> list:
    """Open ``url`` in the real client over the HTTP fallback, type, press ``button``."""
    browser = await Browser.open(await sync_to_async(admin.page)(url), "http")
    try:
        await browser.eval(TYPE % json.dumps(typed))
        invalid = await browser.eval(INVALID)
        assert invalid == "[]", "the form would not submit: %s" % invalid
        answers = []
        # Each typed field may send a validate_field before the Save; answer them all.
        await browser.eval(PRESS % json.dumps(button))
        while True:
            answer = await _answer(browser, admin, url)
            answers.append(answer)
            if answer["event"] != "validate_field":
                return answers
    finally:
        await browser.close()


def _navigation(answer: dict) -> list:
    return [
        n["path"]
        for n in answer["answer"].get("effects", [])
        if n["kind"] == "navigation" and n["action"] == "live_redirect"
    ]


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("site_urls")
async def test_add_then_continue_twice_makes_one_row(django_user_model):
    """Save and continue on the add page goes to the new row's change page, so the next Save
    edits that row (Django's behaviour): two saves, one row."""
    admin = await _admin(django_user_model)
    answers = await _save_on(
        admin, LIST + "add/", {**REQUIRED, "name": "First"}, "save_and_continue"
    )
    row = await sync_to_async(Property.objects.get)()
    assert _navigation(answers[-1]) == ["%s%d/change/" % (LIST, row.pk)], answers[-1]
    # The browser follows the navigation; the next Save is on the change page.
    await _save_on(admin, _navigation(answers[-1])[0], {"name": "Second"}, "save_and_continue")
    names = await sync_to_async(lambda: list(Property.objects.values_list("name", flat=True)))()
    assert names == ["Second"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("site_urls")
async def test_a_radio_choice_form_submits_and_saves(django_user_model):
    """A required choice field drawn as radios, and a stored zero: the form is valid as
    rendered (a lone unchecked required radio, or an emptied ``0``, blocked every Save)."""
    row = await _seed()
    await sync_to_async(Property.objects.filter(pk=row.pk).update)(bedrooms=0)
    admin = await _admin(django_user_model)
    url = "%s%d/change/" % (RADIO_LIST, row.pk)
    answers = await _save_on(admin, url, {"property_type": "condo"}, "save_and_continue")
    assert answers[-1]["event"] == "save" and answers[-1]["status"] == 200, answers[-1]
    saved = await sync_to_async(
        lambda: Property.objects.values_list("property_type", "bedrooms").get(pk=row.pk)
    )()
    assert saved == ("condo", 0)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("site_urls")
async def test_delete_with_the_real_client(django_user_model):
    row = await _seed()
    admin = await _admin(django_user_model)
    url = "%s%d/delete/" % (LIST, row.pk)
    browser = await Browser.open(await sync_to_async(admin.page)(url), "http")
    try:
        await browser.eval("document.querySelector('[dj-click^=confirm_delete]').click(); null")
        answer = await _answer(browser, admin, url)
    finally:
        await browser.close()
    assert answer["status"] == 200, answer
    assert _navigation(answer) == [LIST]
    assert not await sync_to_async(Property.objects.filter(pk=row.pk).exists)()


# --------------------------------------------------------------------------- #
# A nullable boolean, with the real client on every transport
# --------------------------------------------------------------------------- #


class Flagged(models.Model):
    name = models.CharField(max_length=50)
    maybe = models.BooleanField(null=True)

    class Meta:
        app_label = "djust_rentals"


class FlaggedAdmin(DjustModelAdmin):
    pass


FLAG_SITE = DjustAdminSite(name="real_client_4218_flags")
FLAG_SITE.register(Flagged, FlaggedAdmin)
urlpatterns = [path("x4218-flags/", FLAG_SITE.urls)]
FLAGS = "/x4218-flags/djust_rentals/flagged/"
SAVES = ("save", "save_and_continue", "save_and_add_another")


@pytest.fixture
def flag_urls(settings, transactional_db, monkeypatch):
    from djust.routing import _reset_route_map_cache
    from djust.tests import _auto_recover_bridge as bridge

    settings.ROOT_URLCONF = __name__
    settings.ALLOWED_HOSTS = ["testserver", "example.com"]
    settings.LIVEVIEW_ALLOWED_MODULES = ["djust", __name__]
    _reset_route_map_cache()
    with connection.schema_editor() as editor:
        editor.create_model(Flagged)
    # The SSE requests the bridge builds are the signed-in person's.
    original = bridge._sse_request

    def as_person(method, url, session, body=None):
        request = original(method, url, session, body)
        request.user = PERSON[0]
        return request

    monkeypatch.setattr(bridge, "_sse_request", as_person)
    yield
    with connection.schema_editor() as editor:
        editor.delete_model(Flagged)
    _reset_route_map_cache()


PERSON: list = [None]


async def _ws_mounted(browser: Browser, admin: "Admin"):
    """The page's socket, answered by the real consumer as the signed-in person."""
    from djust.tests._auto_recover_bridge import _pump_socket
    from djust.websocket import LiveViewConsumer

    connect = await browser.expect(lambda m: m["op"] == "ws_connect", "the client's socket")
    socket = WebsocketCommunicator(LiveViewConsumer.as_asgi(), "/ws/")
    socket.scope.update(session=SessionStore(admin.key), user=admin.user, tenant=None)
    assert (await socket.connect())[0]
    await browser.tell(op="ws_open", id=connect["id"])
    await _pump_socket(browser, connect["id"], socket)
    mount = await browser.expect(
        lambda m: m["op"] == "ws_send" and json.loads(m["data"]).get("type") == "mount",
        "the client's mount frame",
    )
    await socket.send_to(text_data=mount["data"])
    # Until the client has the mount (the server may take longer than a quiet window).
    for _ in range(100):
        await _pump_socket(browser, connect["id"], socket)
        if await browser.eval(
            "!!(window.djust.liveViewInstance && window.djust.liveViewInstance.viewMounted)"
        ):
            return connect["id"], socket
    raise AssertionError("the client never mounted")


async def _real_save(transport: str, admin: "Admin", url: str, typed: dict, button) -> list:
    """Open ``url`` in the real client on ``transport``, type, press ``button``.
    Returns the events the client sent, as (name, params)."""
    from djust.tests._auto_recover_bridge import SSEServer, ws_forward

    if transport == "http":
        answers = await _save_on(admin, url, typed, button)
        return [(a["event"], a["params"]) for a in answers]
    html = await sync_to_async(admin.page)(url)
    browser = await Browser.open(html, transport, "http://testserver" + url)
    sent: list = []
    try:
        if transport == "ws":
            socket_id, socket = await _ws_mounted(browser, admin)
            await browser.eval(TYPE % json.dumps(typed))
            assert await browser.eval(INVALID) == "[]"
            await browser.eval(PRESS % json.dumps(button))
            while not sent or sent[-1][0] not in SAVES:
                frame = await browser.expect(
                    lambda m: m["op"] == "ws_send" and json.loads(m["data"]).get("type") == "event",
                    "an event frame",
                )
                data = json.loads(frame["data"])
                sent.append((data["event"], data["params"]))
                await ws_forward(browser, socket_id, socket, frame)
            await socket.disconnect()
        else:
            server = SSEServer(browser, SessionStore(admin.key))
            try:
                await server.open_stream()
                await server.answer_posts(lambda body: body.get("type") == "mount")
                await browser.eval(TYPE % json.dumps(typed))
                assert await browser.eval(INVALID) == "[]"
                await browser.eval(PRESS % json.dumps(button))
                while not sent or sent[-1][0] not in SAVES:
                    body = await server.answer_posts(lambda body: body.get("type") == "event")
                    sent.append((body["event"], body["params"]))
            finally:
                await server.drop()
    finally:
        await browser.close()
    return sent


def _flag(value):
    return Flagged.objects.create(name="seed", maybe=value)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("flag_urls")
@pytest.mark.parametrize("transport", ["ws", "sse", "http"])
@pytest.mark.parametrize("stored", [True, False, None])
async def test_an_untouched_nullable_boolean_keeps_its_value(django_user_model, transport, stored):
    """Django's three-way select (Unknown / Yes / No): a Save that does not touch it keeps
    True, False and None. A checkbox saved None over a stored True."""
    admin = await _admin(django_user_model)
    PERSON[0] = admin.user
    row = await sync_to_async(_flag)(stored)
    url = "%s%d/change/" % (FLAGS, row.pk)
    sent = await _real_save(transport, admin, url, {"name": "renamed"}, "save_and_continue")
    assert sent[-1][0] == "save" and "save_and_continue" in sent[-1][1], sent
    saved = await sync_to_async(
        lambda: Flagged.objects.values_list("name", "maybe").get(pk=row.pk)
    )()
    assert saved == ("renamed", stored)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("flag_urls")
@pytest.mark.parametrize("transport", ["ws", "sse", "http"])
@pytest.mark.parametrize("choice, expected", [("true", True), ("false", False), ("unknown", None)])
async def test_each_nullable_boolean_choice_is_saved(
    django_user_model, transport, choice, expected
):
    admin = await _admin(django_user_model)
    PERSON[0] = admin.user
    start = {True: False, False: True, None: True}[expected]
    row = await sync_to_async(_flag)(start)
    url = "%s%d/change/" % (FLAGS, row.pk)
    await _real_save(transport, admin, url, {"maybe": choice}, "save_and_continue")
    assert await sync_to_async(lambda: Flagged.objects.get(pk=row.pk).maybe)() is expected


# --------------------------------------------------------------------------- #
# A Save stores what the page shows, so the page must show what is stored
# --------------------------------------------------------------------------- #


class Keeper(models.Model):
    name = models.CharField(max_length=20)

    class Meta:
        app_label = "djust_rentals"

    def __str__(self):
        return self.name


class Kept(models.Model):
    name = models.CharField(max_length=20)
    keeper = models.ForeignKey(Keeper, models.SET_NULL, null=True, blank=True)
    helpers = models.ManyToManyField(Keeper, blank=True, related_name="+")
    seen = models.DateTimeField(null=True, blank=True)
    at = models.TimeField(null=True, blank=True)
    kind = models.CharField(
        max_length=2,
        blank=True,
        choices=[("Audio", [("v", "Vinyl"), ("c", "CD")]), ("x", "Other")],
    )

    class Meta:
        app_label = "djust_rentals"


class Limited(models.Model):
    """Only keepers named "ok…" may be chosen."""

    name = models.CharField(max_length=20)
    keeper = models.ForeignKey(
        Keeper, models.SET_NULL, null=True, blank=True, limit_choices_to={"name__startswith": "ok"}
    )

    class Meta:
        app_label = "djust_rentals"


class Defaulted(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    name = models.CharField(max_length=20)
    active = models.BooleanField(default=True)
    status = models.CharField(max_length=1, choices=[("d", "Draft"), ("p", "Public")], default="p")
    note = models.TextField(default="hello", blank=True)
    count = models.IntegerField(default=0)

    class Meta:
        app_label = "djust_rentals"


class Stock(models.Model):
    name = models.CharField(max_length=20)
    left = models.IntegerField(null=True, blank=True)
    price = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)

    class Meta:
        app_label = "djust_rentals"


STORED_SITE = DjustAdminSite(name="real_client_stored")
for _model in (Kept, Limited, Defaulted):
    STORED_SITE.register(_model, DjustModelAdmin)


class StockForm(forms.ModelForm):
    class Meta:
        model = Stock
        fields = ["name", "left", "price"]


class StockEdit(ModelFormMixin[Stock], LiveView):
    exposure_policy = "explicit"
    login_required = False
    model = Stock
    form_class = StockForm
    template = (
        "{% load live_tags %}<html><body><div dj-root>"
        '<form dj-submit="submit_form">{% live_form view %}<button type="submit">Save</button></form>'
        "</div></body></html>"
    )

    def get_queryset(self):
        return Stock.objects.all()

    def has_object_permission(self, request, obj):
        return True

    def form_valid(self, form):
        self.object = form.save()


class ThemedStockEdit(StockEdit):
    """The same form, each field drawn by a theming tag."""

    template = (
        "{% load theme_components %}<html><body><div dj-root>"
        '<form dj-submit="submit_form">'
        '{% theme_input "name" value=form_data.name %}'
        '{% theme_input "left" type="number" value=form_data.left %}'
        '{% theme_textarea "price" value=form_data.price %}'
        '<button type="submit">Save</button></form>'
        "</div></body></html>"
    )


urlpatterns += [
    path("stored/", STORED_SITE.urls),
    path("stock/<int:pk>/", StockEdit.as_view()),
    path("themed-stock/<int:pk>/", ThemedStockEdit.as_view()),
]
STORED_MODELS = (Keeper, Kept, Limited, Defaulted, Stock)


@pytest.fixture
def stored_urls(flag_urls):
    with connection.schema_editor() as editor:
        for model in STORED_MODELS:
            editor.create_model(model)
    yield
    with connection.schema_editor() as editor:
        for model in reversed(STORED_MODELS):
            editor.delete_model(model)


def _change_url(row) -> str:
    return "/stored/djust_rentals/%s/%s/change/" % (row._meta.model_name, row.pk)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("stored_urls")
async def test_an_untouched_save_keeps_related_rows_past_the_first_hundred(django_user_model):
    """The select offers 100 rows; the row's own foreign key and many-to-many members past
    them were not options, so the browser submitted nothing for them."""

    def seed():
        Keeper.objects.bulk_create(Keeper(name="K%d" % i) for i in range(150))
        keepers = list(Keeper.objects.order_by("pk"))
        row = Kept.objects.create(name="seed", keeper=keepers[149])
        row.helpers.set([keepers[3], keepers[140]])
        return row, keepers

    row, keepers = await sync_to_async(seed)()
    admin = await _admin(django_user_model)
    await _save_on(admin, _change_url(row), {"name": "renamed"}, "save_and_continue")

    def saved():
        fresh = Kept.objects.get(pk=row.pk)
        return fresh.name, fresh.keeper_id, set(fresh.helpers.values_list("pk", flat=True))

    assert await sync_to_async(saved)() == (
        "renamed",
        keepers[149].pk,
        {keepers[3].pk, keepers[140].pk},
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("stored_urls")
async def test_an_untouched_save_keeps_the_seconds(django_user_model):
    seen = datetime.datetime(2024, 1, 2, 3, 4, 56, tzinfo=datetime.timezone.utc)
    at = datetime.time(7, 8, 9)
    row = await sync_to_async(Kept.objects.create)(name="seed", seen=seen, at=at)
    admin = await _admin(django_user_model)
    await _save_on(admin, _change_url(row), {"name": "renamed"}, "save_and_continue")
    saved = await sync_to_async(Kept.objects.values_list("name", "seen", "at").get)(pk=row.pk)
    assert saved == ("renamed", seen, at)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("stored_urls")
async def test_a_stored_value_the_field_no_longer_accepts_is_not_dropped(django_user_model):
    """``limit_choices_to`` decides what is offered. A stored value outside it stays selected,
    and the Save names it instead of clearing it; the same Save succeeds with a value allowed."""

    def seed():
        Keeper.objects.create(name="other")
        old, ok = Keeper.objects.create(name="old"), Keeper.objects.create(name="ok1")
        return Limited.objects.create(name="seed", keeper=old), ok

    row, ok = await sync_to_async(seed)()
    admin = await _admin(django_user_model)
    url = _change_url(row)
    page = await sync_to_async(admin.page)(url)
    assert ">old</option>" in page and ">ok1</option>" in page and ">other</option>" not in page
    read = sync_to_async(lambda: Limited.objects.values_list("name", "keeper").get(pk=row.pk))
    await _save_on(admin, url, {"name": "renamed"}, "save_and_continue")
    assert await read() == ("seed", row.keeper_id)
    await _save_on(admin, url, {"name": "renamed", "keeper": str(ok.pk)}, "save_and_continue")
    assert await read() == ("renamed", ok.pk)


@pytest.mark.django_db
@pytest.mark.usefixtures("stored_urls")
def test_a_key_no_column_can_hold_does_not_empty_the_options():
    from djust.admin_ext.forms import AdminFormMixin

    ok = Keeper.objects.create(name="ok1")
    page = AdminFormMixin.__new__(AdminFormMixin)
    page._model, page.object = Limited, Limited.objects.create(name="seed", keeper=ok)
    page._form_instance, page.form_data = None, {"keeper": "9" * 400}
    form = forms.modelform_factory(Limited, fields=["keeper"])()
    with patch.object(AdminFormMixin, "form_instance", form, create=True):
        assert page.get_field_options("keeper") == [{"value": str(ok.pk), "label": "ok1"}]


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("stored_urls")
@pytest.mark.parametrize("typed, kind", [({}, "v"), ({"kind": "c"}, "c"), ({"kind": ""}, "")])
async def test_grouped_choices_are_kept_and_can_be_chosen(django_user_model, typed, kind):
    row = await sync_to_async(Kept.objects.create)(name="seed", kind="v")
    admin = await _admin(django_user_model)
    page = await sync_to_async(admin.page)(_change_url(row))
    select = page[page.index('<select name="kind"') :].split("</select>")[0]
    assert '<optgroup label="Audio">' in select and select.count('<option value=""') == 1
    await _save_on(admin, _change_url(row), {"name": "renamed", **typed}, "save_and_continue")
    saved = await sync_to_async(Kept.objects.values_list("name", "kind").get)(pk=row.pk)
    assert saved == ("renamed", kind)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("stored_urls")
@pytest.mark.parametrize("transport", ["ws", "sse", "http"])
async def test_an_add_page_saves_the_model_defaults(django_user_model, transport):
    """Only the name is typed: every other field, the UUID key included, is stored with the
    default the page showed."""
    admin = await _admin(django_user_model)
    PERSON[0] = admin.user
    url = "/stored/djust_rentals/defaulted/add/"
    await _real_save(transport, admin, url, {"name": "new"}, "save_and_add_another")
    row = await sync_to_async(Defaulted.objects.get)()
    assert (row.name, row.active, row.status, row.note, row.count) == ("new", True, "p", "hello", 0)
    assert isinstance(row.pk, uuid.UUID)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("stored_urls")
async def test_an_add_page_default_can_be_changed(django_user_model):
    admin = await _admin(django_user_model)
    typed = {"name": "new", "active": False, "status": "d", "note": "", "count": "4"}
    url = "/stored/djust_rentals/defaulted/add/"
    await _save_on(admin, url, typed, "save_and_add_another")
    row = await sync_to_async(Defaulted.objects.get)()
    assert (row.active, row.status, row.note, row.count) == (False, "d", "", 4)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("stored_urls")
@pytest.mark.parametrize("page", ["stock", "themed-stock"])
@pytest.mark.parametrize("left, price", [(0, "0.00"), (None, None)])
async def test_a_stored_zero_survives_an_untouched_save(django_user_model, page, left, price):
    """``{% live_form %}`` and the theming field tags drew a stored 0 as an empty input, which
    saved NULL. A NULL still is an empty input."""
    row = await sync_to_async(Stock.objects.create)(name="seed", left=left, price=price)
    admin = await _admin(django_user_model)
    await _save_on(admin, "/%s/%d/" % (page, row.pk), {"name": "renamed"}, None)
    saved = await sync_to_async(Stock.objects.values_list("name", "left", "price").get)(pk=row.pk)
    assert saved[:2] == ("renamed", left)
    assert (saved[2] if saved[2] is None else "%.2f" % saved[2]) == price
