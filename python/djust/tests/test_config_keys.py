"""``DJUST_CONFIG`` is the one settings dictionary, and it refuses keys nothing reads."""

import ast
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings

import djust
from djust._config_keys import OPTIONAL_KEYS, SUBSYSTEM_KEYS, known_keys, unknown_key_problems
from djust._removed_settings import (
    REMOVED_CONFIG_KEYS,
    REMOVED_CONFIG_VALUES,
    reject_removed_settings,
    removed_settings_in_use,
)
from djust.config import LiveViewConfig, tenancy_configured, tenant_required_by_settings

PACKAGE = Path(djust.__file__).parent
REPO = PACKAGE.parents[1]

#: Names that hold ``DJUST_CONFIG`` or the config object in djust's own code.
_CONFIG_NAMES = re.compile(
    r"^(djust_config|dj_config|config|cfg|conf|_?get_config|get_djust_config)$"
)
_CALLS = {"get", "peek"}
#: Modules whose ``config`` is something else (a view's, a manifest's, a request's).
_OTHER_CONFIGS = {
    "cli.py",
    "testing.py",
    "auth/admin_views.py",
    "admin_ext/views.py",
    "management/commands/djust_audit.py",
    "templatetags/live_tags.py",
}


def _receiver(node):
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _uppercase_reads():
    """``{key: where}`` for every ``X.get("UPPER_CASE")`` on a config-named receiver."""
    reads = {}
    for path in PACKAGE.rglob("*.py"):
        rel = path.relative_to(PACKAGE).as_posix()
        if "tests" in path.parts or rel in _OTHER_CONFIGS:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _CALLS | {"get_config"}
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and re.fullmatch(
                    r"(TENANT|PWA|PRESENCE|REDIS|STATE|SESSION|COMPRESSION)_[A-Z_]+|ACCOUNTS",
                    node.args[0].value,
                )
                and (
                    node.func.attr == "get_config"
                    or _CONFIG_NAMES.match(_receiver(node.func.value))
                )
            ):
                reads.setdefault(node.args[0].value, "%s:%d" % (rel, node.lineno))
    return reads


def _lowercase_reads():
    """Top-level keys read as ``config.get("key")`` where ``config`` is djust.config's."""
    reads = {}
    for path in PACKAGE.rglob("*.py"):
        rel = path.relative_to(PACKAGE).as_posix()
        source = path.read_text(encoding="utf-8")
        if "tests" in path.parts or not re.search(
            r"from (djust)?\.*config import (config|get_config|get_djust_config)\b", source
        ):
            continue
        for match in re.finditer(
            r"\b(?:config|get_config\(\)|get_djust_config\(\))\.(?:get|peek)\(\s*[\"']([a-z_]+)[.\"']",
            source,
        ):
            reads.setdefault(match.group(1), rel)
    return reads


def test_every_key_the_code_reads_is_accepted():
    reads = _uppercase_reads()
    assert len(reads) > 40, "control: the scan found the subsystem reads"
    unknown = {key: where for key, where in reads.items() if key not in known_keys()}
    lower = _lowercase_reads()
    assert "csp_strict" in lower and "live_queries" in lower, "control"
    # Generic names in modules that also have a local ``config`` dictionary.
    unknown.update(
        {
            k: w
            for k, w in lower.items()
            if k not in known_keys()
            and not w.startswith(("pwa/", "theming/", "checks/configuration"))
        }
    )
    assert unknown == {}


def test_every_accepted_subsystem_key_is_read():
    """A key in the table that nothing reads would be the silence this check ends."""
    source = "\n".join(
        path.read_text(encoding="utf-8")
        for path in PACKAGE.rglob("*.py")
        if "tests" not in path.parts and path.name != "_config_keys.py"
    )
    unread = [
        key
        for key in sorted(SUBSYSTEM_KEYS | OPTIONAL_KEYS)
        if not re.search(
            r"""(get|_live_config|get_config)\(\s*["']%s["']|(config_key|CONFIG_KEY) ?= ?["']%s["']"""
            % (key, key),
            source,
        )
    ]
    assert unread == []


def test_every_default_key_is_read():
    source = "\n".join(
        path.read_text(encoding="utf-8")
        for pattern in ("*.py", "static/djust/src/**/*.js")
        for path in PACKAGE.rglob(pattern)
        if "tests" not in path.parts and path.name not in ("config.py", "_removed_settings.py")
    )
    frameworks = {"bootstrap4", "bootstrap5", "tailwind", "plain"}
    unread = [
        k
        for k in LiveViewConfig._defaults
        if k not in frameworks and not re.search(r"\b%s\b" % k, source)
    ]
    assert unread == []


def _documented_dicts():
    """Every ``DJUST_CONFIG = {...}`` literal in the current documentation and docstrings."""
    history = ("releases/1.", "upgrade-to-1.3", "migrating-to-2.0")
    docs = [
        p
        for p in (REPO / "docs" / "website").rglob("*.md")
        if not any(part in p.as_posix() for part in history)
    ]
    docs += [*(REPO / "docs" / "ai").rglob("*.md"), REPO / "README.md", REPO / "QUICKSTART.md"]
    docs += [p for p in PACKAGE.rglob("*.py") if "tests" not in p.parts]
    for path in docs:
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"DJUST_CONFIG = \{", text):
            depth, end = 0, match.end() - 1
            for end in range(match.end() - 1, min(len(text), match.end() + 4000)):
                depth += {"{": 1, "}": -1}.get(text[end], 0)
                if depth == 0:
                    break
            literal = text[match.end() - 1 : end + 1].replace("...", "None")
            try:
                node = ast.parse(literal.strip(), mode="eval").body
            except SyntaxError:
                continue
            if isinstance(node, ast.Dict):
                yield path, [k.value for k in node.keys if isinstance(k, ast.Constant)]


