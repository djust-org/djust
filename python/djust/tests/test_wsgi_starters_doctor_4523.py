"""End-to-end tests for GA-9 (#4523):
1. ``djust doctor --prod`` (both ``manage.py djust_doctor --prod`` and ``djust doctor --prod`` CLI)
   auditing DJUST_CONFIG, Redis reachability/timeouts, DJUST_ALLOWED_ORIGINS, proxy WS headers,
   CSP, session engine, and Django Tasks worker readiness — plus WSGI HTTP-only mode.
2. Curated 2.0 starter kits (``djust new --template <name>``: ``minimal-wsgi``, ``saas``,
   ``ai-chat``, ``crud-generic``) passing ``manage.py check --deploy``, ``manage.py djust_audit``,
   ``manage.py djust_audit --ast --strict``, and live HTTP/event smoke tests.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import override_settings

from djust.cli import cmd_doctor, main
from djust.management.commands.djust_doctor import (
    _CheckResult,
    check_asgi_configured,
    check_channel_layers,
    check_prod_csp,
    check_prod_djust_config,
    check_prod_origins,
    check_prod_proxy_headers,
    check_prod_redis,
    check_prod_session_engine,
    check_prod_tasks_worker,
)
from djust.scaffolding import generator
from djust.scaffolding.starters import STARTER_TEMPLATES

# ---------------------------------------------------------------------------
# 1. djust doctor --prod checks & WSGI HTTP-only awareness
# ---------------------------------------------------------------------------


def test_doctor_wsgi_http_only_mode_marks_asgi_and_channels_as_info():
    from djust.checks.configuration import check_configuration

    with override_settings(
        DJUST_CONFIG={"use_websocket": False},
        ASGI_APPLICATION=None,
        CHANNEL_LAYERS={},
    ):
        assert check_asgi_configured().status == _CheckResult.INFO
        assert check_channel_layers().status == _CheckResult.INFO
        assert check_prod_redis().status == _CheckResult.INFO
        # System checks C001/C002 must not fail Day-1 WSGI apps either (#4523).
        check_ids = {m.id for m in check_configuration(None)}
        assert "djust.C001" not in check_ids
        assert "djust.C002" not in check_ids


def test_prod_djust_config_flags_debug_insecure_secret_and_unknown_key(monkeypatch):
    from django.conf import settings

    with override_settings(
        DEBUG=True,
        SECRET_KEY="django-insecure-test-key",
        LIVEVIEW_ALLOWED_MODULES=[],
    ):
        # Bypass setting_changed signal to simulate an unvalidated typo dict in settings.
        monkeypatch.setattr(
            settings,
            "DJUST_CONFIG",
            {"use_webscoket": False, "STATE_BACKEND": "bogus"},
            raising=False,
        )
        res = check_prod_djust_config()
    assert res.status == _CheckResult.FAIL
    assert "DEBUG=True" in res.detail
    assert "SECRET_KEY" in res.detail
    assert "STATE_BACKEND" in res.detail
    assert "use_webscoket" in res.detail

    with override_settings(
        DEBUG=False,
        SECRET_KEY="x" * 50,
        DJUST_CONFIG={"use_websocket": False, "http_fallback_patches": True},
        LIVEVIEW_ALLOWED_MODULES=["myapp.views"],
    ):
        ok_res = check_prod_djust_config()
    assert ok_res.status == _CheckResult.OK
    assert "HTTP-only/WSGI" in ok_res.message


def test_prod_redis_checks_reachability_and_socket_timeout():
    # InMemoryChannelLayer in ASGI prod warns.
    with override_settings(
        DJUST_CONFIG={"use_websocket": True},
        CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
    ):
        warn_mem = check_prod_redis()
    assert warn_mem.status == _CheckResult.WARN
    assert "InMemoryChannelLayer" in warn_mem.detail

    # RedisChannelLayer without socket_timeout > 5 warns even when ping succeeds.
    mock_redis_mod = MagicMock()
    with (
        override_settings(
            DJUST_CONFIG={"use_websocket": True},
            CHANNEL_LAYERS={
                "default": {
                    "BACKEND": "channels_redis.core.RedisChannelLayer",
                    "CONFIG": {"hosts": ["redis://:secret@redis.internal:6379/0"]},
                }
            },
        ),
        patch.dict("sys.modules", {"redis": mock_redis_mod}),
    ):
        warn_timeout = check_prod_redis()
    assert warn_timeout.status == _CheckResult.WARN
    assert "socket_timeout" in warn_timeout.detail
    assert "secret" not in warn_timeout.detail

    # RedisChannelLayer with socket_timeout=20 and reachable Redis passes.
    with (
        override_settings(
            DJUST_CONFIG={
                "use_websocket": True,
                "STATE_BACKEND": "redis",
                "REDIS_URL": "redis://:pw@cache:6379/1",
            },
            CHANNEL_LAYERS={
                "default": {
                    "BACKEND": "channels_redis.core.RedisChannelLayer",
                    "CONFIG": {
                        "hosts": [
                            {"address": "redis://:pw@redis.internal:6379/0", "socket_timeout": 20}
                        ]
                    },
                }
            },
        ),
        patch.dict("sys.modules", {"redis": mock_redis_mod}),
    ):
        ok_redis = check_prod_redis()
    assert ok_redis.status == _CheckResult.OK
    assert "pw" not in ok_redis.message

    # Unreachable Redis fails with password redacted.
    mock_redis_mod.from_url.return_value.ping.side_effect = ConnectionError("refused")
    with (
        override_settings(
            DJUST_CONFIG={"use_websocket": True},
            CHANNEL_LAYERS={
                "default": {
                    "BACKEND": "channels_redis.core.RedisChannelLayer",
                    "CONFIG": {
                        "hosts": [
                            {"address": "redis://:pw@redis.internal:6379/0", "socket_timeout": 20}
                        ]
                    },
                }
            },
        ),
        patch.dict("sys.modules", {"redis": mock_redis_mod}),
    ):
        fail_redis = check_prod_redis()
    assert fail_redis.status == _CheckResult.FAIL
    assert "pw" not in fail_redis.detail


def test_prod_origins_and_proxy_headers():
    with override_settings(
        ALLOWED_HOSTS=["*"],
        DJUST_TRUSTED_PROXIES=None,
        SECURE_PROXY_SSL_HEADER=None,
        DJUST_ALLOWED_ORIGINS=["not-an-origin"],
        DJUST_ALLOW_MISSING_ORIGIN=True,
    ):
        res = check_prod_origins()
    assert res.status == _CheckResult.FAIL
    assert "ALLOWED_HOSTS" in res.detail
    assert "Malformed origin" in res.detail

    with override_settings(
        ALLOWED_HOSTS=["app.example.com"],
        DJUST_ALLOWED_ORIGINS=["https://app.example.com"],
        DJUST_ALLOW_MISSING_ORIGIN=False,
    ):
        ok = check_prod_origins()
    assert ok.status == _CheckResult.OK

    with override_settings(
        ALLOWED_HOSTS=["*"],
        USE_X_FORWARDED_HOST=True,
        SECURE_PROXY_SSL_HEADER="bad",
    ):
        bad_proxy = check_prod_proxy_headers()
    assert bad_proxy.status == _CheckResult.FAIL
    assert "USE_X_FORWARDED_HOST" in bad_proxy.detail
    assert "malformed" in bad_proxy.detail

    with override_settings(
        ALLOWED_HOSTS=["app.example.com"],
        USE_X_FORWARDED_HOST=False,
        SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
        DJUST_CONFIG={"use_websocket": False},
    ):
        ok_proxy = check_prod_proxy_headers()
    assert ok_proxy.status == _CheckResult.OK


def test_prod_csp_check():
    with override_settings(
        MIDDLEWARE=["django.middleware.security.SecurityMiddleware"],
        CONTENT_SECURITY_POLICY=None,
        SECURE_CSP=None,
        SECURE_CSP_REPORT_ONLY=None,
    ):
        warn_none = check_prod_csp()
    assert warn_none.status == _CheckResult.WARN

    with override_settings(
        CONTENT_SECURITY_POLICY={"DIRECTIVES": {"script-src": ["'self'", "'unsafe-eval'"]}},
    ):
        warn_eval = check_prod_csp()
    assert warn_eval.status == _CheckResult.WARN
    assert "unsafe-eval" in warn_eval.detail

    with override_settings(
        CONTENT_SECURITY_POLICY={
            "DIRECTIVES": {"default-src": ["'self'"], "script-src": ["'self'"]}
        },
    ):
        ok_csp = check_prod_csp()
    assert ok_csp.status == _CheckResult.OK


def test_prod_session_engine_and_tasks_worker():
    with override_settings(
        SESSION_ENGINE="django.contrib.sessions.backends.signed_cookies",
        SESSION_COOKIE_SECURE=False,
    ):
        fail_cookie = check_prod_session_engine()
    assert fail_cookie.status == _CheckResult.FAIL

    with override_settings(
        SESSION_ENGINE="django.contrib.sessions.backends.db",
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
    ):
        ok_db = check_prod_session_engine()
    assert ok_db.status == _CheckResult.OK

    # Missing django_tasks_db in INSTALLED_APPS when DatabaseBackend is set fails.
    with override_settings(
        INSTALLED_APPS=["djust"],
        TASKS={"default": {"BACKEND": "django_tasks_db.DatabaseBackend"}},
    ):
        fail_tasks = check_prod_tasks_worker()
    assert fail_tasks.status == _CheckResult.FAIL
    assert "django_tasks_db" in fail_tasks.message

    # Unimportable backend fails.
    with override_settings(
        TASKS={"default": {"BACKEND": "nonexistent_tasks_pkg.Backend"}},
    ):
        fail_import = check_prod_tasks_worker()
    assert fail_import.status == _CheckResult.FAIL

    # Importable custom backend succeeds.
    with override_settings(
        TASKS={"default": {"BACKEND": "djust.live_tasks.LiveTaskMixin"}},
    ):
        ok_tasks = check_prod_tasks_worker()
    assert ok_tasks.status == _CheckResult.OK


def test_doctor_command_prod_json_and_cli_entry(monkeypatch):
    out = StringIO()
    try:
        call_command("djust_doctor", "--prod", "--json", stdout=out, stderr=StringIO())
    except SystemExit as exc:
        assert exc.code in (0, 1, 2)
    payload = json.loads(out.getvalue())
    names = {c["name"] for c in payload["checks"]}
    assert {
        "prod_djust_config",
        "prod_redis",
        "prod_origins",
        "prod_proxy_headers",
        "prod_csp",
        "prod_session_engine",
        "prod_tasks_worker",
    }.issubset(names)

    # CLI entry ``djust doctor --check prod_session_engine --json`` delegates cleanly.
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", os.environ["DJANGO_SETTINGS_MODULE"])
    rc = cmd_doctor(["--check", "prod_session_engine", "--quiet"])
    assert rc in (0, 1, 2)


def test_cli_new_rejects_unknown_or_conflicting_template(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="Unknown template"):
        generator.generate_project(
            "badtpl", target_dir=str(tmp_path), auto_setup=False, template="unknown-kit"
        )
    with pytest.raises(ValueError, match="cannot be combined"):
        generator.generate_project(
            "conflict",
            target_dir=str(tmp_path),
            auto_setup=False,
            template="minimal-wsgi",
            bare=True,
        )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys, "argv", ["djust", "new", "cliwsgi", "--template", "minimal-wsgi", "--no-setup"]
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    assert (tmp_path / "cliwsgi" / "cliwsgi" / "views.py").exists()


# ---------------------------------------------------------------------------
# 2. Curated 2.0 starter kits: check --deploy, djust_audit, and smoke tests
# ---------------------------------------------------------------------------

_SMOKE_SCRIPTS = {
    "minimal-wsgi": """
