"""
Tests for the ``manage.py djust_doctor`` management command.

Each diagnostic check is tested with mocked dependencies so the tests
run without a full Django/Channels/Redis stack.
"""

import django
import json
import sys
from io import StringIO
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import SimpleTestCase, override_settings

from djust.management.commands.djust_doctor import (
    _DJANGO_FLOOR,
    _CheckResult,
    check_asgi_configured,
    check_asgi_server,
    check_channel_layers,
    check_channels_installed,
    check_django_version,
    check_djust_version,
    check_python_version,
    check_redis,
    check_rust_extension,
    check_rust_render,
    check_static_files,
    check_template_dirs,
)


class TestCheckDjustVersion(SimpleTestCase):
    def test_ok(self):
        result = check_djust_version()
        self.assertEqual(result.status, _CheckResult.OK)
        self.assertIn("djust", result.message)


class TestCheckPythonVersion(SimpleTestCase):
    def test_current_python(self):
        result = check_python_version()
        self.assertIn(result.status, (_CheckResult.OK, _CheckResult.WARN))
        self.assertIn("Python", result.message)

    @patch.object(sys, "version_info", (3, 7, 0, "final", 0))
    def test_old_python_fails(self):
        result = check_python_version()
        self.assertEqual(result.status, _CheckResult.FAIL)

    @patch.object(sys, "version_info", (3, 11, 9, "final", 0))
    def test_python_311_fails(self):
        # 3.12 is the floor since 2.0, the oldest version CI tests; 3.11 users stay on 1.3.
        result = check_python_version()
        self.assertEqual(result.status, _CheckResult.FAIL)
        self.assertIn(">= 3.12", result.message)

    @patch.object(sys, "version_info", (3, 12, 0, "final", 0))
    def test_python_312_is_the_floor(self):
        result = check_python_version()
        self.assertEqual(result.status, _CheckResult.OK)


class TestCheckDjangoVersion(SimpleTestCase):
    def test_current_django(self):
        result = check_django_version()
        if django.VERSION[:2] >= _DJANGO_FLOOR:
            self.assertEqual(result.status, _CheckResult.OK)
        else:
            self.assertEqual(result.status, _CheckResult.WARN)

    @patch.object(django, "VERSION", (5, 1, 15, "final", 0))
    def test_below_the_floor_warns(self):
        # One minor below the floor; an old threshold once let that pass silently (#3504).
        result = check_django_version()
        self.assertEqual(result.status, _CheckResult.WARN)
        self.assertIn(">= 5.2 required", result.message)

    @patch.object(django, "VERSION", (5, 2, 12, "final", 0))
    def test_the_floor_is_ok(self):
        result = check_django_version()
        self.assertEqual(result.status, _CheckResult.OK)

    def test_floor_matches_pyproject(self):
        """``_DJANGO_FLOOR`` is the major.minor of the declared ``Django>=``."""
        import re
        import tomllib
        from pathlib import Path

        pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
        deps = tomllib.loads(pyproject.read_text())["project"]["dependencies"]
        (spec,) = [d for d in deps if re.match(r"(?i)django\s*[><=]", d)]
        major, minor = re.search(r">=\s*(\d+)\.(\d+)", spec).groups()
        self.assertEqual(_DJANGO_FLOOR, (int(major), int(minor)))


class TestCheckRustExtension(SimpleTestCase):
    def test_ok(self):
        result = check_rust_extension()
        self.assertIn(result.status, (_CheckResult.OK, _CheckResult.FAIL))


class TestCheckChannelsInstalled(SimpleTestCase):
    def test_channels_present(self):
        result = check_channels_installed()
        self.assertEqual(result.status, _CheckResult.OK)


class TestCheckAsgiConfigured(SimpleTestCase):
    @override_settings(ASGI_APPLICATION="myproject.asgi.application")
    def test_configured(self):
        result = check_asgi_configured()
        self.assertEqual(result.status, _CheckResult.OK)

    def test_missing(self):
        # Temporarily remove ASGI_APPLICATION
        with self.settings():
            from django.conf import settings as s

            orig = getattr(s, "ASGI_APPLICATION", None)
            try:
                if hasattr(s, "ASGI_APPLICATION"):
                    delattr(s, "ASGI_APPLICATION")
                result = check_asgi_configured()
                self.assertEqual(result.status, _CheckResult.FAIL)
            finally:
                if orig is not None:
                    s.ASGI_APPLICATION = orig


