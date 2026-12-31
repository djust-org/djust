# Pull Request Review Checklist

This document outlines the mandatory checks that must be evaluated when reviewing any Pull Request to djust.

## Native-first application review

- [ ] New application helpers/mixins identify the product behavior they add and
  the native Django/djust capability considered. Prefer native declarations and
  hooks to duplicate plumbing; services are not mandatory for every write.
- [ ] Framework accommodations include a version, reproduction, issue and removal
  condition. Test the behavior claimed, not just successful rendering.
- [ ] Application examples follow [the conventions](ai/conventions.md).

## 🔍 Pre-Review Quick Checks

- [ ] **PR Title** follows format: `[type]: brief description` (e.g., `feat:`, `fix:`, `docs:`, `refactor:`)
- [ ] **PR Description** includes purpose, changes, and testing approach
- [ ] **Breaking Changes** are clearly identified and documented
- [ ] **Linked Issues** are referenced (if applicable). Each issue that should be closed by the PR must appear on its own line using GitHub closing keywords (e.g., `Closes #123`). Multiple issues must be listed one per line. Specifically AVOID:
  - **Bare comma-list**: `Closes #123, #456, #789` — only the *first* issue closes; GitHub's auto-close parser requires a closing keyword to precede EACH ref. Bit PR #1225 (#1195 closed; #1196-#1200 left open) and PR #1226 (#1037 closed; #1039-#1079 left open) within 24 hours of each other in the v0.9.1 release-prep arc. **Programmatic enforcement**: `scripts/check-no-comma-list-closes.py` (pre-push hook) flags this pattern in branch commit messages. See #1227.
  - **Inline keyword-repeated form is OK**: `Closes #123, closes #456` (each ref has its own keyword) — works correctly, but one-per-line is clearer.
  - **Parenthesized form**: `(closes #1173, closes #1174)` — neither issue closes; GitHub's auto-close parser does not recognize closing keywords inside parens. Validated against PR #1176 (v0.9.2) which used this form in its title and silently failed to close the two issues it was meant to close.
  - **Always prefer the PR body** over the title for closing keywords. The body has unlimited length and is preserved verbatim, eliminating the parenthesized-form trap above and any other title-shape constraints.
- [ ] **Target Branch** is correct (typically `main` for releases)
- [ ] **All new files are tracked** — `git status` shows no untracked files that should be part of the PR. Tests must not depend on files absent from the diff

## 🧪 Testing Requirements

### Test Coverage

- [ ] **New features have tests** - All new functionality must include unit/integration tests
- [ ] **Bug fixes have regression tests** - Prevent the same issue from recurring
- [ ] **Test coverage maintained** - No significant decrease in overall test coverage
- [ ] **Edge cases covered** - Tests include error conditions and boundary cases
- [ ] **Existing tests pass** - All pre-existing tests continue to pass
- [ ] **Integration tests pass** - End-to-end verification that features work together, not just unit tests in isolation

### Test Quality