import json, os, re, django
os.environ["DJANGO_SETTINGS_MODULE"] = "%(app)s.settings"
django.setup()
from django.core.management import call_command
call_command("migrate", verbosity=0)
from django.test import Client
from djust._internal.transport.protocol import PROTOCOL_HEADER, PROTOCOL_VERSION
c = Client()
r = c.get("/")
assert r.status_code == 200, r.status_code
html = r.content.decode()
assert "dj-root" in html and "WSGI" in html
tab = re.search(r'<meta name="djust-tab" content="([^"]+)"', html).group(1)
hdrs = {"X-Djust-Tab": tab, PROTOCOL_HEADER: str(PROTOCOL_VERSION)}
p1 = c.post("/", data=json.dumps({"event": "increment", "params": {}}),
            content_type="application/json", headers=hdrs)
assert p1.status_code == 200, p1.content
p2 = c.post("/", data=json.dumps({"event": "add_item", "params": {"label": "Ship WSGI"}}),
            content_type="application/json", headers=hdrs)
assert p2.status_code == 200 and "Ship WSGI" in json.dumps(p2.json()), p2.content
print("SMOKE_OK minimal-wsgi")
""",
    "saas": """
import json, os, re, django
os.environ["DJANGO_SETTINGS_MODULE"] = "%(app)s.settings"
django.setup()
from django.core.management import call_command
call_command("migrate", verbosity=0)
from django.contrib.auth import get_user_model
from django.test import Client
from djust._internal.transport.protocol import PROTOCOL_HEADER, PROTOCOL_VERSION
c = Client()
landing = c.get("/")
assert landing.status_code == 200 and "dj-root" in landing.content.decode()
# Protected dashboard redirects anonymous visitors to /login/.
anon_dash = c.get("/dashboard/")
assert anon_dash.status_code == 302 and "/login/" in anon_dash["Location"]
# Create user & verify workspace-scoped project creation.
User = get_user_model()
alice = User.objects.create_user(username="alice", password="strong-password-123")
bob = User.objects.create_user(username="bob", password="strong-password-123")
c.force_login(alice)
dash = c.get("/dashboard/")
assert dash.status_code == 200 and "alice" in dash.content.decode()
tab = re.search(r'<meta name="djust-tab" content="([^"]+)"', dash.content.decode()).group(1)
hdrs = {"X-Djust-Tab": tab, PROTOCOL_HEADER: str(PROTOCOL_VERSION)}
created = c.post("/dashboard/", data=json.dumps({"event": "create_project", "params": {"name": "Alice Secret"}}),
                 content_type="application/json", headers=hdrs)