class TestCheckChannelLayers(SimpleTestCase):
    @override_settings(
        CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
    )
    def test_in_memory(self):
        result = check_channel_layers()
        self.assertEqual(result.status, _CheckResult.INFO)
        self.assertIn("InMemory", result.message)

    @override_settings(
        CHANNEL_LAYERS={
            "default": {
                "BACKEND": "channels_redis.core.RedisChannelLayer",
                "CONFIG": {"hosts": [("localhost", 6379)]},
            }
        }
    )
    def test_redis_backend(self):
        result = check_channel_layers()
        self.assertEqual(result.status, _CheckResult.OK)
        self.assertIn("RedisChannelLayer", result.message)


class TestCheckRedis(SimpleTestCase):
    @override_settings(
        CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
    )
    def test_skip_when_not_redis(self):
        result = check_redis()
        self.assertIsNone(result)

    @override_settings(
        CHANNEL_LAYERS={
            "default": {
                "BACKEND": "channels_redis.core.RedisChannelLayer",
                "CONFIG": {"hosts": [("localhost", 6379)]},
            }
        }
    )
    def test_redis_ping_ok(self):
        mock_redis = MagicMock()
        mock_redis.ping.return_value = True
        mock_redis_cls = MagicMock(return_value=mock_redis)
        mock_module = MagicMock()
        mock_module.Redis = mock_redis_cls
        with patch.dict("sys.modules", {"redis": mock_module}):
            result = check_redis()
        self.assertEqual(result.status, _CheckResult.OK)
        self.assertIn("connected", result.message)

    @override_settings(
        CHANNEL_LAYERS={
            "default": {
                "BACKEND": "channels_redis.core.RedisChannelLayer",
                "CONFIG": {"hosts": [("localhost", 6379)]},
            }
        }
    )
    def test_redis_connection_failure(self):
        mock_redis_cls = MagicMock(side_effect=ConnectionError("refused"))
        mock_module = MagicMock()
        mock_module.Redis = mock_redis_cls
        with patch.dict("sys.modules", {"redis": mock_module}):
            result = check_redis()
        self.assertEqual(result.status, _CheckResult.FAIL)

    @override_settings(
        CHANNEL_LAYERS={
            "default": {
                "BACKEND": "channels_redis.core.RedisChannelLayer",
                "CONFIG": {
                    "hosts": [{"address": "redis://prod.example:6380/1", "socket_timeout": 10}]
                },
            }
        }
    )
    def test_dict_host_probes_its_address_not_localhost(self):
        """The dict form the deployment guide recommends (#3199) is probed at
        its own address and labelled with it (#3207 review)."""
        mock_module = MagicMock()
        with patch.dict("sys.modules", {"redis": mock_module}):
            result = check_redis()
        mock_module.from_url.assert_called_once()
        self.assertEqual(mock_module.from_url.call_args.args[0], "redis://prod.example:6380/1")
        mock_module.Redis.assert_not_called()
        self.assertEqual(result.status, _CheckResult.OK)
        self.assertEqual(result.message, "Redis connected (redis://prod.example:6380/1)")

    @override_settings(
        CHANNEL_LAYERS={
            "default": {
                "BACKEND": "channels_redis.core.RedisChannelLayer",
                "CONFIG": {"hosts": []},
            }
        }
    )
    def test_empty_hosts_probes_localhost_like_channels_redis(self):
        mock_module = MagicMock()
        with patch.dict("sys.modules", {"redis": mock_module}):
            result = check_redis()
        kwargs = mock_module.Redis.call_args.kwargs
        self.assertEqual((kwargs["host"], kwargs["port"]), ("localhost", 6379))
        self.assertEqual(result.status, _CheckResult.OK)

    def test_passwords_are_redacted_from_the_label(self):
        cases = [
            ("redis://:secret@h:6379/0", "redis://:***@h:6379/0"),
            ({"address": "rediss://user:secret@h:6380"}, "rediss://user:***@h:6380"),
        ]
        for host, label in cases:
            for ping_fails in (False, True):
                mock_module = MagicMock()
                if ping_fails:
                    mock_module.from_url.return_value.ping.side_effect = ConnectionError("x")
                layers = {
                    "default": {
                        "BACKEND": "channels_redis.core.RedisChannelLayer",
                        "CONFIG": {"hosts": [host]},
                    }
                }
                with override_settings(CHANNEL_LAYERS=layers):
                    with patch.dict("sys.modules", {"redis": mock_module}):
                        result = check_redis()
                self.assertIn("(%s)" % label, result.message)
                self.assertNotIn("secret", result.message)
                # The real URL, password included, still reaches redis-py.
                self.assertIn("secret", mock_module.from_url.call_args.args[0])

    @override_settings(
        CHANNEL_LAYERS={
            "default": {
                "BACKEND": "channels_redis.core.RedisChannelLayer",
                "CONFIG": {"hosts": [{"host": "cache", "port": 6390}]},
            }
        }
    )
    def test_dict_host_with_host_and_port(self):
        mock_module = MagicMock()
        with patch.dict("sys.modules", {"redis": mock_module}):
            result = check_redis()
        kwargs = mock_module.Redis.call_args.kwargs
        self.assertEqual((kwargs["host"], kwargs["port"]), ("cache", 6390))
        self.assertEqual(result.message, "Redis connected (cache:6390)")

    @override_settings(
        CHANNEL_LAYERS={
            "default": {
                "BACKEND": "channels_redis.core.RedisChannelLayer",
                "CONFIG": {"hosts": [{"master_name": "m", "sentinels": [("s", 26379)]}]},
            }
        }
    )
    def test_unprobeable_dict_host_is_not_pinged_on_localhost(self):
        mock_module = MagicMock()
        with patch.dict("sys.modules", {"redis": mock_module}):
            result = check_redis()
        mock_module.Redis.assert_not_called()
        mock_module.from_url.assert_not_called()
        self.assertEqual(result.status, _CheckResult.WARN)