- [ ] **Tests are deterministic** - No flaky or randomly failing tests
- [ ] **Test names are descriptive** - Clear what is being tested and expected outcome
- [ ] **Test isolation** - Tests don't depend on other tests or external state
- [ ] **Test-implementation alignment** - Tests actually import and exercise the code in the PR. No references to phantom modules, renamed tags, or APIs that don't exist in the diff
- [ ] **Import names match shipped code** - Template tag library names, module paths, and class names used in tests match the actual files in the PR diff
- [ ] **Performance tests** for features affecting rendering/VDOM (if applicable)
- [ ] **Misleading existing tests are part of the bug.** When fixing a check or invariant, audit the existing tests for fixtures that exemplify the broken behavior the issue describes. If you find one, *update* it — don't just add a new test. A test that passes for the wrong reason is worse than no test, because future readers assume the contract is locked when it isn't. *Source: PR #1008 (issue #1003) — `test_c011_passes_when_output_exists` had been writing an 18-byte placeholder and asserting no C011 fired, which was exactly the bug. See `docs/development/check-authoring.md` for the canonical example.*
- [ ] **Empirical canary for tooling/lint PRs** — for any PR whose central claim is "catches bug class X" (lint extensions, static analysis additions, new system checks, AST walkers, etc.), Stage 11 review must construct a synthetic bug-trigger of class X (ideally by copying a real pre-fix shape from history), run the tool against it, and confirm the tool reports the trigger. Cite the file:line of the synthetic trigger in the review comment. Empirical canary > inspection-only review for tooling correctness claims. *Source: PR #1455 (depth-N walker) Stage 11 — reviewer flipped `var _activeHooks` → `let _activeHooks` in a bundle copy and ran the lint, confirming it caught the exact #1370 transitive chain at depth 3. See CLAUDE.md "Process canonicalizations from v0.9.6-2 retro arc" for the case study.*
- [ ] **Gate-the-change-off tautology self-test (Action #1200 left-shift)** — after writing new tests + verifying they pass, temporarily revert the change under test (set a flag to False, comment out the new behavior, gate it on an always-False conditional, etc.). Re-run the tests. Confirm AT LEAST ONE of the new tests fails — preferably the most behavior-meaningful one. Restore the change. If all tests still pass with the change gated off, AT LEAST ONE test is tautological — fix before reporting tests pass. Applies at Stage 5 (implementer) and Stage 11 (reviewer). *Source: PR #1466 — 4 of 7 first-pass tests were tautological (mocked the session / proxied via HTTP-path POST / reproduced logic in pytest); Stage 11 reviewer caught them via this exact gate-off check; Stage 13 fix-pass replaced one with a real WebsocketCommunicator integration test that the gate-off check empirically validates. See CLAUDE.md "Process canonicalizations from v0.9.7-2 retro arc" for the case study.*
- [ ] **Deprecation-warning stacklevel is probe-verified** — for every `warn_deprecated()` / `warnings.warn()` call site touched (added, moved, or wrapped in a new frame), there must be a test that emits the warning via the *public* entry point and asserts the captured warning's `filename` (and `lineno`) resolve to the **caller's** module — not to `djust/_deprecation.py` or any djust-internal frame. Asserting only the message text and category is insufficient: it does not catch a wrong `stacklevel`, which silently points users at framework internals. Capture with `warnings.catch_warnings(record=True)` and assert e.g. `w[0].filename.endswith("test_module.py")`. Each added wrapper frame between the deprecated entry point and `warn_deprecated` requires `stacklevel` to increase by one. *Source: PR #1488 Stage 7 — 14 implementer tests asserted message + category but never where the warning points; Stage 7 caught 2 real `stacklevel` bugs. Left-shifted to a Stage-5 implementer requirement here. See `python/djust/_deprecation.py` for the `stacklevel` contract.*

## 💻 Code Quality

### Architecture & Design

- [ ] **Follows djust patterns** - Consistent with existing codebase architecture
- [ ] **Single responsibility** - Functions and classes have clear, focused purposes
- [ ] **Appropriate abstractions** - No over-engineering or under-engineering
- [ ] **No code duplication** - Shared logic is properly abstracted
- [ ] **No duplicate constants across files** — When two files in the same PR define the same constant (literal `set` / `dict` / `tuple` / regex / string), make one file the canonical source and have the other import from it. PR #1204 (RichSelect variants) defined an identical 8-element `_BUILTIN_VARIANTS` set in both `rich_select.py` and `djust_components.py`; PR #1231 had to consolidate later. CodeQL flagged the orphan via `py/unused-global-variable`. Catch at Stage 7 self-review by grepping for the constant name across the diff. *Source: PR #1231 retro / CodeQL alert #2287.*
- [ ] **Separation of concerns** - UI, business logic, and data access properly separated
- [ ] **Core does not import the libraries** - Core modules never gain an import of `djust.components` (its `base` runtime aside) or `djust.theming`; the library registers itself with core instead. `python/djust/tests/test_core_import_boundary.py` holds the list of old crossings, which may only shrink
- [ ] **Surface budget** - A new `dj-*` attribute, setting or public class replaces an existing one, or the PR says why the existing ones cannot do it
- [ ] **No placeholder/stub implementations** - No hardcoded `return True`, simulated APIs, or fake data in shipped code. If a feature isn't ready, mark it clearly as `NotImplementedError` or exclude it from the PR
- [ ] **No simulated/stub code** - Comments containing "simulate", "would be implemented", "in a real implementation", or "for now" indicate incomplete code that should not ship
- [ ] **Dual-path wiring** - Features touching mount, lifecycle, events, or state must be wired into BOTH `LiveViewConsumer` (WebSocket in `websocket.py`) AND `RequestMixin.get/post` (HTTP in `mixins/request.py`). Missing one creates silent failures — e.g., auth hooks that only enforce on WebSocket *(PRs #568, #569)*
- [ ] **Mixin wiring checklist** - New mixins must verify: (a) added to LiveView MRO, (b) exported from `__init__.py`, (c) consumer calls flush/process methods, (d) client JS routes the new command type, (e) HTTP request path calls mixin methods *(PRs #568, #569)*
- [ ] **Test file location** - Test files must be in a directory listed in pytest `testpaths` (`pyproject.toml`). Tests in unlisted directories are never executed *(PR #570)*
- [ ] **Framework-internal attrs filter sync** — If you added a new framework-set attribute on `LiveView` / `LiveComponent` (anything assigned by mount/dispatch/lifecycle code rather than user code), did you also add it to `_FRAMEWORK_INTERNAL_ATTRS` in `python/djust/live_view.py`? The frozenset is the single source of truth for `get_state()` filtering — missing entries silently leak into reactive-state debug payloads + the client-side state mirror. *Source: ADR-012 / issue #962 / PR #1002.*
- [ ] **Dogfood pass for new CLI tools** — Any new CLI tool that reports on project state (`djust_audit`, `djust_typecheck`, `djust_check`, etc.) must be dry-run against the demo project before commit. v0.5.1 `djust_typecheck` originally produced 230+ lines of false positives; a dogfood pass caught it pre-commit. *Source: Retro v0.5.1 / Action Tracker #145 / GitHub #1060.*

### Python Code Standards

- [ ] **Type hints** are present for all public APIs and complex functions
- [ ] **Docstrings** follow Django/djust conventions for public methods/classes
- [ ] **Exception handling** uses existing djust logging system (see below)
- [ ] **Django best practices** - Proper use of querysets, managers, etc.
- [ ] **Security considerations** - No SQL injection, XSS, or other vulnerabilities

### Rust Code Standards (if applicable)

- [ ] **cargo fmt** has been run - Code is properly formatted
- [ ] **cargo clippy** warnings addressed - No lint warnings
- [ ] **Error handling** uses appropriate Result types
- [ ] **Memory safety** - No unsafe code without justification
- [ ] **Performance implications** considered for VDOM-affecting changes

### Shell Scripts Processing Git Output

<!-- shell-git-output-safety -->

- [ ] **NUL-delimited reads for git path output** — Any shell script that processes paths from `git diff --name-only`, `git ls-files`, `git status --porcelain`, etc. must read NUL-delimited (`-z` flag) into a bash array, then pass via quoted array expansion + `--` separator. Filenames with spaces or glob metacharacters (`*`, `?`, `[`) silently corrupt under newline-split + word-split. Reference: PR #1470 first-pass shipped `git add $STAGED` inside a wrapper specifically written to prevent ruff-bounce friction — Stage 11 caught it before merge. Pattern (macOS bash 3.2 compatible):

  ```bash
  STAGED=()
  while IFS= read -r -d '' f; do
      STAGED+=("$f")
  done < <(git diff --cached -z --name-only --diff-filter=ACMR)

  # Consume via quoted array expansion + `--` separator:
  git add -- "${STAGED[@]}"
  uvx pre-commit run --files "${STAGED[@]}"
  ```

  AVOID: `STAGED=$(git diff --cached --name-only)` + `git add $STAGED`. Source: Action Tracker #256 / #1473.

### JavaScript Code Standards

- [ ] **Types check** - `npm run typecheck` passes; a new `any`, `as` or `!` has a reason
- [ ] **ESLint rules** pass - Code follows project style guide
- [ ] **No console.log** in production code without debug guard - All `console.log` calls must be wrapped in `if (globalThis.djustDebug)` guards. Unguarded logging is auto-rejected
- [ ] **Generated JS follows same rules** - Python code that generates JavaScript strings (e.g., service worker generators, template tags) must also avoid `console.log` and use proper escaping
- [ ] **New JS feature files have tests** - Each new file in `static/djust/src/` must have a corresponding test file in `tests/js/`
- [ ] **Post-DOM-update uses `reinitAfterDOMUpdate()`** - After any DOM replacement (html_update, morph, innerHTML, etc.), call `reinitAfterDOMUpdate()` instead of manually calling `initTodoItems`, `bindLiveViewEvents`, `updateHooks`, and `bindModelElements` individually. This ensures new DOM paths automatically get all re-initialization steps
- [ ] **Browser compatibility** maintained for supported versions
- [ ] **Security considerations** - No XSS vulnerabilities, proper sanitization

## 🚨 Exception Handling Requirements

**MANDATORY: All exceptions must use the existing djust logging system**

### Python Exception Handling

- [ ] **Use djust logger** instead of print statements or bare exceptions:

  ```python
  import logging
  logger = logging.getLogger(__name__)
  ```

# Correct

try:
    risky_operation()
except ValueError as e:
    logger.error("Operation failed: %s", str(e), exc_info=True)
    raise

# Incorrect - Don't do this

except ValueError as e:
    print(f"Error: {e}")  # ❌ No print statements
    pass  # ❌ No silent failures

```
- [ ] **Use `%s` formatting in logger calls, not f-strings** - Django convention; avoids formatting strings that may never be emitted:
```python
# Correct
logger.error("Operation failed for key %s: %s", key, err, exc_info=True)

# Incorrect - f-string is evaluated even when log level is disabled
logger.error(f"Operation failed for key {key}: {err}")
```

- [ ] **Appropriate log levels** used:

  - `logger.error()` - For errors that affect functionality
  - `logger.warning()` - For recoverable issues
  - `logger.info()` - For important operational events
  - `logger.debug()` - For detailed troubleshooting info

- [ ] **Include context** in log messages - User ID, tenant, operation details

- [ ] **Use exc_info=True** for exceptions to capture stack traces

- [ ] **No silent failures** - All exceptions are logged or re-raised appropriately

### JavaScript Exception Handling

- [ ] **Use djust debug system** for client-side errors:

  ```javascript
  // Correct - Use djust error reporting
  window.djust.reportError('Operation failed', error);
  ```

// Incorrect
console.error(error); // ❌ Won't be captured in production

```
## 📖 Documentation Requirements

### Code Documentation
- [ ] **Public APIs documented** - All public methods/classes have docstrings
- [ ] **Complex logic explained** - Non-obvious code has inline comments
- [ ] **Type annotations** serve as documentation for function signatures
- [ ] **Examples provided** for new features or complex APIs

### User Documentation
- [ ] **New features documented** - User-facing changes have guide updates
- [ ] **Breaking changes documented** - Migration path provided
- [ ] **Changelog fragment added** - `changelog.d/<issue-or-slug>.<section>.md` with the bullet (mandatory for `feat:` and `fix:` PRs). Do NOT edit `CHANGELOG.md`'s `[Unreleased]` directly; the release cut compiles fragments. See `changelog.d/README.md`
- [ ] **Generated doc entries added** - a new system check has `docs/checks/<ID>.md` with an ID from `make new-check-id`, a removed name has a `docs/removed/2.0/` row, and `make generated-docs` was run; nothing edited by hand between `BEGIN GENERATED` / `END GENERATED` markers (#4080)
- [ ] **API references updated** - If public API changes
- [ ] **No internal tracking documents** - Completion checklists, internal status docs (e.g., `*_COMPLETE.md`), and private planning docs must not be committed to the public repo

### Developer Documentation
- [ ] **Architecture decisions documented** - Design rationale explained
- [ ] **Performance implications noted** - If changes affect performance
- [ ] **Security considerations documented** - For security-sensitive changes

## 🔒 Security Review

### Input Validation
- [ ] **User input validated** - All user data is properly sanitized/validated
- [ ] **SQL injection prevention** - Proper use of parameterized queries
- [ ] **XSS prevention** - Template output is properly escaped
- [ ] **No `|safe` on user input** - The `|safe` filter must only be used on server-generated HTML, never on user-controlled values
- [ ] **Fuzz tests pass** - `LiveViewSmokeTest` mixin covers XSS and crash testing for new views
- [ ] **Template tags escape user input** - Any use of `mark_safe()` must escape interpolated values with `django.utils.html.escape()` or `django.utils.html.format_html()`. Never inject raw parameters into HTML or JavaScript strings
- [ ] **`mark_safe` XSS-trace audit** — For every new `mark_safe` call, trace each interpolated input back to a server-validated source. PR #1074's reviewer traced cookie inputs through `registry.has_theme/has_preset` validation in `get_state()` to confirm no XSS surface; making this a checklist item locks the discipline. *Source: Retro v0.8.2 / Action Tracker #153 / GitHub #1078.*
- [ ] **JS string context uses `json.dumps()`** - Values embedded in JavaScript strings use `json.dumps()` for escaping, not HTML `escape()` which is insufficient for JS contexts
- [ ] **CSRF protection** maintained - No bypass of Django's CSRF protection
- [ ] **No unjustified `@csrf_exempt`** - New endpoints must not use `@csrf_exempt` without documented justification. Service worker / API endpoints should use token-based auth instead

### Access Control
- [ ] **Authentication required** where appropriate
- [ ] **Authorization enforced** - Users can only access allowed resources
- [ ] **Tenant isolation maintained** - Multi-tenant security not compromised
- [ ] **Rate limiting** considered for new endpoints

### Transport chokepoint (#1646)

The mount / event / state-apply surface is reached over multiple transports
(WebSocket, SSE, the generic `ViewRuntime`). The recurring failure mode is
parallel-path drift: one transport gains (or keeps) a security control that a
sibling transport lacks, so the same payload is neutralized on one path and
lands verbatim on another. Keep every transport behind the shared chokepoint.

- [ ] **Route through the shared chokepoint** - Any new transport or message
  handler routes mount / event / state-apply through the shared `djust.security`
  chokepoint + `ViewRuntime`, not a hand-rolled per-transport path.
- [ ] **New controls live in `security/` / `runtime.py`** - Any new security
  control (URL validation, allowlist, key-application guard) lives in
  `security/` or `runtime.py` so every transport inherits it — never in a
  single transport module.
- [ ] **Structural net is green** - New `location.href` /
  `setattr(view, …)` / `import_module(view_path)` / `factory.get(client_url)`
  sites are flagged by `test_mount_chokepoint_structural.py`; if you add a
  sanctioned one, update its whitelist deliberately (with a justifying comment).
  Add a new transport's mount entry point to the adapter registries in
  `test_transport_parity_security.py` so the parity cases cover it.

### Data Protection
- [ ] **Sensitive data handling** - No passwords/keys in logs or responses
- [ ] **Privacy considerations** - PII handling follows regulations
- [ ] **Exclusion/filter-rule changes — enumerate the OLD rule's matches** - When a change replaces a security-relevant exclusion or filter rule (file-exclusion lists, deny patterns, sanitizer allowlists), enumerate every input shape the OLD rule matched and confirm the NEW rule still matches each one. "Does the new rule reject the over-matches" is a different question from "does the new rule still reject everything the old rule rejected." PR #1519's first pass narrowed sensitive-file exclusion from substring to exact-match, which would have shipped `.env.production` / `db.sqlite3-wal` into deploy tarballs; Stage 8 caught it by constructing the falsifying case. *Source: Retro v1.0.0rc3 / GitHub #1505.*

### Secure defaults for new features (#1856)

A new feature is **secure-by-default** when removing every project-specific
override still leaves it locked down. djust has four proven secure-default
patterns; a new feature should *copy* the matching one rather than re-derive the
controls. The full catalog (threat, canonical `file:symbol`, and copy-shape for
each) is in [`docs/SECURE_DEFAULTS.md`](SECURE_DEFAULTS.md).

- [ ] **Serializes models/user data? Start from the denylist** - Use the
  `_resolve_sensitive_fields()` floor (`serialization.py`); never start from
  "expose all fields". The `_ALWAYS_EXCLUDED_FIELDS` floor
  (`password`/`is_superuser`/`is_staff`) is unconditional — an allowlist must
  not opt it back in. *(SECURE_DEFAULTS.md pattern 1.)*
- [ ] **Accepts state echoed back from the client? Sign + verify** - Sign on
  emit, verify on receive (`ClientSnapshot.capture` / `.restore` in
  `_exposure_snapshots.py` is the model), bind the token to who may send it
  back, and treat a failed verdict as reject-and-fall-through. The signature
  covers **declared client fields** only — do not store auth/ownership/PII in
  `_*` attrs expecting integrity (the private-attr restore path is unsigned).
  *(SECURE_DEFAULTS.md pattern 2.)*
- [ ] **Adds an endpoint / diagnostic surface? Fail closed, non-disclosing** -
  Does this new endpoint/feature **fail closed**? Gate it with a precedence
  ladder whose **default branch denies**, enforced inside the view, returning a
  **non-disclosing 404** (never 403 — a 403 confirms the endpoint exists). Mirror
  `api/openapi.py:_openapi_gate` (DEBUG → opt-in-setting → authenticated → 404)
  or `observability/views.py:_gate` (DEBUG → direct local request → token → 404).
  *(SECURE_DEFAULTS.md pattern 3.)*
- [ ] **Writes attributes from input? Use `safe_setattr`** - Route every
  untrusted-key write through `safe_setattr(..., allow_private=False)`; pass
  `allow_private=True` only for trusted server-side keys. *(SECURE_DEFAULTS.md
  pattern 4.)*
- [ ] **Adds a security control on a transport? Extend the anti-drift nets** -
  Put the control in `security/` or `runtime.py` so every transport inherits it
  (never per-transport — #1646). If it adds a security control on a transport,
  did you add a parity axis in `test_transport_parity_security.py` AND a
  concern-4 pin in `test_mount_chokepoint_structural.py`
  (`TestMountOrchestrationChokepoint`)? See the **Transport chokepoint (#1646)**
  subsection above.

### CSP-Strict Defaults for New Client-Side Framework Code

Any new framework feature that emits HTML must default to a CSP-strict
shape so deployments running `script-src 'self'` (no `'unsafe-inline'`,
no `'unsafe-eval'`) work without configuration. Canonicalized in v0.9.1
retro / Action Tracker #183 / GitHub #1175.

- [ ] **No inline `<script>` blocks** - new client-side behavior lives in
  external static JS modules served from `python/djust/...static/`
- [ ] **No inline event handlers** - no `onclick=`, `onchange=`,
  `oninput=`, etc. in emitted HTML
- [ ] **Auto-bind via marker class or attribute** - the static JS module
  attaches a delegated listener on `document` (or root) and dispatches
  based on a marker (CSS class OR HTML attribute) set on the emitted
  element. Two real patterns: marker CSS class
  (`tr.data-table-row-clickable` in PR #1170) and marker attribute
  (`[dj-track-static]` in `39-dj-track-static.ts`, `[dj-submit]` on
  forms in `09-event-binding.ts`). Compose with `MutationObserver` for
  morphdom-managed regions.
- [ ] **CSP nonce only when genuinely required** - inline `<script>` is
  only acceptable when the activator must run synchronously inline (rare;
  the lazy-fill case from #1147 is the canonical exception). When that's
  unavoidable, propagate `request.csp_nonce` per the #1147 pattern.
- [ ] **External-module shape canonical references**:
  - `python/djust/components/static/djust_components/data-table-row-click.js`
    + `tr.data-table-row-clickable` marker class (PR #1170, the cleanest
    example).
  - `python/djust/static/djust/src/50-lazy-fill.ts` + `<dj-lazy-slot>`
    custom element (PR #1138).
  - `python/djust/static/djust/src/39-dj-track-static.ts` + Phoenix-style
    `phx-track-static` parity attribute (existing pattern).

### Security Hot Spot Changes

If the PR modifies any file listed in [Security Hot Spot Files](SECURITY_GUIDELINES.md#security-hot-spot-files), the following additional requirements apply:

- [ ] **Hot spot files identified** - PR description lists which hot spot files are changed and why
- [ ] **Security reviewer assigned** - At least one reviewer with security expertise must approve (standard code review alone is not sufficient)
- [ ] **Targeted security tests included** - New or updated tests that exercise the specific security property affected by the change
- [ ] **Fuzz tests pass** - `LiveViewSmokeTest` runs clean if the change affects rendering, event dispatch, or state management
- [ ] **Banned patterns verified** - Confirmed no [banned patterns](SECURITY_GUIDELINES.md#banned-patterns) were introduced
- [ ] **Security documentation updated** - If the change alters security behavior (escaping rules, auth flow, rate limiting), `SECURITY_GUIDELINES.md` is updated

**Hot spot files include:** `websocket.py`, `security.py`, `auth.py`, `decorators.py`, `live_view.py`, `uploads.py`, `config.py`, `routing.py`, `templatetags/`, `tenants/`, `renderer.rs`, `filters.rs`, `djust_vdom/`, `static/djust/`. See [SECURITY_GUIDELINES.md](SECURITY_GUIDELINES.md#security-hot-spot-files) for the full list and rationale.

## ⚡ Performance Review

### Template & VDOM
- [ ] **Template efficiency** - No unnecessary loops or complex operations in templates
- [ ] **VDOM impact** considered - Changes to rendering pipeline are analyzed
- [ ] **Memory usage** - No memory leaks or excessive allocations
- [ ] **Caching appropriate** - Expensive operations are cached when possible

### Database
- [ ] **Query efficiency** - No N+1 queries or unnecessary database hits
- [ ] **Indexes considered** - New filters/ordering have appropriate indexes
- [ ] **Migration safety** - Database migrations are backwards compatible
- [ ] **Connection pooling** respected - No connection leaks

### Client-Side
- [ ] **JavaScript bundle size** - New JS doesn't significantly increase bundle
- [ ] **WebSocket usage** - Efficient use of WebSocket messages
- [ ] **DOM manipulation** - Client-side changes are efficient

## 🌐 Compatibility & Integration

### Browser Support
- [ ] **Supported browsers tested** - Works in Chrome, Firefox, Safari, Edge
- [ ] **Mobile compatibility** - Responsive design maintained
- [ ] **Accessibility** - Screen readers and keyboard navigation work

### Django Integration
- [ ] **Django version compatibility** - Works with supported Django versions
- [ ] **Third-party compatibility** - No conflicts with common Django packages
- [ ] **Settings configuration** - New settings are documented and have sensible defaults

### Deployment
- [ ] **Production readiness** - Code works in production environment
- [ ] **Environment variables** - All required configuration documented
- [ ] **Static files** - Proper handling of CSS/JS assets

## 🔄 Release Considerations

### Versioning
- [ ] **Semantic versioning** followed - Breaking changes increment major version
- [ ] **Feature completeness** - Features are complete, not partial implementations
- [ ] **Backwards compatibility** maintained unless major version change

### Migration Path
- [ ] **Upgrade instructions** provided for breaking changes
- [ ] **Deprecation warnings** for features being removed
- [ ] **Feature flags** used for gradual rollout (if appropriate)

## 📝 Review Process

### Initial Review
1. **Automated checks pass** - CI/CD pipeline is green
2. **Manual testing performed** - Reviewer has tested the changes locally
3. **Code walkthrough** - Complex changes are understood by reviewer
4. **Documentation reviewed** - All docs are accurate and complete

### Approval Criteria
- [ ] **All checklist items pass** - No unresolved issues remain
- [ ] **No unaddressed feedback** - All review comments are resolved
- [ ] **Test suite passes** - Full test suite runs without failures
- [ ] **Performance regression** - No significant performance degradation

### Final Steps
- [ ] **Squash commits** if needed - Clean commit history for main branch
- [ ] **Update branch** - Latest main branch merged if needed
- [ ] **Final CI check** - All automated tests pass one final time
- [ ] **Review verdict gate** - `scripts/check-pr-review-verdict.sh <pr>` exits 0. It reads the PR's reviews and comments as one timeline and requires the LAST verdict line (`APPROVE` / `REQUEST_CHANGES` at the start of a line, optionally after `Verdict:`; or a formal GitHub review state) to be `APPROVE` **and** to postdate the head commit (or be a review submitted against the head sha). Exit 1 = last verdict is `REQUEST_CHANGES`; 2 = no verdict at all (a self-review that never states one does not count); 3 = the approval predates the head (stale — re-review). To retract an approval, post a comment whose line starts with `REQUEST_CHANGES` — prose mentioning the token mid-sentence is not read as a verdict. The earlier gate only grepped for review-shaped text, so a `REQUEST_CHANGES` satisfied it and #2646 merged against a review that said "do not merge". *Source: #2661.*
- [ ] **CLAUDE.md updates suggested** - If the PR introduces new patterns, modules, security rules, or conventions that should be reflected in `CLAUDE.md`, suggest specific changes in the review feedback

## 🚫 Common Rejection Reasons

**Auto-reject if:**
- Uses `print()` statements instead of logging system
- Uses f-string formatting in logger calls instead of `%s` style
- `console.log` in production JS without `if (globalThis.djustDebug)` guard
- Introduces silent exception handling (`except: pass`)
- No tests for new functionality (Python or JavaScript)
- New JS feature files in `static/djust/src/` without corresponding test files in `tests/js/`
- Tests reference modules/APIs that don't exist in the PR
- Breaks existing functionality
- Security vulnerabilities identified (XSS, CSRF bypass, injection)
- `mark_safe()` used with unescaped interpolated values
- `|safe` template filter used on user-controlled variables (bypasses Rust auto-escaping)
- `@csrf_exempt` on endpoints without documented justification
- No documentation for user-facing changes
- No `changelog.d/` fragment for `feat:` or `fix:` PRs, or `CHANGELOG.md` `[Unreleased]` edited directly
- Internal tracking documents (e.g., `*_COMPLETE.md`) included in public repo
- Placeholder/stub implementations shipped as production code (e.g., `return True`, hardcoded fake data)
- Untracked files that tests depend on are missing from the PR
- Comments indicate incomplete code ("simulate", "would be implemented", "for now")
- Changes to [security hot spot files](SECURITY_GUIDELINES.md#security-hot-spot-files) without a security-qualified reviewer approval
- Hot spot file changes without targeted security tests covering the affected property
- Lifecycle/mount/event features only wired into WebSocket path but not HTTP path (dual-path requirement) *(PRs #568, #569)*
- New mixins missing any wiring step: MRO, `__init__.py` export, consumer hooks, client JS routing, HTTP path *(PRs #568, #569)*
- New system checks (V/C/S/T/Q codes) without corresponding test coverage
- Test files placed outside pytest `testpaths` (check `pyproject.toml [tool.pytest.ini_options] testpaths`) — tests that never run give false confidence *(PR #570)*
- Test files that fail at import time due to eager imports of unavailable modules *(PR #570)*
- Code generators/scaffolding with tests that only verify "it ran" without asserting on output content correctness (syntax, imports, routing patterns) *(PR #570 → #571)*
- Generated/scaffolded code containing silent exception handling (`except Model.DoesNotExist: pass`) — generated code teaches patterns, use logging *(PR #571)*

## 📋 Reviewer Responsibility

As a reviewer, you must:
- [ ] **Test the changes** locally in multiple scenarios
- [ ] **Verify all checklist items** - Don't approve incomplete reviews
- [ ] **Provide constructive feedback** - Help improve code quality
- [ ] **Ask questions** if anything is unclear
- [ ] **Consider long-term maintainability** - Not just immediate functionality

## 📞 When to Escalate

Escalate to project maintainers when:
- **Architecture changes** affect multiple components
- **Performance implications** are significant
- **Security concerns** are complex
- **Breaking changes** affect many users
- **Disagreement** between reviewer and author cannot be resolved

## 📁 Review Feedback

All PR review feedback must be saved to `pr/feedback/` for traceability:

- **File naming**: `pr-{number}-{short-description}.md` (e.g., `pr-235-v0.3.0-phoenix-rising.md`)
- **Contents**: Checklist evaluation, issues found, verdict (APPROVED / CHANGES REQUESTED), any checklist improvement suggestions, and any suggested updates to `CLAUDE.md` (e.g., new rules, project structure changes, updated patterns)
- **When**: After completing a review, before or alongside posting comments on the PR itself

This ensures review decisions are durable, searchable, and not lost in GitHub comment threads.

---

**Remember:** This checklist ensures djust maintains high quality, security, and performance standards. Every item serves a purpose in creating reliable, maintainable software.
```