assert created.status_code == 200 and "Alice Secret" in json.dumps(created.json())
# Bob cannot see Alice's project.
c2 = Client()
c2.force_login(bob)
bob_dash = c2.get("/dashboard/")
assert bob_dash.status_code == 200 and "Alice Secret" not in bob_dash.content.decode()
print("SMOKE_OK saas")
""",
    "ai-chat": """
import json, os, re, django
os.environ["DJANGO_SETTINGS_MODULE"] = "%(app)s.settings"
django.setup()
from django.core.management import call_command
call_command("migrate", verbosity=0)
from django.test import Client
from djust._internal.transport.protocol import PROTOCOL_HEADER, PROTOCOL_VERSION
c = Client()
r = c.get("/")
assert r.status_code == 200 and "dj-root" in r.content.decode()
tab = re.search(r'<meta name="djust-tab" content="([^"]+)"', r.content.decode()).group(1)
hdrs = {"X-Djust-Tab": tab, PROTOCOL_HEADER: str(PROTOCOL_VERSION)}
resp = c.post("/", data=json.dumps({"event": "send_prompt", "params": {"prompt": "Hello djust"}}),
              content_type="application/json", headers=hdrs)
assert resp.status_code == 200
body = json.dumps(resp.json())
assert "Hello djust" in body and "Echoing your prompt" in body, body
print("SMOKE_OK ai-chat")
""",
    "crud-generic": """
