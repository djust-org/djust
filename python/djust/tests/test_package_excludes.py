"""The wheel and sdist leave out djust's own tests and the client's source
modules. CI builds both and lists them (``scripts/check-package-contents.py``);
this pins the excludes and the checker's rules without a build.
"""

from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]


def _checker():
    spec = importlib.util.spec_from_file_location(
        "check_package_contents", REPO / "scripts" / "check-package-contents.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_maturin_excludes_tests_and_client_sources():
    exclude = tomllib.loads((REPO / "pyproject.toml").read_text())["tool"]["maturin"]["exclude"]
    assert "**/djust/tests/**" in exclude
    assert "**/djust/static/djust/src/**" in exclude


def _minimal_wheel(tmp_path, extra_files: dict[str, bytes] | None = None):
    import zipfile

    checker = _checker()
    wheel = tmp_path / "djust-0-cp312-cp312-linux_x86_64.whl"
    with zipfile.ZipFile(wheel, "w") as zf:
        for name in checker.REQUIRED:
            zf.writestr(name, b"")
        for name, data in (extra_files or {}).items():
            zf.writestr(name, data)
    return wheel


def test_checker_flags_tests_and_sources(tmp_path):
    wheel = _minimal_wheel(
        tmp_path,
        {
            "djust/tests/test_x.py": b"",
            "djust/static/djust/src/00-namespace.ts": b"",
        },
    )
    errors = _checker().check(str(wheel))
    assert len(errors) == 2
    assert any("djust/tests/test_x.py" in e for e in errors)
    assert any("src/00-namespace.ts" in e for e in errors)


def test_checker_requires_the_bundles(tmp_path):
    import tarfile

    sdist = tmp_path / "djust-0.tar.gz"
    with tarfile.open(sdist, "w:gz") as tf:
        info = tarfile.TarInfo("djust-0/python/djust/__init__.py")
        tf.addfile(info)
    errors = _checker().check(str(sdist))
    assert any("missing djust/static/djust/client.js" in e for e in errors)
    # The default injected bundle and its chunks are required too (#4007, #4320).
    assert any("missing djust/static/djust/client-core.min.js" in e for e in errors)
    assert any("missing djust/static/djust/chunks/uploads.min.js" in e for e in errors)
    assert any("missing djust/static/djust/chunks/component-behaviors.min.js" in e for e in errors)
    assert any("missing djust/static/djust/widgets/notes.js" in e for e in errors)
    assert any("missing djust/static/images/djust-icon.png" in e for e in errors)


def test_checker_required_chunks_match_client_chunks():
    from djust._internal.transport.client_chunks import CLIENT_CHUNKS

    assert set(_checker().REQUIRED_CHUNKS) == set(CLIENT_CHUNKS)


def test_checker_enforces_image_and_non_binary_file_budgets(tmp_path, monkeypatch):
    checker = _checker()
    # Clean minimal wheel passes all budgets.
    clean = _minimal_wheel(tmp_path)
    assert checker.check(str(clean)) == []

    # Oversized PNG fails the image budget.
    img_dir = tmp_path / "img"
    img_dir.mkdir()
    big_img = _minimal_wheel(
        img_dir,
        {"djust/static/images/huge.png": b"\x00" * (checker.MAX_IMAGE_BYTES + 1)},
    )
    img_errors = checker.check(str(big_img))
    assert any("huge.png" in e and "budget" in e for e in img_errors)

    # Oversized non-binary file fails the file budget, while a native .so is exempt.
    js_dir = tmp_path / "js"
    js_dir.mkdir()
    big_js = _minimal_wheel(
        js_dir,
        {
            "djust/static/djust/huge.js": b"a" * (checker.MAX_NON_BINARY_FILE_BYTES + 1),
            "djust/_rust.cpython-312-linux.so": b"\x00" * (checker.MAX_NON_BINARY_FILE_BYTES + 1),
        },
    )
    js_errors = checker.check(str(big_js))
    assert any("huge.js" in e and "budget" in e for e in js_errors)
    assert not any("_rust.cpython-312-linux.so" in e for e in js_errors)

    # Total wheel archive ceiling is enforced.
    monkeypatch.setattr(checker, "MAX_WHEEL_BYTES", 10)
    wheel_errors = checker.check(str(clean))
    assert any("wheel archive" in e and "budget" in e for e in wheel_errors)


def test_shipped_package_images_stay_within_budget():
    checker = _checker()
    package_root = REPO / "python" / "djust"
    oversized = []
    for path in package_root.rglob("*"):
        if not path.is_file() or "tests" in path.parts:
            continue
        if path.suffix.lower() in checker.IMAGE_EXTENSIONS:
            size = path.stat().st_size
            if size > checker.MAX_IMAGE_BYTES:
                oversized.append((path.relative_to(REPO).as_posix(), size))
    assert oversized == []


def test_component_hooks_are_read_from_the_shipped_bundle():
    """``component_client``'s ``hook_shipped`` scans client.js, which ships,
    not the source modules, which do not."""
    source = (REPO / "python/djust/theming/gallery/component_registry.py").read_text()
    body = source.split("def _client_hook_sources", 1)[1].split("\ndef ", 1)[0]
    assert '"client.js"' in body
    assert '"src"' not in body
