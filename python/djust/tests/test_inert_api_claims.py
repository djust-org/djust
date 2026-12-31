"""No doc or code may prescribe a deleted or inert API (#2679, #2680, #2656).

This exists because a hand-audit failed. The first pass at #2679/#2680 claimed
to have corrected "the four places" that taught the deleted `StateBus` and the
deleted `djustSecurity` global. Review found **21** — including two LIVE
`.semgrep` rules whose remediation text told a developer hitting a real XSS or
prototype-pollution finding to call `djustSecurity.safeSetInnerHTML()`, a
`window.StateBus.subscribe(...)` snippet against a class that no longer exists,
`README.md`, and four demo-project files.

Counting by hand is the thing that broke, so the fix is mechanical (#1859: a
pin nobody can drift past beats a promise of completeness). The next doc that
teaches `@client_state` as a working feature fails this test.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "check-inert-api-claims.py"


def test_no_docs_or_code_prescribe_a_deleted_or_inert_api() -> None:
    result = subprocess.run([sys.executable, str(SCRIPT)], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, (
        "docs or code prescribe an API that does not do what they say:\n\n"
        f"{result.stdout}\n{result.stderr}"
    )


def _load_checker() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location("_inert_check", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _tree(root: Path, files: dict[str, str]) -> Path:
    for rel, body in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    return root


def test_the_checker_actually_catches_a_reintroduction(tmp_path: Path) -> None:
    """The guard is load-bearing, not decorative (#1859, #1459).

    The first version of this test asserted on the regexes in ISOLATION, so a
    broken ``SCAN_DIRS`` / ``_files()`` — a directory silently dropped from the
    walk — would not have failed it (#2692). Run the real ``check()`` against a
    tmp tree instead, so the finding has to survive discovery, decoding, the
    exemption list and the scoping rules.
    """
    mod = _load_checker()
    root = _tree(
        tmp_path,
        {
            # The exact pre-fix shape from .semgrep/djust-security.yaml.
            ".semgrep/rules.yaml": "message: Use djustSecurity.safeSetInnerHTML() instead\n",
            # The exact pre-fix shape from STATE_MANAGEMENT_API.md.
            "docs/state.md": "```js\nwindow.StateBus.subscribe('temperature', cb)\n```\n",
            # A doc teaching the inert decorator with no marker at all.
            "docs/guide.md": '# Guide\n\n## Use it\n\n@client_state(keys=["filter"])\n',
            # An import of it, in a directory the original SCAN_DIRS omitted.
            "tests/e2e/test_x.py": "from djust.decorators import client_state\n",
            # A repo-root `.md` other than README/llms.txt — the original walk
            # named those two by hand, so this one was invisible (#2692).
            "QUICKSTART.md": "# Quickstart\n\nCall djustSecurity.safeSetInnerHTML(el, s).\n",
        },
    )
    found = mod.check(root)
    blob = "\n".join(found)

    assert any("rules.yaml" in f and "djustSecurity" in f for f in found), blob
    assert any("state.md" in f and "StateBus" in f for f in found), blob
    assert any("guide.md" in f and "client_state" in f for f in found), blob
    # Ceiling 2 of #2692: `tests/` was not scanned at all before...
    assert any("tests/e2e/test_x.py" in f for f in found), blob
    # ...and neither was any repo-root `.md` beyond the two named by hand.
    assert any("QUICKSTART.md" in f for f in found), blob


def test_a_marker_elsewhere_in_the_file_does_not_discharge_the_mention(tmp_path: Path) -> None:
    """#2692 ceiling 1 — the reported hole, as an executable case.

    Deleting only the ``@client_state`` caveat in ``docs/BEST_PRACTICES_AI.md``
    left the checker green, because ``@debounce``'s marker 28 lines earlier —
    inside the SAME code fence — satisfied the file-level rule. That shape is
    the one #2680 was about: siblings labelled inert, this one not.

    The sibling was ``@debounce`` when this case was written; it is
    ``@optimistic`` now, because #2656 made "``@debounce`` — no client impl"
    a false statement, and the STALE_INERT_CLAIMS arm added by the #2700
    review correctly fails any fixture that still makes it. The shape under
    test — a marker on a SIBLING line inside the same fence — is unchanged.
    """
    mod = _load_checker()
    same_fence = (
        "# Decorators\n\n"
        "## Usage\n\n"
        "```python\n"
        "@optimistic  # INERT — no client impl (#2699)\n"
        "def search(self, **kwargs): ...\n"
        "\n"
        '@client_state(keys=["active_tab"])\n'
        "def switch_tab(self, **kwargs): ...\n"
        "```\n"
    )
    found = mod.check(_tree(tmp_path / "a", {"docs/d.md": same_fence}))
    assert any("d.md" in f and "client_state" in f for f in found), found

    # ...and a marker in the mention's OWN block does discharge it.
    marked = same_fence.replace(
        '@client_state(keys=["active_tab"])',
        '@client_state(keys=["active_tab"])  # INERT (#2656)',
    )
    assert marked != same_fence
    assert mod.check(_tree(tmp_path / "b", {"docs/d.md": marked})) == []


def test_a_marked_sibling_entry_does_not_discharge_an_unmarked_one(tmp_path: Path) -> None:
    """The `python/djust/schema.py` shape — an UNBROKEN literal (#2692 review).

    The case above separates its two snippets with a BLANK LINE, so it only
    ever exercised the blank-line half of the rule (v1.0.0rc4 finding #1). A
    dict literal has no blank lines in it: `schema.py`'s decorator schema is
    one ~135-line expression, so under a purely blank-line-delimited block
    `@debounce`'s marker discharged `@client_state` 46 and 56 lines away —
    further than the 28 lines of the `BEST_PRACTICES_AI.md` hole this checker
    was written for, and the same sibling-list shape: siblings labelled inert,
    this one not.

    What bounds it is dedent: the `{` opening each entry is shallower than the
    entry's keys, so a neighbour's marker cannot reach across it.
    """
    mod = _load_checker()
    entries = (
        "SCHEMA = [\n"
        "    {\n"
        '        "name": "@debounce",\n'
        '        "description": "INERT — no client implementation (#2656).",\n'
        '        "usage": ["@debounce(wait=0.5)"],\n'
        "    },\n"
        "    {\n"
        '        "name": "@client_state",\n'
        '        "import": "from djust.decorators import client_state",\n'
        '        "description": "Coordinate state across components.",\n'
        "    },\n"
        "]\n"
    )
    assert "\n\n" not in entries, "the whole point is that there is no blank line"
    found = mod.check(_tree(tmp_path / "unmarked", {"docs/schema.py": entries}))
    assert any("schema.py" in f and "client_state" in f for f in found), (
        f"a marked SIBLING entry discharged an unmarked one: {found}"
    )

    # The MIRROR: the unmarked entry FIRST, the marked sibling below it. The
    # backward and forward walks are independent halves, so each needs its own
    # red case — gating off only the forward bound left the suite green until
    # this one existed.
    reversed_order = (
        "SCHEMA = [\n"
        "    {\n"
        '        "name": "@client_state",\n'
        '        "import": "from djust.decorators import client_state",\n'
        '        "description": "Coordinate state across components.",\n'
        "    },\n"
        "    {\n"
        '        "name": "@debounce",\n'
        '        "description": "INERT — no client implementation (#2656).",\n'
        "    },\n"
        "]\n"
    )
    assert "\n\n" not in reversed_order
    found_below = mod.check(_tree(tmp_path / "below", {"docs/schema.py": reversed_order}))
    assert any("schema.py" in f and "client_state" in f for f in found_below), (
        f"a marked sibling entry BELOW discharged an unmarked one: {found_below}"
    )

    # A marker inside the entry's OWN block does discharge it...
    marked = entries.replace(
        '        "description": "Coordinate state across components.",\n',
        '        "description": "MARKER ONLY — inert, publishes nothing (#2656).",\n',
    )
    assert marked != entries
    assert mod.check(_tree(tmp_path / "marked", {"docs/schema.py": marked})) == []

    # ...and so does a caveat introducing a MORE-indented snippet, which is
    # why the bounding line is included rather than excluded.
    dedented_caveat = 'USAGE = [\n    # INERT (#2656)\n        "@client_state(keys=[])",\n]\n'
    assert mod.check(_tree(tmp_path / "dedent", {"docs/u.py": dedented_caveat})) == []


def test_a_header_banner_discharges_every_mention_in_the_file(tmp_path: Path) -> None:
    """The banner escape hatch, which the doc corpus relies on.

    A marker in the file's opening construct — the markdown preamble, a module
    docstring, a leading template comment — covers the whole file, because a
    reader meets it before any example. Below that opening it covers only its
    own block.
    """
    mod = _load_checker()
    body = '## Examples\n\n@client_state(keys=["a"])\n\n@client_state(keys=["b"])\n'

    banner = "# Doc\n\n> **Inert.** `@client_state` does nothing (#2656).\n\n" + body
    assert mod.check(_tree(tmp_path / "banner", {"docs/d.md": banner})) == []

    # The same sentence one line BELOW the preamble covers neither mention.
    late = "# Doc\n\n" + body + "\n> **Inert.** `@client_state` does nothing (#2656).\n"
    assert len(mod.check(_tree(tmp_path / "late", {"docs/d.md": late}))) == 2

    # Module docstring, for the .py arm of the banner rule.
    py_banner = '"""Helper.\n\n@client_state is INERT (#2656).\n"""\n\n@client_state(keys=["a"])\n'
    assert mod.check(_tree(tmp_path / "py", {"docs/x.py": py_banner})) == []

    # Leading `{# ... #}` template comment, for the .html arm.
    html_banner = '{# @client_state is INERT (#2656) #}\n<div>@client_state(keys=["a"])</div>\n'
    assert mod.check(_tree(tmp_path / "html", {"docs/t.html": html_banner})) == []


def test_a_banner_below_the_mention_does_not_discharge_it(tmp_path: Path) -> None:
    """The banner arm's justification is order, so the rule must check order.

    A `.md` with no `##` heading and no fence has NO end to its preamble, so
    the header zone is the whole file — and without an ordering condition a
    marker at the BOTTOM would discharge a mention at the top, which is the
    opposite of "a reader meets it before any example" (#2692 review).
    """
    mod = _load_checker()
    body = '# Notes\n\n@client_state(keys=["a"])\n'
    assert "##" not in body and "```" not in body, "the whole file must be header zone"

    above = (
        '# Notes\n\n> Inert: `@client_state` does nothing (#2656).\n\n@client_state(keys=["a"])\n'
    )
    assert mod.check(_tree(tmp_path / "above", {"docs/n.md": above})) == []

    below = body + "\n> Inert: `@client_state` does nothing (#2656).\n"
    assert mod.check(_tree(tmp_path / "below", {"docs/n.md": below})), (
        "a marker BELOW the mention discharged it via the banner arm"
    )


def test_the_checker_does_not_fire_on_the_corrections_themselves(tmp_path: Path) -> None:
    """If a fix is itself a violation, the guard is unusable."""
    mod = _load_checker()
    assert (
        mod.check(
            _tree(
                tmp_path,
                {
                    "docs/fix.md": (
                        "# Fix\n\n> There is no `djustSecurity` global; use textContent.\n"
                        "> `StateBus` was deleted in #2680.\n"
                    )
                },
            )
        )
        == []
    )


def test_the_checker_catches_a_stale_inert_claim_about_a_wired_decorator(
    tmp_path: Path,
) -> None:
    """The mirror-image failure, in PROSE this time (#2700 review).

    ``test_wired_decorators_are_not_marked_inert`` below pins the same
    invariant, but only for ``schema.py``'s ``DECORATORS``. The #2656 sweep
    left three lines in ``docs/state-management/STATE_MANAGEMENT_API.md`` —
    the file ``docs/README.md`` calls the *complete* decorator reference —
    still saying ``@debounce`` is "a marker with no client implementation",
    five lines under a banner the same PR had corrected to say the opposite.
    Neither guard could see them, so the checker grew a third arm.

    The three cases below are the three real lines, verbatim.
    """
    mod = _load_checker()
    for label, body in (
        (
            "prose",
            "**Result**: the server validates/corrects on the event. (The 500ms wait is "
            "NOT applied — `@debounce` is a marker with no client implementation, so the "
            "handler fires per keystroke.)\n",
        ),
        ("debounce table row", "| `@debounce` | (marker only — client not implemented) |\n"),
        ("throttle table row", "| `@throttle` | (marker only — client not implemented) |\n"),
    ):
        failures = mod.check(_tree(tmp_path / label.replace(" ", "_"), {"docs/api.md": body}))
        assert failures, f"the {label} shape did not fail the checker:\n{body}"
        assert "WIRED decorator" in failures[0], failures[0]


def test_the_stale_inert_arm_does_not_fire_on_correct_prose(tmp_path: Path) -> None:
    """Scope discipline: it must not become the ~230-site explosion.

    The arm matches a line that NAMES a wired decorator *and* ASSERTS it does
    nothing. Ordinary use, an accurate description, and — the case that
    actually appears in ``docs/README.md:62`` — a list of working decorators
    followed by "and the inert `@optimistic` / `@client_state`", where the
    adjective qualifies the SIBLINGS, must all stay green.
    """
    mod = _load_checker()
    assert (
        mod.check(
            _tree(
                tmp_path,
                {
                    "docs/ok.md": (
                        "# Decorators\n\n"
                        "- Complete reference (@debounce, @throttle, @cache, and the "
                        "inert @optimistic / @client_state — see #2699)\n"
                        "- `@debounce(wait=0.5)` collapses a burst into one send "
                        "(`05-handler-rate-limit.ts`).\n"
                        "- `@throttle(interval=0.1)` caps sends at one per interval.\n"
                        "- `@optimistic` is a no-op today (#2699).\n"
                    )
                },
            )
        )
        == []
    )


# --- #2696: the schema.py `usage` snippet is what an agent PASTES -----------
#
# `check-inert-api-claims.py` cannot see this. `INERT_DECORATOR_USE` matches
# `@client_state` only, and extending it to `@optimistic` reports ~230 sites —
# the N-point-fix antipattern #2656 was filed to avoid, and wasted work if
# #2699 removes the decorator. So the machine-facing surface gets its own pin
# instead: whatever an AI agent copies out of `DECORATORS` must carry the
# marker IN THE COPIED TEXT, not in a sibling `description` field it may not
# read (the argument #2694 made for `@client_state`, which #2696 found had not
# been applied to the other three).

#: The decorators that stamped metadata nothing in the shipped client read, until
#: djust 2.0 removed them (#4006). `@debounce` / `@throttle` left this set in
#: #2656 — the client gate is `static/djust/src/05-handler-rate-limit.ts` — and
#: `test_wired_decorators_are_not_marked_inert` holds that line.
REMOVED = {"@optimistic": "#2699", "@client_state": "#2680"}

#: Decorators whose client half IS implemented, keyed by the module that
#: implements it. A stale INERT marker on one of these is the mirror-image
#: failure: an agent avoids a working feature because a doc says not to.
NOW_WIRED = {
    "@debounce": "05-handler-rate-limit.ts",
    "@throttle": "05-handler-rate-limit.ts",
    "@cache": "_internal/transport/handler_cache.py",
}


def _entry(name: str) -> Any:
    from djust.schema import DECORATORS

    matches = [d for d in DECORATORS if d.get("name") == name]
    assert len(matches) == 1, f"expected exactly one {name} entry, got {len(matches)}"
    return matches[0]


def test_the_removed_inert_decorators_are_not_in_the_schema() -> None:
    """#4006 removed `@optimistic` and `@client_state` in 2.0. The schema an AI
    agent reads must not offer them any more (it used to carry them, marked INERT,
    #2694 / #2696)."""
    from djust.schema import DECORATORS

    names = {d.get("name") for d in DECORATORS}
    assert not names & set(REMOVED), names & set(REMOVED)


def test_wired_decorators_are_not_marked_inert() -> None:
    """The inverse pin: a stale caveat is as wrong as a missing one.

    `@debounce` and `@throttle` were marked INERT in #2655 and implemented in
    #2656. If a future edit re-adds the caveat — or the implementation is
    reverted without updating the schema — an agent is told to avoid a
    working feature, which is the #2656 failure with the sign flipped.
    """
    for name, module in NOW_WIRED.items():
        entry = _entry(name)
        blob = entry["description"] + " ".join(entry["usage"])
        assert "INERT" not in blob and "inert" not in blob, (
            f"{name} is implemented ({module}) but its schema.py entry still calls "
            f"it inert — see #2656"
        )

    for name in ("@debounce", "@throttle"):
        assert "05-handler-rate-limit.ts" in _entry(name)["description"], (
            f"{name}'s schema.py description should name the module that implements "
            "it, so the claim is checkable rather than merely asserted"
        )


# --- the `dj-submit` description is what an agent reads about form reset ------
#
# `DIRECTIVES["dj-submit"]["description"]` said the client "Calls
# e.preventDefault() and e.target.reset()". It does not reset anything: the
# client never calls `e.target.reset()` in the submit handler (an unreferenced
# `client.js.backup` that did was deleted in #3308). The live client clears a form only when the server's response frame carries
# `reset_form` (02-response-handler.ts), which `FormMixin.reset_form()` — or a
# handler setting `_should_reset_form` — arranges. An AI assistant that trusts
# the old sentence will wait for a reset that never comes.

CLIENT_SRC = ROOT / "python" / "djust" / "static" / "djust" / "src"


def _js_code(path: Path) -> str:
    """A client source file with whole-line `//` and `*` comments dropped."""
    return "\n".join(
        ln
        for ln in path.read_text(encoding="utf-8").splitlines()
        if not ln.lstrip().startswith(("//", "*", "/*"))
    )


def _dj_submit_description() -> str:
    from djust.schema import DIRECTIVES

    matches = [d for d in DIRECTIVES if d.get("name") == "dj-submit"]
    assert len(matches) == 1, f"expected exactly one dj-submit entry, got {len(matches)}"
    return str(matches[0]["description"])


def test_dj_submit_description_does_not_claim_an_automatic_form_reset() -> None:
    description = _dj_submit_description()
    assert "e.target.reset()" not in description, (
        "dj-submit's schema.py description says the client calls e.target.reset(). "
        "It does not: the client resets a form only when the server response carries "
        "`reset_form` (02-response-handler.ts). Say who asks for the reset instead."
    )
    assert "_should_reset_form" in description and "FormMixin.reset_form()" in description, (
        "dj-submit's description should name the server-side mechanism that resets the "
        "form (FormMixin.reset_form() / the _should_reset_form flag), so an agent knows "
        "what to call instead of writing client JS to clear it."
    )


def test_generated_ai_context_does_not_teach_an_automatic_submit_reset() -> None:
    """The text that actually reaches CLAUDE.md / .cursorrules / copilot."""
    from djust.management.commands.djust_ai_context import _generate_content
    from djust.schema import get_framework_schema

    framework = get_framework_schema()
    for fmt in ("claude", "cursor", "copilot"):
        content = _generate_content(framework, {}, fmt)
        assert "e.target.reset()" not in content, f"{fmt} context teaches e.target.reset()"
        assert "_should_reset_form" in content, f"{fmt} context lost the reset mechanism"


def test_the_client_does_not_reset_a_form_on_submit_itself() -> None:
    """The premise of the description above, checked against the shipped source.

    If the client ever starts resetting on submit, this fails and the
    description has to change with it — rather than the two silently drifting
    apart again.
    """
    binding = (CLIENT_SRC / "09-event-binding.ts").read_text(encoding="utf-8")
    start = binding.index("async function _handleDjSubmit(")
    submit_handler = binding[start : binding.index("\n}\n", start)]
    assert ".reset(" not in submit_handler, (
        "_handleDjSubmit now resets the form itself; update dj-submit's schema.py "
        "description (and docs/website/guides/forms.md) to say so."
    )

    # Since #4129 the reset lives in one helper, applyFormReset, called for every
    # answer to an event (an ack included) on the socket, SSE and fallback paths.
    response = (CLIENT_SRC / "02-response-handler.ts").read_text(encoding="utf-8")
    start = response.index("function applyFormReset(")
    helper = response[start : response.index("\n}\n", start)]
    assert "if (!data || !data.reset_form) return;" in helper and "form.reset()" in helper, (
        "the server-requested reset path moved; re-check dj-submit's schema.py description"
    )
    # Since #3658 both transports apply every ``render`` frame through
    # 02c-frame-dispatch.ts: applyRenderFrame -> applyRenderDom, which hands an
    # answer (an ack included) or a ``reset_form`` frame to handleServerResponse,
    # and that calls applyFormReset.
    assert (
        "applyFormReset(data, triggerElement)"
        in response.split("async function handleServerResponse(", 1)[1]
    ), "handleServerResponse no longer calls applyFormReset; re-check dj-submit's description"
    dispatch = (CLIENT_SRC / "02c-frame-dispatch.ts").read_text(encoding="utf-8")
    start = dispatch.index("async function applyRenderDom(")
    apply_dom = dispatch[start : dispatch.index("\n}\n", start)]
    assert "data.reset_form" in apply_dom and "await handleServerResponse(" in apply_dom, (
        "applyRenderDom no longer hands a reset_form frame to handleServerResponse; "
        "re-check dj-submit's schema.py description"
    )
    for transport in ("03-websocket.ts", "03b-sse.ts"):
        source = (CLIENT_SRC / transport).read_text(encoding="utf-8")
        assert "await applyRenderFrame(this, data)" in source, (
            "%s no longer applies render frames through applyRenderFrame; re-check "
            "dj-submit's schema.py description" % transport
        )
    # The description names the form the client actually resets (#4129 review).
    description = _dj_submit_description()
    assert "first <form>" not in description and "reset_submitted_form()" in description


def test_dj_target_is_documented_as_inert_where_agents_read_it() -> None:
    """`dj-target` is read, then dropped before the event is sent.

    `_djTargetSelector` is stripped in 11-event-handler.ts, so nothing scopes
    the server re-render to the named element. Both the generated schema and the
    template cheat sheet have to say so.
    """
    from djust.schema import DIRECTIVES

    (entry,) = [d for d in DIRECTIVES if d.get("name") == "dj-target"]
    assert str(entry["description"]).startswith("INERT"), (
        "dj-target is dropped by the client; its schema.py description must say it is inert"
    )

    # The marker must travel with the pasteable snippet, not only the description
    # (#2696): an agent copies `example`, not the sentence above it.
    assert "INERT" in str(entry.get("example", "")), (
        "dj-target's schema.py `example` is what an agent pastes; it must carry the "
        "INERT marker (or be dropped). A marker in `description` does not travel with it."
    )

    # Where the selector lives in the client. Pinning a literal strip expression
    # (`key === '_djTargetSelector'`) failed on a harmless refactor of the strip
    # site, and could not see a NEW consumer added before it. Pin the census
    # instead: the identifier is written by the three binders and named exactly
    # once more, by the strip site. A fifth occurrence is a consumer, and the
    # claim "dropped before the event is sent" needs re-checking.
    census = {
        path.name: len(re.findall(r"_djTargetSelector", _js_code(path)))
        for path in sorted(CLIENT_SRC.glob("*.[jt]s"))
    }
    census = {name: n for name, n in census.items() if n}
    assert census == {"09-event-binding.ts": 3, "11-event-handler.ts": 1}, (
        "`_djTargetSelector` moved. Expected exactly the three writers in "
        "09-event-binding.ts (click, change, keyboard) and the one strip site in "
        "11-event-handler.ts; re-check that the selector is still dropped before the "
        f"event is sent, then update dj-target's description. Found: {census}"
    )
    # Second census, on the attribute itself: a new reader of `dj-target` that
    # does not go through `_djTargetSelector` would be invisible to the first.
    readers = {
        path.name: len(re.findall(r"""['"]dj-target['"]""", _js_code(path)))
        for path in sorted(CLIENT_SRC.glob("*.[jt]s"))
    }
    readers = {name: n for name, n in readers.items() if n}
    assert readers == {"09-event-binding.ts": 3}, (
        "a new reader of the `dj-target` attribute appeared (or a binder stopped reading it). "
        "Expected exactly the click, change and keyboard binders in 09-event-binding.ts; "
        f"re-check that the selector is still inert. Found: {readers}"
    )
    binding = _js_code(CLIENT_SRC / "09-event-binding.ts")
    assert len(re.findall(r"params\._djTargetSelector\s*=", binding)) == 3, (
        "dj-target's three writers (click, change, keyboard) changed shape"
    )

    cheatsheet = (ROOT / "docs" / "website" / "guides" / "template-cheatsheet.md").read_text(
        encoding="utf-8"
    )
    line = next(ln for ln in cheatsheet.splitlines() if 'dj-target="#selector"' in ln)
    assert "scoped DOM updates" not in line and "INERT" in line, (
        "template-cheatsheet.md must not present dj-target as scoping updates"
    )
