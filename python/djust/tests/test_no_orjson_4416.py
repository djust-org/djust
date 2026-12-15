"""#4416: djust does not call orjson (unpatched PYSEC-2026-4403..4406).

orjson 3.13.0 and earlier decode object keys through a hash-keyed cache that
can substitute one key for another (PYSEC-2026-4403). djust parsed VDOM patch
JSON with it whenever it was installed; it now always uses ``json``.
"""

from __future__ import annotations

import sys
import tomllib
import types
from pathlib import Path

from djust.serialization import fast_json_loads

ROOT = Path(__file__).resolve().parents[3]


def test_fast_json_loads_does_not_reach_orjson_even_when_installed(monkeypatch):
    poisoned = types.ModuleType("orjson")

    def loads(_s):
        raise AssertionError("djust called orjson.loads")

    poisoned.loads = loads
    monkeypatch.setitem(sys.modules, "orjson", poisoned)
    assert fast_json_loads('[{"type": "SetAttr", "key": "data-x", "value": "1"}]') == [
        {"type": "SetAttr", "key": "data-x", "value": "1"}
    ]


def test_no_extra_installs_orjson():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    requirements = list(project["dependencies"])
    for extra in project["optional-dependencies"].values():
        requirements.extend(extra)
    assert not [r for r in requirements if r.lower().startswith("orjson")]


def test_the_lockfile_does_not_pin_orjson():
    assert 'name = "orjson"' not in (ROOT / "uv.lock").read_text()
