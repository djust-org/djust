"""The first socket mount does not send the page the browser already shows.

The page GET names its render with a token; the client echoes it while its DOM
still has that render's shape, after writing the ids a fresh render would carry.
"""

from __future__ import annotations

import json
import re

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth.models import Group
from django.urls import path

from djust import LiveView, event_handler, state
from djust._internal.render import render_digest as _render_digest
from djust.testing import open_live_page

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.asyncio]


class Page(LiveView):
    template = (
        "<div dj-root><ul>{% for g in groups %}<li id='r{{ g.id }}'>{{ g.name }}</li>{% endfor %}"
        "</ul><form>{% csrf_token %}</form><b class='n'>{{ n }}</b></div>"
    )
    n = state(0)

    def get_context_data(self, **kwargs):
        return {**super().get_context_data(**kwargs), "groups": Group.objects.order_by("id")}

    @event_handler()
    def bump(self, **kwargs):
        self.n += 1


class Script(Page):
    template = "<div dj-root><b>{{ n }}</b><script>1</script></div>"


class Appends(Page):
    template = "<div dj-root><ul dj-update='append' id='u'><li id='a'>{{ n }}</li></ul></div>"


class Ignored(Page):
    template = "<div dj-root><ul dj-update='ignore' id='u'><li id='a'>{{ n }}</li></ul></div>"


class Other(Page):
    pass


urlpatterns = [
    path("page/", Page.as_view()),
    path("script/", Script.as_view()),
    path("appends/", Appends.as_view()),
    path("ignored/", Ignored.as_view()),
    path("other/", Other.as_view()),
]


@pytest.fixture(autouse=True)
def _setup(settings):
    settings.ROOT_URLCONF = __name__
    settings.ALLOWED_HOSTS = ["*"]
    settings.LIVEVIEW_ALLOWED_MODULES = [__name__]


def _elements(html):
    root = html[html.index("<div dj-root") :]
    root = root[: root.index("</div>")]
    return len(re.findall(r"<[a-z]", root)) - 1


async def _connect(url="/page/", token=None, elements=None, between=None):
    """Mount as the browser does: the page GET's token and element count echoed."""
    page = await sync_to_async(open_live_page)(url)
    plain = page.mount_frame

    def mount_frame(*args, **kwargs):
        return {
            **plain(*args, **kwargs),
            "render_digest": token or page.render_digest,
            "render_elements": _elements(page.html) if elements is None else elements,
        }

    page.mount_frame = mount_frame
    if between is not None:
        await sync_to_async(between)()
    return await page.connect()


async def _groups(count=70):
    await sync_to_async(
        lambda: Group.objects.bulk_create(Group(name="g%d" % i) for i in range(count))
    )()


async def test_the_same_render_is_not_sent_again():
    await _groups()
    live = await _connect()
    assert live.mount["type"] == "mount" and live.mount["unchanged"] is True
    assert "html" not in live.mount and "g69" not in json.dumps(live.mount)
    # The patches to come address the ids the client wrote.
    answer = await live.send_event("bump")
    (patch,) = answer["patches"]
    # ul, 70 li, form, its input, then the b: the 74th element.
    assert patch["type"] == "SetText"
    assert _render_digest._to_base62(74) in (patch.get("d"), patch.get("parent_d"))
    await live.close()


async def test_a_row_added_since_is_sent():
    await _groups(2)
    live = await _connect(between=lambda: Group.objects.create(name="late"))
    assert "late" in live.mount["html"] and "unchanged" not in live.mount
    await live.close()


@pytest.mark.parametrize("token", ["x", "A" * 22 + "." + "0" * 16, 7, {"a": 1}, "é" * 39], ids=str)
async def test_a_token_that_is_not_the_renders_gets_the_page(token):
    live = await _connect(token=token)
    assert "html" in live.mount and "unchanged" not in live.mount
    await live.close()


@pytest.mark.parametrize("elements", [1, 99, "4", None, [4]], ids=str)
async def test_another_number_of_elements_gets_the_page(elements):
    live = await _connect(elements=-1 if elements is None else elements)
    assert "html" in live.mount and "unchanged" not in live.mount
    await live.close()


@pytest.mark.parametrize("url", ["/script/", "/appends/", "/ignored/"])
async def test_what_the_client_must_receive_is_sent(url):
    live = await _connect(url)
    assert "html" in live.mount and "unchanged" not in live.mount
    await live.close()


async def test_a_token_of_another_page_gets_the_page():
    other = await sync_to_async(open_live_page)("/other/")
    live = await _connect(token=other.render_digest)
    assert "html" in live.mount and "unchanged" not in live.mount
    await live.close()


async def test_a_client_that_sends_no_token_gets_the_page():
    page = await sync_to_async(open_live_page)("/page/")
    live = await page.connect()
    assert "html" in live.mount and "unchanged" not in live.mount
    await live.close()