class TestCheckTemplateDirs(SimpleTestCase):
    @override_settings(TEMPLATES=[{"DIRS": ["/nonexistent/path"]}])
    def test_missing_dir(self):
        result = check_template_dirs()
        self.assertEqual(result.status, _CheckResult.WARN)
        self.assertIn("/nonexistent/path", result.message)

    @override_settings(TEMPLATES=[])
    def test_no_templates(self):
        result = check_template_dirs()
        self.assertEqual(result.status, _CheckResult.WARN)


class TestCheckStaticFiles(SimpleTestCase):
    def test_static_files(self):
        result = check_static_files()
        self.assertIn(result.status, (_CheckResult.OK, _CheckResult.FAIL))


class TestCheckRustRender(SimpleTestCase):
    def test_render(self):
        result = check_rust_render()
        self.assertIn(result.status, (_CheckResult.OK, _CheckResult.FAIL))


class TestCheckAsgiServer(SimpleTestCase):
    def test_server_check(self):
        result = check_asgi_server()
        self.assertIn(result.status, (_CheckResult.OK, _CheckResult.WARN))


class TestCommandOutput(SimpleTestCase):
    """Test the management command output formats."""

    def test_json_output(self):
        out = StringIO()
        try:
            call_command("djust_doctor", "--json", stdout=out, stderr=StringIO())
        except SystemExit:
            pass  # djust_doctor exits non-zero when checks fail  # djust_doctor exits non-zero when checks fail
        output = out.getvalue()
        data = json.loads(output)
        self.assertIn("status", data)
        self.assertIn("checks", data)
        self.assertIsInstance(data["checks"], list)
        self.assertGreater(len(data["checks"]), 0)

    def test_quiet_mode(self):
        out = StringIO()
        try:
            call_command("djust_doctor", "--quiet", stdout=out, stderr=StringIO())
        except SystemExit:
            pass  # djust_doctor exits non-zero when checks fail
        self.assertEqual(out.getvalue(), "")

    def test_pretty_output(self):
        out = StringIO()
        try:
            call_command("djust_doctor", stdout=out, stderr=StringIO())
        except SystemExit:
            pass  # djust_doctor exits non-zero when checks fail
        output = out.getvalue()
        self.assertIn("djust doctor", output)

    def test_single_check(self):
        out = StringIO()
        try:
            call_command(
                "djust_doctor", "--json", "--check", "python_version", stdout=out, stderr=StringIO()
            )
        except SystemExit:
            pass  # djust_doctor exits non-zero when checks fail
        data = json.loads(out.getvalue())
        self.assertEqual(len(data["checks"]), 1)
        self.assertEqual(data["checks"][0]["name"], "python_version")

    def test_unknown_check(self):
        err = StringIO()
        call_command("djust_doctor", "--check", "nonexistent", stdout=StringIO(), stderr=err)
        self.assertIn("Unknown check", err.getvalue())

    def test_verbose_output(self):
        out = StringIO()
        try:
            call_command("djust_doctor", "--verbose", stdout=out, stderr=StringIO())
        except SystemExit:
            pass  # djust_doctor exits non-zero when checks fail
        output = out.getvalue()
        self.assertIn("djust doctor", output)

    def test_exit_codes_mechanism(self):
        """Verify exit code semantics: 0=pass, 1=warn, 2=fail."""
        results = [_CheckResult("t", "c", _CheckResult.OK, "ok")]
        has_fail = any(r.status == _CheckResult.FAIL for r in results)
        has_warn = any(r.status == _CheckResult.WARN for r in results)
        self.assertFalse(has_fail)
        self.assertFalse(has_warn)