def test_every_documented_key_is_accepted():
    found = list(_documented_dicts())
    assert len(found) > 60, "control: the scan found the documented dictionaries"
    unknown = {
        "%s: %s" % (path.name, key)
        for path, keys in found
        for key in keys
        if key not in known_keys()
    }
    assert unknown == set()


@pytest.mark.parametrize(
    "key,suggestion",
    [
        ("max_mesage_size", "max_message_size"),
        ("TENANT_STRICT_MOD", "TENANT_STRICT_MODE"),
        ("STATE_BACKENDS", "STATE_BACKEND"),
        ("Rate_Limit", "rate_limit"),
    ],
)
def test_a_misspelled_key_names_the_nearest_one(key, suggestion):
    [problem] = unknown_key_problems({key: 1})
    assert problem == "DJUST_CONFIG[%r] is not a djust setting; did you mean %r?" % (
        key,
        suggestion,
    )


def test_a_foreign_key_says_where_it_can_live():
    [problem] = unknown_key_problems({"my_company_flag": True})
    assert "outside DJUST_CONFIG" in problem and "did you mean" not in problem
    [problem] = unknown_key_problems({7: True})
    assert "DJUST_CONFIG[7]" in problem


def test_a_custom_css_frameworks_section_is_accepted():
    config = {"css_framework": "bulma", "bulma": {"field_class": "input"}}
    assert unknown_key_problems(config) == []
    assert len(unknown_key_problems({"bulma": {}})) == 1


def test_the_dictionary_must_be_a_dictionary():
    assert unknown_key_problems(None) == []
    assert unknown_key_problems(["x"]) == ["DJUST_CONFIG must be a dictionary, not list."]


def test_startup_refuses_an_unknown_key(settings):
    config = dict(settings.DJUST_CONFIG)
    config["max_mesage_size"] = 1
    problems = removed_settings_in_use(SimpleNamespace(DJUST_CONFIG=config))
    assert len(problems) == 1
    # Mutated in place: ``override_settings`` itself refuses the key, see below.
    settings.DJUST_CONFIG = live = dict(settings.DJUST_CONFIG)
    live["max_mesage_size"] = 1
    with pytest.raises(ImproperlyConfigured, match="max_message_size"):
        reject_removed_settings()


def test_a_removed_key_gets_one_message_not_two():
    for key in REMOVED_CONFIG_KEYS:
        assert len(removed_settings_in_use(SimpleNamespace(DJUST_CONFIG={key: 1}))) == 1, key
    for key in REMOVED_CONFIG_VALUES:
        assert len(removed_settings_in_use(SimpleNamespace(DJUST_CONFIG={key: "nope"}))) == 1, key


def test_the_old_dictionaries_are_refused_and_their_keys_checked_too():
    old = SimpleNamespace(
        LIVEVIEW_CONFIG={"worker_threads": True, "websocket_compression": False, "debg_panel": 1},
        DJUST_TENANTS={"REQUIRED": True},
    )
    problems = "\n".join(removed_settings_in_use(old))
    assert "settings.LIVEVIEW_CONFIG was removed in djust 2.0; use DJUST_CONFIG" in problems
    assert "REQUIRED becomes TENANT_REQUIRED" in problems
    assert "LIVEVIEW_CONFIG['websocket_compression'] was removed" in problems
    assert "LIVEVIEW_CONFIG['debg_panel'] is not a djust setting" in problems
    assert "worker_threads" not in problems


@pytest.mark.parametrize(
    "override",
    [
        {"LIVEVIEW_CONFIG": {"worker_threads": True}},
        {"DJUST_TENANTS": {"REQUIRED": True}},
        {"DJUST_CONFIG": {"worker_thread": True}},
    ],
)
def test_override_settings_refuses_what_djust_does_not_read(override):
    from djust.config import config

    with pytest.raises(ImproperlyConfigured):
        with override_settings(**override):
            pass  # pragma: no cover
    assert config.get("worker_threads") == LiveViewConfig().get("worker_threads"), "undone"


def test_subsystem_keys_stay_out_of_the_config_object():
    """A Redis URL can hold a password; ``as_dict()`` is what debug output prints."""
    with override_settings(DJUST_CONFIG={"REDIS_URL": "redis://:pw@h/0", "css_framework": "plain"}):
        config = LiveViewConfig()
        assert "REDIS_URL" not in config.as_dict()
        assert config.get("css_framework") == "plain"


@pytest.mark.parametrize(
    "config,configured,required",
    [
        ({}, False, False),
        ({"css_framework": "plain"}, False, False),
        ({"TENANT_RESOLVER": "header"}, True, False),
        ({"TENANT_REQUIRED": True}, True, True),
        ({"TENANT_REQUIRED": False}, True, False),
        ({"TENANT_STRICT_MODE": True}, True, False),
    ],
)
def test_one_answer_for_whether_tenancy_is_configured(config, configured, required):
    with override_settings(DJUST_CONFIG=config):
        assert tenancy_configured() is configured
        assert tenant_required_by_settings() is required


def test_tenant_isolation_stays_closed_without_the_setting():
    from djust.tenants.managers import _strict_mode_enabled

    for config in ({}, None, {"TENANT_REQUIRED": False}):
        with override_settings(DJUST_CONFIG=config):
            assert _strict_mode_enabled() is True
    with override_settings(DJUST_CONFIG={"TENANT_STRICT_MODE": False}):
        assert _strict_mode_enabled() is False
