"""Audio authoring, scope, bounds and template safety."""

import json

import pytest
from django.template import Context, Template
from django.test import override_settings
from djust import LiveView
from djust.audio import AudioMixin, Sound, SoundBank
from djust.tests._frames import effects_of


class ContextBase(LiveView):
    """A view whose context carries ``audio_banks``, which the mixin must withhold."""

    exposure_policy = "explicit"
    template = "<div dj-root>{% load live_tags %}{% djust_audio %}</div>"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["audio_banks"] = self.audio_banks
        return context


class View(AudioMixin, ContextBase):
    audio_banks = {"test": SoundBank({"eat": Sound("sound/eat.wav", volume=0.4)})}


class TickView(AudioMixin, LiveView):
    exposure_policy = "explicit"
    template = "<div dj-root>tick</div>"
    audio_banks = View.audio_banks

    def handle_tick(self):
        self.play_sound("test", "eat")


def mounted():
    view = View()
    view._websocket_session_id = "test-session"
    view._audio_ready = True
    return view


@pytest.mark.parametrize("value", [-1, 2, float("nan"), float("inf"), True, "0.5"])
def test_volume_rejects_invalid(value):
    with pytest.raises(ValueError):
        Sound("eat.wav", volume=value)


@pytest.mark.parametrize("path", ["", "../secret", "/outside", "https://example.com/x", "a\\b"])
def test_sound_requires_static_path(path):
    with pytest.raises(ValueError):
        Sound(path)


def test_bank_is_immutable_and_bounded():
    values = {"eat": Sound("eat.wav")}
    bank = SoundBank(values)
    values.clear()
    assert "eat" in bank.sounds
    with pytest.raises(TypeError):
        bank.sounds["oops"] = Sound("oops.wav")
    for count in (0, 9, True):
        with pytest.raises(ValueError):
            SoundBank({"eat": Sound("eat.wav")}, max_voices=count)


def test_audio_cues_are_scoped_ordered_and_drained():
    a, b = mounted(), mounted()
    a.play_sounds("test", [{"sound": "eat", "id": "1"}, {"sound": "eat", "id": "2"}])
    events = a._drain_push_events()
    assert events[0][0] == "djust:audio"
    payload = events[0][1]
    assert [e["id"] for e in payload["events"]] == ["1", "2"]
    assert payload["scope"] == a._audio_scope != b._audio_scope
    assert a._drain_push_events() == b._drain_push_events() == []


def test_prerender_does_not_queue_and_bad_inputs_fail():
    view = View()
    view.play_sound("test", "eat")
    assert not view._drain_push_events()
    for bank, sound in [("missing", "eat"), ("test", "missing")]:
        with pytest.raises(ValueError):
            view.play_sound(bank, sound)
    with pytest.raises(ValueError):
        view.play_sounds("test", [{"sound": "eat", "id": "x" * 129}])


def test_queue_has_a_per_turn_cap_and_stop_coalesces():
    view = mounted()
    for i in range(100):
        view.play_sound("test", "eat", event_id=str(i))
    view.stop_sounds("test")
    view.stop_sounds("test")
    events = view._drain_push_events()
    assert len(events) == 33
    assert events[-1][1]["op"] == "stop"
    with pytest.raises(ValueError):
        view.play_sounds("test", ({"sound": "eat", "id": str(i)} for i in range(33)))


@override_settings(STATIC_URL="/static/")
def test_manifest_and_controls_are_escaped_without_executable_inline_script():
    view = mounted()
    view.audio_banks = {"test": SoundBank({"eat": Sound('sound/"<bad>.wav')})}
    context = view.get_context_data()
    assert "audio_banks" not in context
    manifest = json.loads(context["djust_audio_manifest"])
    assert manifest["scope"] == view._audio_scope
    html = Template("{% load live_tags %}{% djust_audio %}").render(Context(context))
    assert "<script" not in html
    assert "<bad>" not in html
    assert "data-audio-src" not in html
    assert "data-audio-css" not in html
    assert 'dj-update="ignore"' in html


def test_private_audio_epoch_and_cursors_never_persist():
    from djust.testing import persisted_state

    class RealView(AudioMixin, LiveView):
        exposure_policy = "explicit"

    view = RealView()
    view._audio_cursor = 42
    view._kept_cursor = 7  # the control: an application private attribute is saved
    view._user_private_keys = {"_audio_scope", "_audio_cursor", "_kept_cursor"}
    saved = persisted_state(view)
    assert saved.automatic_private == {"_kept_cursor": 7}
    assert "_audio_scope" not in saved.names and "_audio_cursor" not in saved.names
    from djust._internal.state.automatic_state import _Names

    names = _Names(view)
    assert not names.private("_audio_scope") and not names.private("_audio_cursor")
    assert names.private("_kept_cursor")  # the control: the rule still saves an ordinary one


def test_connected_mount_cues_are_discarded_before_first_render():
    view = View()
    view._websocket_session_id = "connected"
    view.play_sound("test", "eat")
    assert view._drain_push_events() == []
    view.get_context_data()
    view.play_sound("test", "eat")
    assert len(view._drain_push_events()) == 1


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_tick_with_audio_only_flushes_without_rendering():
    from djust.tests._live_session import amount_on_consumer
    from djust.websocket import LiveViewConsumer

    consumer = LiveViewConsumer()
    sent = []

    async def capture(payload, *args, **kwargs):
        sent.append(payload)

    consumer.send_json = capture
    with override_settings(LIVEVIEW_ALLOWED_MODULES=[__name__]):
        view = await amount_on_consumer(consumer, f"{__name__}.TickView")
        view._audio_ready = True
        sent.clear()
        assert await consumer._tick_once() is False
    assert len(sent) == 1
    assert effects_of(sent[0])[0]["event"] == "djust:audio"