import os, django
os.environ["DJANGO_SETTINGS_MODULE"] = "%(app)s.settings"
django.setup()
from django.core.management import call_command
call_command("migrate", verbosity=0)
from django.test import Client
from %(app)s.models import Task
c = Client()
assert c.get("/").status_code == 200
assert c.get("/tasks/new/").status_code == 200
task = Task.objects.create(title="Verify starter", status="open", priority="high", is_urgent=True)
list_resp = c.get("/?q=Verify&status=open")
assert list_resp.status_code == 200 and "Verify starter" in list_resp.content.decode()
detail_resp = c.get(f"/tasks/{task.pk}/")
assert detail_resp.status_code == 200 and "Verify starter" in detail_resp.content.decode()
edit_resp = c.get(f"/tasks/{task.pk}/edit/")
assert edit_resp.status_code == 200 and "Verify starter" in edit_resp.content.decode()
print("SMOKE_OK crud-generic")
""",
}


def _run_in_project(project_dir, app_name, cmd, *, extra_env=None):
    env = dict(os.environ)
    env["DJANGO_SETTINGS_MODULE"] = "%s.settings" % app_name
    env["PYTHONPATH"] = os.pathsep.join([str(project_dir), env.get("PYTHONPATH", "")])
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, *cmd],
        cwd=project_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize("template_name", STARTER_TEMPLATES)
def test_starter_template_passes_deploy_check_audit_and_smoke(tmp_path, template_name):
    app_name = "starter_" + template_name.replace("-", "_")
    project_dir = generator.generate_project(
        app_name,
        target_dir=str(tmp_path),
        auto_setup=False,
        template=template_name,
    )

    # Create migrations for model-bearing starters.
    if (project_dir / app_name / "models.py").exists():
        mk = _run_in_project(project_dir, app_name, ["manage.py", "makemigrations", app_name])
        assert mk.returncode == 0, mk.stdout + mk.stderr

    # 1. Production deploy check (DEBUG=False, strong SECRET_KEY, real ALLOWED_HOSTS)
    #    must exit 0 (zero errors) and emit zero Django security / djust auth/config warnings.
    prod_env = {
        "DEBUG": "False",
        "SECRET_KEY": secrets.token_urlsafe(50),
        "ALLOWED_HOSTS": "app.example.com",
        "CSRF_TRUSTED_ORIGINS": "https://app.example.com",
        "REDIS_URL": "redis://localhost:6379/0",
    }
    deploy_chk = _run_in_project(
        project_dir,
        app_name,
        ["manage.py", "check", "--deploy"],
        extra_env=prod_env,
    )
    combined_deploy = deploy_chk.stdout + deploy_chk.stderr
    assert deploy_chk.returncode == 0, "check --deploy failed for %s:\n%s" % (
        template_name,
        combined_deploy,
    )
    for forbidden_code in (
        "security.W",
        "djust.A",
        "djust.S",
        "djust.C001",
        "djust.C002",
        "djust.C032",
    ):
        assert forbidden_code not in combined_deploy, "check --deploy emitted %s for %s:\n%s" % (
            forbidden_code,
            template_name,
            combined_deploy,
        )

    # 2. djust_audit (runtime view audit) + djust_audit --ast --strict (static security/UI scan)
    audit_rt = _run_in_project(
        project_dir, app_name, ["manage.py", "djust_audit", "--app", app_name]
    )
    assert audit_rt.returncode == 0, audit_rt.stdout + audit_rt.stderr

    audit_ast = _run_in_project(
        project_dir,
        app_name,
        ["manage.py", "djust_audit", "--ast", "--ast-no-ui-cache", "--strict"],
    )
    assert audit_ast.returncode == 0, (
        "djust_audit --ast --strict failed for %s:\nSTDOUT:\n%s\nSTDERR:\n%s"
        % (template_name, audit_ast.stdout, audit_ast.stderr)
    )

    # 3. Smoke test: migrate, GET, and real LiveView event/CRUD execution.
    smoke = _run_in_project(
        project_dir,
        app_name,
        ["-c", _SMOKE_SCRIPTS[template_name] % {"app": app_name}],
        extra_env={"DEBUG": "True", "ALLOWED_HOSTS": "localhost,127.0.0.1,testserver"},
    )
    assert smoke.returncode == 0, "Smoke test failed for %s:\nSTDOUT:\n%s\nSTDERR:\n%s" % (
        template_name,
        smoke.stdout,
        smoke.stderr,
    )
    assert ("SMOKE_OK " + template_name) in smoke.stdout


_STATIC_SCRIPT = """
import io, re
from wsgiref.util import setup_testing_defaults
from %(app)s.wsgi import application
def get(path):
    environ = {"PATH_INFO": path, "wsgi.input": io.BytesIO(b"")}
    setup_testing_defaults(environ)
    environ["HTTP_HOST"] = "localhost"
    environ["HTTP_X_FORWARDED_PROTO"] = "https"
    seen = {}
    body = b"".join(application(environ, lambda status, headers, *rest: seen.update(status=status)))
    return seen["status"], body