@pytest.mark.asyncio
async def test_ws_and_sse_transports_preserve_scope_and_batch():
    import asyncio
    from unittest.mock import AsyncMock

    from djust.runtime import SSESessionTransport, ViewRuntime, WSConsumerTransport
    from djust.sse import SSESession

    for kind in ("ws", "sse"):
        view = mounted()
        view.play_sounds("test", [{"sound": "eat", "id": "one"}, {"sound": "eat", "id": "two"}])
        if kind == "sse":
            session = SSESession("audio-test")
            transport = SSESessionTransport(session)
        else:
            consumer = AsyncMock()
            transport = WSConsumerTransport(consumer)
        runtime = ViewRuntime(transport)
        runtime.view_instance = view
        await runtime._send_effects("tick", kinds=("push_event",))
        await asyncio.sleep(0)
        frame = (
            session.queue.get_nowait() if kind == "sse" else consumer.send_json.call_args.args[0]
        )
        [frame] = effects_of(frame)  # one effects-only render frame (#3658)
        assert frame["payload"]["scope"] == view._audio_scope
        assert [item["id"] for item in frame["payload"]["events"]] == ["one", "two"]
        assert not view._drain_push_events()


def test_asset_check_reports_missing_static_files(monkeypatch):
    from djust.checks import audio as checks

    monkeypatch.setattr(checks, "_routed_liveview_classes", lambda: iter([View]))
    monkeypatch.setattr(checks.finders, "find", lambda path: None)
    assert [message.id for message in checks.check_audio(None)] == ["djust.audio.W001"]
    monkeypatch.setattr(checks.finders, "find", lambda path: "/resolved/eat.wav")
    assert checks.check_audio(None) == []


def test_manifest_resolves_through_static_storage(monkeypatch):
    import djust.audio as audio

    monkeypatch.setattr(audio, "static", lambda path: "/static/eat.abc123.wav")
    manifest = json.loads(mounted().get_context_data()["djust_audio_manifest"])
    assert manifest["banks"]["test"]["sounds"]["eat"]["url"] == "/static/eat.abc123.wav"


def test_manifest_is_built_once_per_view_not_per_render(monkeypatch):
    from djust import audio

    calls = []
    monkeypatch.setattr(audio, "static", lambda path: calls.append(path) or f"/s/{path}")
    view = mounted()
    first = view.get_context_data()["djust_audio_manifest"]
    for _ in range(5):
        assert view.get_context_data()["djust_audio_manifest"] is first
    assert calls == ["sound/eat.wav"]
    # Another view has its own scope, so its own manifest.
    other = mounted().get_context_data()["djust_audio_manifest"]
    assert json.loads(other)["scope"] != json.loads(first)["scope"]


def test_manifest_follows_a_changed_bank_or_origins(monkeypatch):
    view = mounted()
    first = json.loads(view.get_context_data()["djust_audio_manifest"])
    view.audio_banks = {"test": SoundBank({"ping": Sound("sound/ping.wav")})}
    swapped = json.loads(view.get_context_data()["djust_audio_manifest"])
    assert (
        list(swapped["banks"]["test"]["sounds"])
        == ["ping"]
        != list(first["banks"]["test"]["sounds"])
    )
    with override_settings(DJUST_AUDIO_STATIC_ORIGINS=["https://cdn.example.com"]):
        assert json.loads(view.get_context_data()["djust_audio_manifest"])["origins"] == [
            "https://cdn.example.com"
        ]


def test_an_invalid_bank_swapped_in_is_still_rejected():
    view = mounted()
    view.get_context_data()
    view.audio_banks = {"test": "not a bank"}
    with pytest.raises(TypeError):
        view.get_context_data()


def test_the_manifest_cache_is_never_persisted():
    from djust.testing import persisted_state

    class RealView(AudioMixin, LiveView):
        exposure_policy = "explicit"
        audio_banks = View.audio_banks

    view = RealView()
    view.get_context_data()
    assert hasattr(view, "_audio_manifest_cache")
    view._user_private_keys = {"_audio_manifest_cache"}
    assert "_audio_manifest_cache" not in persisted_state(view).names


@override_settings(STATIC_URL="/static/")
def test_the_native_tag_matches_the_django_tag_byte_for_byte():
    """The Rust engine renders ``{% djust_audio %}`` natively (no Python call
    per render); the Django engine keeps the ``simple_tag``. Same markup, same
    escaping, including a manifest that needs every escape."""
    from djust._rust import RustLiveView

    view = mounted()
    view.audio_banks = {"test": SoundBank({"eat": Sound('sound/it\'s_<&>"eat".wav')})}
    context = view.get_context_data()
    django_html = Template("{% load live_tags %}{% djust_audio %}").render(Context(context))
    rust = RustLiveView("<div>{% djust_audio %}</div>")
    rust.update_state({"djust_audio_manifest": context["djust_audio_manifest"]})
    rust_html = rust.render()
    assert rust_html == f"<div>{django_html}</div>"
    assert "<&>" not in rust_html


def test_the_native_tag_without_audio_mixin_fails_loudly():
    from djust._rust import RustLiveView

    with pytest.raises(Exception, match="AudioMixin"):
        RustLiveView("<div>{% djust_audio %}</div>").render()