from django.core.management import call_command
call_command("migrate", verbosity=0)
status, page = get("/")
assert status.startswith("200"), status
assets = re.findall(r'(?:src|href)="(/static/[^"?]+)', page.decode())
assert any(a.endswith("app.css") for a in assets) and any(a.endswith(".js") for a in assets), assets
for asset in assets:
    status, body = get(asset)
    assert status.startswith("200") and body, (asset, status)
print("STATIC_OK")
"""


def test_minimal_wsgi_serves_its_css_and_client_without_a_static_server(tmp_path):
    """``make serve`` runs Gunicorn, which serves no static files: the page did nothing."""
    project_dir = generator.generate_project(
        "wsgistatic", target_dir=str(tmp_path), auto_setup=False, template="minimal-wsgi"
    )
    run = _run_in_project(
        project_dir,
        "wsgistatic",
        ["-c", _STATIC_SCRIPT % {"app": "wsgistatic"}],
        extra_env={"DEBUG": "False", "SECRET_KEY": secrets.token_urlsafe(50)},
    )
    assert "STATIC_OK" in run.stdout, run.stdout + run.stderr


_CHAT_SCRIPT = """
import asyncio, os, django
os.environ["DJANGO_SETTINGS_MODULE"] = "%(app)s.settings"
django.setup()
from django.core.management import call_command
call_command("migrate", verbosity=0)
from djust.testing import open_live_page

async def main(page):
    async with await page.connect() as live:
        await live.send_event("send_prompt", {"prompt": "Hi"})
        text = ""
        pieces = 0
        while True:
            frame = await asyncio.wait_for(live.receive(), 10)
            for op in frame.get("ops", ()) if frame.get("type") == "stream" else ():
                text += op.get("text", "")
                pieces += 1
            if frame.get("type") != "stream" and "to stream live tokens over" in str(frame):
                break
        assert pieces > 5 and text.startswith("Echoing your prompt: 'Hi'"), (pieces, text)

asyncio.run(main(open_live_page("/")))
print("STREAM_OK")
"""


def test_ai_chat_streams_its_reply_in_pieces(tmp_path):
    project_dir = generator.generate_project(
        "chatstream", target_dir=str(tmp_path), auto_setup=False, template="ai-chat"
    )
    run = _run_in_project(
        project_dir,
        "chatstream",
        ["-c", _CHAT_SCRIPT % {"app": "chatstream"}],
        extra_env={"DEBUG": "True", "ALLOWED_HOSTS": "localhost,127.0.0.1,testserver"},
    )
    assert "STREAM_OK" in run.stdout, run.stdout + run.stderr
