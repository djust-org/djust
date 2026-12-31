# djust Roadmap

> Current version: **1.2.0** (released 2026-09-23); next: **1.2.1** (non-breaking fixes) — Last roadmap refresh: 2026-09-24
> (v1.2.0 template-engine conformance arc opened).
>
> **v1.1.0 status**: all fourteen `v1.1.0-N` drain buckets are complete. Two items were
> deliberately carried past the release rather than dropped: **#2017** (dj-virtual ADR-026
> iteration 3) and **#1561** (bug-capture iter C, `priority:low`). #2017 has since
> SHIPPED in 1.1.1 — the flag defaults ON — once #2185 and #2194 gave its browser
> gate a working control arm. #1561 remains deferred.
>
> Note: individual table rows in the completed `v1.1.0-N` sections below are not all struck
> through; the authoritative per-bucket status is the **COMPLETE n/n ✅** line under each
> heading. Row-level cleanup is tracked separately.

This roadmap outlines what has been built, what is actively being worked on, and where djust is headed. Priorities are shaped by real-world usage across [djust.org](https://djust.org) and [djustlive](https://djustlive.com), and by feature parity goals with Phoenix LiveView 1.0 and React 19-level interactivity.

## Active plan: component conventions (ADRs 034–038; release unassigned)

Typed instance-scoped component outputs, Django-native form/object lifecycle,
strict event parameters, executable documentation/checks, and explicit exposure
are tracked in the [component-conventions implementation ledger](docs/adr/component-conventions-implementation.md).
That ledger is the authoritative task and acceptance list; these ADRs are not yet
accepted. Strict server parameter handling is opt-in and legacy remains the
default. Client collection and transport acceptance are incomplete, and the
explicit-exposure construction guard remains closed pending its safety gates.

## Milestone naming convention (adopted 2026-04-30)

Two name shapes appear in this roadmap, with distinct meanings:

| Shape | Meaning | Example | Becomes a release? |
|---|---|---|---|
| `v0.9.1` | An **actual release** (3-digit SemVer) | `v0.9.1`, `v0.10.0`, `v1.0.0` | Yes — gets a git tag, a CHANGELOG release entry, and a published version. |
| `v0.9.2-1` | A **drain bucket** — one planning iteration toward the next release (SemVer pre-release suffix `-N`) | `v0.9.2-1`, `v0.9.2-2`, `v0.9.2-3` | No — drain buckets accumulate into the next 3-digit release. SemVer-orders before the release: `v0.9.2-1 < v0.9.2`. |

**Why two shapes?** Drain buckets are work-in-progress checkpoints; releases are the user-facing artifact. Conflating them (the old scheme used `v0.9.1` for both, which is what produced 5 drain "milestones" between the v0.9.0 GA tag and the next planned tag) makes it ambiguous whether `v0.9.4` is a tagged release or a planning bucket. The new convention removes that ambiguity.

**Historical note**: ROADMAP entries `v0.9.1` through `v0.9.5` (already shipped) were drain buckets under the old naming; they are equivalent to `v0.9.1-1` through `v0.9.1-5` under the new convention. They are NOT being retroactively renamed (would invalidate cross-references in 50+ PRs, retro files, and CHANGELOG entries). The convention applies forward-only.

**Released**: `v0.9.1` cut 2026-04-30 (tag `v0.9.1`, GitHub Release published, PyPI live). Bundles 8 drain buckets + post-cleanup. Retro: RETRO.md §v0.9.1. Tracker carryovers (#1234, #1235, #1236) and the post-release SSE bug bundle (#1237) move into `v0.9.2-1` below.

## v1.3 drain — fixes on `main` after the ADR-034–039 merge

> `main` carries the 1.3 work (the ADR-034–038 stack, #2944/#2954, and ADR-039 accounts, #3067), so fixes merged to `main` from here ship in 1.3. They follow the 1.2.1 non-breaking policy. A fix that also applies to the 1.2.x line is marked as a backport candidate.

### v1.3.0-1 — Render context and accounts check (drain bucket → ships in 1.3)

*Kind:* log noise / correctness, check false positive.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#3061 — Full-template render and HTTP POST fallback send context-processor values (`messages`, `perms`, `request`, `user`) through the state normalizer: a "non-serializable value" warning on every page (also on 1.2.1: backport candidate for 1.2.2)~~ ✅ (#3070) | v1.3.0 |
| ~~**P2**~~ | ~~#3068 — Accounts check A102 ignores `ALLAUTH_TRUSTED_CLIENT_IP_HEADER` (ADR-039)~~ ✅ (#3070) | v1.3.0 |

### v1.3.0-2 — thread race + memory growth (drain bucket)

*Kind:* thread safety, unbounded memory, per-event waste. All three are on 1.2.1 too: backport to `1.2` for 1.2.2.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#3079 — `presence.tenant_scoped_presence_key` reads a partially initialised `djust.tenants.mixin` while another thread is importing it (`AttributeError`); take the class with a normal import, which waits on the module's import lock~~ ✅ (#3083; 1.2 backport #3084) | v1.3.0 |
| ~~**P1**~~ | ~~#3080 — Process RSS grows under WebSocket load and is never released. Root cause: `InMemoryStateBackend` never applied its TTL at runtime (only `djust clear` did), so every session's view state stayed for the life of the process. Expire on `get()`, sweep from `set()` at most once per `min(ttl, 60)` s; document the per-session cost and allocator retention~~ ✅ (#3083; 1.2 backport #3084) | v1.3.0 |
| ~~**P3**~~ | ~~`performance.MemoryTracker` retries `import psutil` on every event (about 42 µs when psutil is absent); probe once at module import~~ ✅ (#3083; 1.2 backport #3084) | v1.3.0 |

### v1.3.0-3 — multi-core rendering (#3074) ✅

*Kind:* performance / scalability. One process used about one core for LiveView work. The experiment on #3074 scaled one process to about 5 cores on free-threaded CPython 3.14t. These PRs productionise it, one per row, in order. Every behaviour change is opt-in, and stock behaviour stays the default. The exception is row 1: it releases the GIL during a render, which changes nothing but concurrency, so it is unconditional.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#3074 (1/7) — Release the GIL in `RustLiveView.render_with_diff` (detach around the pure-Rust render and VDOM diff; registry lookups attach before they lock)~~ ✅ (#3087) | v1.3.0 |
| ~~**P1**~~ | ~~#3074 (2/7) — Opt-in pinned session worker pool (`LIVEVIEW_CONFIG["worker_threads"]`): each WebSocket session stays on one thread; HTTP and SSE unchanged~~ ✅ (#3091) | v1.3.0 |
| ~~**P1**~~ | ~~#3004 / #3074 (3/7) — Scoped server push: reach a subset of a view's sessions (e.g. one room) instead of every session of the view~~ ✅ (#3096) | v1.3.0 |
| ~~**P2**~~ | ~~#3074 (4/7) — Event-loop offload: pre-event snapshot in the handler's hop, one worker hop per server-push turn, no per-message `close_old_connections` hop for channel-layer messages~~ ✅ (#3100) | v1.3.0 |
| ~~**P2**~~ | ~~#3074 (5/7) — Channels in-memory layer expiry sweep is O(n²) per broadcast round~~ ✅ (#3101: `djust.layers.InMemoryChannelLayer`) | v1.3.0 |
| ~~**P2**~~ | ~~#3074 (6/7) — Free-threaded `cp314t` wheels, and a CI job that runs a core subset on 3.14t with the GIL off~~ ✅ (#3102) | v1.3.0 |
| ~~**P2**~~ | ~~#3074 (7/7) — Guide: scaling a djust process across cores~~ ✅ (#3105) | v1.3.0 |

### v1.3.0-4 — overload behaviour (#3114)

*Kind:* memory under overload. snake-arena on 3.14t with `worker_threads=5` went from 134 MB to 1.3–1.5 GB of RSS under 192–256 clients and never gave it back. The dominant cause was Django's thread per HTTP request: each of hundreds of concurrent request threads left about 4 MB of free-threaded allocator heap resident. Push and channel-layer queues were measured bounded and are unchanged.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#3114 — `djust.worker_pool.PooledHTTP` (opt-in): HTTP requests run on a bounded pool of threads instead of one new thread each; pool threads start from an empty context; scaling guide "Memory under overload" (RSS per client, allocator retention, bounded queues)~~ ✅ (#3118) | v1.3.0 |
| ~~**P2**~~ | ~~#3116 — The diagnostic owner-slot ContextVar holds strong refs to the consumer and runtime; context copies (tasks started in a turn, threads on 3.14t) pin disconnected sessions. Store weak refs (ADR-038 code)~~ ✅ (#3167) | v1.3.0 |

### v1.3.0-5 — event-loop ceiling (#3095) ✅

*Kind:* performance / scalability. On free-threaded 3.14t with `worker_threads` and scoped push, snake-arena in production saturates at about 160 players with the asyncio event-loop thread at 0.87–0.97 of a core while the pool threads use about 3 cores. These rows take per-message work off the loop thread. Every behaviour change is opt-in or proven safe.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#3095 — `PresenceMixin` presence broadcasts respect `push_scope`: a join or leave wakes only the sessions sharing the presence key, not every room (`presence_broadcast_scoped` to choose)~~ ✅ (#3115; snake-arena #16) | v1.3.0 |
| ~~**P1**~~ | ~~#3095 — Profile the loop thread at 160–192 players (SIGALRM sampler) and move the CPU-heavy per-frame work into the worker pool, keeping per-session order~~ ✅ (#3123: loop thread −25–30% at 128–192 clients, −15% at 256–384) | v1.3.0 |
| ~~**P3**~~ | ~~#3095 — Evaluate several event loops per process on 3.14t (design note)~~ ✅ (design note on #3095; a 2-loop prototype held 512 clients where one loop collapsed; production mode → #3128) | v1.3.0 |

### v1.3.0-6 — multiple event loops (#3128)

*Kind:* performance / scalability. With the v1.3.0-5 savings, snake-arena on 1.3.0rc3 in production still saturates at about 160–192 players: the single asyncio event-loop thread reaches about 0.93 of a core while the worker pool has room. These rows run several event loops in one free-threaded process. Everything is opt-in; the default stays one loop.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#3128 — `djust.layers.MultiLoopInMemoryChannelLayer` (queues bound to no loop; cross-loop send and group send, per-channel order, capacity before the hand-off, loop-agnostic expiry sweep) and `djust serve --loops N` / `djust.multiloop.serve` (N uvicorn servers on one socket; GIL and channel-layer refusal; signals, lifespan per loop, shutdown)~~ ✅ (#3162) | v1.3.0 |
| ~~**P1**~~ | ~~#3128 — Audit of loop-bound state: SSE event POSTs hop to the session's loop, the `db_notify` listener is claimed by one loop, channel layers are created before the loops start; rules for app code in the scaling guide; 3.14t CI runs the multi-loop tests~~ ✅ (#3162) | v1.3.0 |
| ~~**P2**~~ | ~~#3128 — Measured guidance on N: snake-arena at 192–768 clients on 1, 2 and 4 loops (scaling guide)~~ ✅ (#3162) | v1.3.0 |
| ~~**P2**~~ | ~~snake-arena — the room clock starts, and decides an idle stop, under a `threading.Lock`, so two loops never start two clocks for one room or strand a room without one (app PR after the djust PR)~~ ✅ (snake-arena #25; merged, not deployed) | v1.3.0 |

### v1.3.0-7 — render cost per frame (audio) ✅

*Kind:* performance. An `AudioMixin` view paid for `{% djust_audio %}` on every frame: the bridged Python tag took the whole render context to read one string, and the mixin rebuilt the sound manifest (a `static()` lookup per sound) on every render. Non-breaking: same markup, same errors.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P2**~~ | ~~`{% djust_audio %}` rendered natively in Rust (byte-parity test against the Django-engine tag) and `AudioMixin`'s manifest built once per view, safe under free-threaded concurrency (3.14t CI test). Snake Arena: render 1.53 → 1.27 ms per frame, server CPU per frame 4.04 → 3.71 ms~~ ✅ (#3175) | v1.3.0 |

### v1.3.0-8 — free-threaded first-use class caches (#3151) ✅

*Kind:* correctness under free-threading. On snake-arena (3.14t, `PooledHTTP(threads=3)`), the first simultaneous page loads after a start returned 500: a first-use per-class cache written with `setattr(cls, ...)` resized a class `__dict__` that another thread was iterating. Non-breaking: no public API, default, wire or markup change.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#3151 — Every render, mount and dispatch walk of a class namespace iterates a snapshot (`djust._class_snapshot`: `namespace()`, `attribute_names()` for `dir()`), with no lock added; the Rust `bit in dir(current)` probe answers by membership; an AST gate blocks new live walks; the regression test runs in the 3.14t CI job~~ ✅ (#3176) | v1.3.0 |

### v1.3.0-9 — test git-env isolation (#3179) ✅

*Kind:* test-suite hygiene, with no runtime change. Test fixtures that inherited `GIT_DIR` wrote `user.name = Test`, `user.email` and `commit.gpgsign = false` into the real `.git/config`, so later commits were authored "Test". Same class as #2608 and `core.bare = true`.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#3179 — The pre-commit-wrapper and shared-git-config fixtures use `isolated_git_env()`; every test module that spawns git (14 swept) strips `GIT_EXECUTION_VARS` with an autouse fixture; the root `conftest.py` strips them for every test; `tests/test_git_env_guard_3179.py` adds a behavioural regression against a throwaway `GIT_DIR` and a static AST guard~~ ✅ (#3180) | v1.3.0 |

### v1.3.0-10 — load-tolerant tests, toast docs, ai inventory on Windows (drain bucket) ✅

*Kind:* test reliability, documentation, and security hardening.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P2**~~ | ~~#3456 — Make WebSocket runtime dispatch tests tolerant of machine load~~ ✅ (#3463) | v1.3.0 |
| ~~**P2**~~ | ~~#3451 — Make shared room clock WebSocket tests tolerant of machine load~~ ✅ (#3463) | v1.3.0 |
| ~~**P2**~~ | ~~#3450 — Correct the server event toast tag example~~ ✅ (#3463) | v1.3.0 |
| ~~**P2**~~ | ~~#3454 — Windows AI inventory hand-off requires a project marker in `manage.py`'s own directory (a heuristic against a bare planted `manage.py`; the real owner-SID check is #3462)~~ ✅ (#3463) | v1.3.0 |

### v1.3.0-11 — release-audit follow-ups from #3129 (drain bucket) ✅

*Kind:* CI gating, release checklist, and configuration hardening. #3466 (the `1.2` branch's `source-map-js`, blocking the 1.2.4 publish) is fixed on `1.2` in #3471; `main` already has 1.2.2.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#3467 — `test.yml` masks `cargo audit`, `npm audit` and `safety` failures with `\|\| echo`~~ ✅ (#3472) | v1.3.0 |
| ~~**P2**~~ | ~~#3468 — `SECURITY_AUDIT_TEMPLATE.md` names a nonexistent `tests/security/` path (new `make test-security`)~~ ✅ (#3472) | v1.3.0 |
| ~~**P2**~~ | ~~#3469 — `DJUST_TRUSTED_PROXY_COUNT` coercion can round a misconfigured value up~~ ✅ (#3472) | v1.3.0 |

### v1.3.0-12 — code-scanning cleanup, WS test timeouts, Windows inventory trust, 1.3.0 audit carry-forward (drain bucket) ✅

*Kind:* static-analysis cleanup, test reliability, security hardening, release checklist.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P2**~~ | ~~CodeQL — clear the open code-scanning alerts on main~~ ✅ (#3474, #3475: 17 fixed in code, 12 dismissed as false positives, 2 as won't-fix) | v1.3.0 |
| ~~**P2**~~ | ~~#3464 — WebSocket test teardown uses channels' 1 s default timeout under machine load~~ ✅ (#3474) | v1.3.0 |
| ~~**P1**~~ | ~~#3462 — `djust ai inventory`: compare the Windows owner SID/DACL of a discovered `manage.py`~~ ✅ (#3474) | v1.3.0 |
| ~~**P2**~~ | ~~#3470 — carry the unfinished #3129 review items forward into the 1.3.0 final audit checklist~~ ✅ (#3474) | v1.3.0 |

### v1.3.0-13 — HTTP fallback parity, sync-turn-wrapper coverage, theme state weight (drain bucket → ships in 1.3)

*Kind:* transport parity and state weight, all reported by a downstream app on 1.3.0rc13. Four PRs, one per row group: the stateless HTTP fallback (#3624, #3503), the sync-turn wrapper (#3625), `ThemeMixin` state (#3626), and the silent release-audit failure (#3482). #3607 (tokio advisory) was already fixed on `main` (#3619) and is closed.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#3624 — The stateless HTTP fallback POST calls `mount()` but not `handle_params()`, so a page that reads its URL meets the event with defaults; also documents the dropped `start_async` work and the hidden-field rule for forms~~ ✅ (#3630) | v1.3.0 |
| ~~**P2**~~ | ~~#3503 — Check whether the HTTP POST fallback drops `push_event` / deferred work / layout side effects the WebSocket and SSE paths flush (repro first)~~ ✅ (closed without code: not reproducible; pinned by #3630, accessibility/focus gap #3629) | v1.3.0 |
| ~~**P2**~~ | ~~#3625 — `sync_turn_wrapper` is entered around `handle_tick()` and `handle_async_result()`, and around the test client's `send_event()`, `send_push()` and `render_async()`~~ ✅ (#3636; unwrapped hops #3637) | v1.3.0 |
| **P2** | #3626 — `ThemeMixin` stops putting ~60KB of rendered HTML in every view's state (part 1); the `Large LiveView state` warning reports what it measures and gives advice that matches (part 2) Part 1 and the warning text shipped in #3633; the stored-tree and `theme_presets` remainder is #3632 / #3631 (issue stays open). | v1.3.0 |
| ~~**P3**~~ | ~~#3482 — A release run blocked by the pre-release audit opens or updates an issue naming the tag, the failing job and the run URL~~ ✅ (#3638) | v1.3.0 |

### v1.3.0-14 — follow-ups of the v1.3.0-13 drain (drain bucket → ships in 1.3)

*Kind:* follow-ups filed by the v1.3.0-13 PR reviews: transport parity, the remaining sync hops of `sync_turn_wrapper`, `dj-update` accumulation, and the pins that guard them. #3500 (the 2.0 tracking issue) and the design half of #3632 are not drain items.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~Main red after #3630 + #3636 merged (the HTTP fallback's `handle_async_result` was not in the pin; it ran as a `hook` step, not `async`)~~ ✅ (#3642) | v1.3.0 |
| ~~**P2**~~ | ~~#3629 — The duck-typed `_drain_announcements` / `_drain_focus` hooks are deprecated (the client never implemented the frames; 2.0 already deleted the flush)~~ ✅ (#3644) | v1.3.0 |
| ~~**P2**~~ | ~~#3631 — `theme_context` returns `theme_presets` as a request-scoped list that stays out of the stored snapshot (about 12 KB per view)~~ ✅ (#3640) | v1.3.0 |
| **P2** | #3632 — Stream and temporary-assign rows in the stored snapshot: the refresh warning is fixed (#3640); keeping rows out of the stored tree is a design decision (clearing stream items breaks the page; accumulated rows now stay in the baseline, documented in `large-lists.md`) | v1.3.0 |
| ~~**P2**~~ | ~~#3634 — A deadline (`http_fallback_background_timeout`) and a cap on abandoned workers for `start_async` work in the HTTP fallback~~ ✅ (#3641) | v1.3.0 |
| ~~**P2**~~ | ~~#3635 — A page the GET left loading is loaded by the first fallback POST on the default session policy~~ ✅ (#3641) | v1.3.0 |
| ~~**P1**~~ | ~~#3637 — `sync_turn_wrapper` also covers the object-permission and view-level auth checks, `on_mount`, `connected()`/`disconnected()`, cursor/presence hooks, replay and snapshot restore (new `auth` and `lifecycle` steps, fail-closed)~~ ✅ (#3643) | v1.3.0 |
| ~~**P1**~~ | ~~#3639 — Stream-only handlers and `temporary_assigns` rows reach the page over patches (Rust differ accumulates `dj-update` append/prepend containers)~~ ✅ (#3645) | v1.3.0 |
| ~~**P3**~~ | ~~#3647 — `dj-update` accumulation: included templates, aliases, duplicate ids, nesting, scanner bounds~~ ✅ (#3648) | v1.3.0 |
| **P3** | #3646 — Harden the `sync_turn_wrapper` pin: allowlist keyed by file and function, every override point has a checked disposition, teardown and template-time hook wording corrected | v1.3.0 |

### v1.3.0-15 — security review leftovers, component-tag parity, and the first DX asks from a downstream app on 1.3.0rc14 (drain bucket → ships in 1.3)

*Kind:* three row groups, each a grouped PR. **A, security:** the URL-sink leftovers of the #3665 review. **B, audit and test DX:** new rules and a per-view budget from the rc14 downstream report. **C, view API:** `get_http_status()` and `handle_params()`. The component-tag parity rows (#3663, #3666, #3667, #3669, #3676, #3677) need a canonical implementation chosen before code and are not started by this bucket's grouped PRs. #3500 (the 2.0 tracking issue), #3632 (design half) and the 2.0 design issues #3656–#3659 are not drain items.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~`TtydTerminalView` takes its WebSocket target from `?url=` without validation~~ ✅ (#3698) | v1.3.0 |
| ~~**P2**~~ | ~~`djust_audit --a11y`: a rule for a chart or `<svg>` with no accessible name, and a legend told apart by colour only~~ ✅ (#3702) | v1.3.0 |
| ~~**P2**~~ | ~~Per-view query budget: `LiveViewSmokeTest` lets a view declare its own, instead of one `max_queries` for every view~~ ✅ (#3702) | v1.3.0 |
| ~~**P2**~~ | ~~X105 also flags named colours, literal `font-family` stacks and `style=` attributes in LiveView templates~~ ✅ (#3702) | v1.3.0 |
| ~~**P2**~~ | ~~`get_http_status()` is per view: a page that renders its not-found state answers 200 unless each view overrides it~~ ✅ (#3703) | v1.3.0 |
| ~~**P2**~~ | ~~`handle_params()` gets raw strings: a declared params form, so the docstring example does not 500 on `?page=abc`~~ ✅ (#3703) | v1.3.0 |
| ~~**P2**~~ | ~~Close the low-severity review leftovers from #3535, #3652 and #3678 (tidy-up checklist)~~ ✅ (#3704) | v1.3.0 |
| ~~**P2**~~ | ~~#3692 — `main`'s `python-tests` flakes: `target_id` on push frames (#3694), pool-config leak (#3695), and the four timing races (test-side only)~~ ✅ (#3708) | v1.3.0 |
| **P2** | #3663 — `djust_components` / `theme_tags`: the same tag renders different markup under the Django engine and the native Rust handler (117 of 208 tags). Needs a canonical implementation first | v1.3.0 |
| ~~**P2**~~ | ~~#3666 — Form and `BoundField` arguments do not reach the native Rust component handlers. Needs a canonical implementation first~~ ✅ (#3753) | v1.3.0 |
| ~~**P2**~~ | ~~#3667 — Native Rust component handlers swallow invalid input the Python tags reject. Needs a canonical implementation first~~ ✅ (#3753) | v1.3.0 |
| **P2** | #3669 — Event-wiring (`dj-*`) attributes differ between the Django and Rust renderings of 12 component tags. Needs a canonical implementation first | v1.3.0 |
| ~~**P1**~~ | ~~#3676 — Native raw `@register.tag` component handlers read a bare variable's value as `key=value` pairs (parameter injection; 117 of 136 tags). Needs a canonical implementation first~~ ✅ (#3746) | v1.3.0 |
| ~~**P2**~~ | ~~#3677 — The `djust_theming` URL sanitiser is a denylist; `djust_components` uses an allowlist. Needs a canonical implementation first~~ ✅ (#3747) | v1.3.0 |

### v1.3.0-16 — follow-ups of the v1.3.0-15 drain: the TTY parameter bug, test-timing debt, gate-off tooling, view-API leftovers (drain bucket → ships in 1.3)

*Kind:* four grouped PRs, each a theme. **A, hardening:** one bug and one low-severity idiom. **B, test timing:** the #3710 class and its ratchets. **C, process tooling:** a shared gate-off helper and a PR-body lint. **D, view API and budgets:** the follow-ups #3703 and #3702 left out on purpose. **Left out, and why:** #3700 needs a browser and axe-core as a dependency (a decision first); the component-tag parity rows stay in v1.3.0-15 (a canonical implementation first); #3632 is a design decision; #3500 and #3656–#3659 are 2.0 work. Inside D, the config-level `http_status_of_state` default needs a precedence rule decided before it is built, so it is not in the PR.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P2**~~ | ~~#3699 — `TtydTerminalView`: `?rows=` / `?cols=` fall back to the class default on a non-integer and are clamped to a sane range~~ ✅ (#3719) | v1.3.0 |
| ~~**P3**~~ | ~~#3705 — Guard `gethostbyname_ex`, `gethostbyaddr` and `getnameinfo` in the doc-snippet `no_network`; the other `templates.py` scans use an incremental line counter, pinned by a growth test~~ ✅ (#3719) | v1.3.0 |
| ~~**P2**~~ | ~~#3711 — Sweep the 16 remaining absolute wall-clock bounds on compute or waits, and add a ratchet that counts them~~ ✅ (#3721) | v1.3.0 |
| **P2** | #3709 — Ratchet on explicit sub-10 s communicator `timeout=` calls (the count may only fall), and convert the worst files to `receive_until` / `receive_settled` — **partly done** (#3721: the worst files converted, ratchet in; the remainder stays open) | v1.3.0 |
| ~~**P3**~~ | ~~#3715 — Each xdist worker prints its worst gen-2 GC pause and longest event-loop stall at session end~~ ✅ (#3721) | v1.3.0 |
| ~~**P3**~~ | ~~#3714 — `scripts/gate_off.py`: mutations as data in, CAUGHT / SURVIVED / INVALID out, restore by hash, bounded run; CLAUDE.md points at it~~ ✅ (#3720) | v1.3.0 |
| ~~**P3**~~ | ~~#3713 — PR-body lint for unresolved placeholders and `#N` / `issuecomment-` references that do not resolve; record the truncated `gh run view` log on the pattern page~~ ✅ (#3720) | v1.3.0 |
| **P3** | #3706 — System checks for a `params_form` that is not a form class or whose `__init__` needs arguments; `LiveViewTestClient` drives `handle_params`; the new class attributes are reserved names under `exposure_policy = "explicit"` — **partly done** (#3722: the checks and the test client; the remainder stays open) | v1.3.0 |
| ~~**P3**~~ | ~~#3701 — Run-time query-budget measurement per phase (warning, or error under `LIVEVIEW_CONFIG["query_budget"] = "error"`), event budgets checked by the fuzz tests, budgets listed in `djust_audit`~~ ✅ (#3722) | v1.3.0 |

### v1.3.0-17 — follow-ups of the v1.3.0-16 drain: two quadratic template functions, the double `get_context_data()` on GET, the kept test drains, the presence flake (drain bucket → ships in 1.3)

*Kind:* four row groups, each a grouped PR or an investigation. **A, template perf:** the two functions the #3711 growth checks found quadratic. **B, render path:** the second `get_context_data()` pass on an HTTP GET. **C, test timing:** the try/pass drains #3721 kept, and tightening the ratchet over them. **D, investigation:** the presence-test flake, now seen three times, which may close without code.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P2**~~ | ~~#3723 — `_blank_template_comments` finds each opener's end with one forward scan instead of a search to the end of the template per opener; the growth test that is now an `xfail` becomes a plain test~~ ✅ (#3731) | v1.3.0 |
| ~~**P2**~~ | ~~#3724 — `extract_template_variables` stops growing about n^2.9 with the number of blocks (not yet diagnosed); its growth test becomes a plain test~~ ✅ (#3731) | v1.3.0 |
| ~~**P2**~~ | ~~#3725 — An overriding `get_context_data()` runs once per HTTP GET: the render path takes the context the request path already computed; a counting test pins GET == 1 and WS mount == 1~~ ✅ (#3730) | v1.3.0 |
| ~~**P3**~~ | ~~#3726 — Convert the kept try/pass drains in four live-auth and form-route test files to `receive_until` / `receive_settled` (keep `receive_nothing` where something must not arrive) and tighten the #3709 ratchet over them~~ ✅ (#3732) | v1.3.0 |
| ~~**P2**~~ | ~~#3451 — The presence test flake (`test_presence_timeout_retries_after_retirement_without_another_join`): diagnose between a runner stall over 30 s and a lost wake-up in the test, from the three failing logs; may close without code~~ ✅ (#3738) | v1.3.0 |

### v1.3.0-18 — native component-handler parity: parameter injection, URL schemes, object arguments, lenient input (drain bucket → ships in 1.3)

*Kind:* one security-first bucket from the component-tag parity audit (#3655 / #3660). **A, theming URLs:** the denylist sanitiser. **B, raw-tag parse:** bare operands read as `key=value`. **C, handler fidelity:** Form/BoundField arguments and invalid input. **Deferred by decision (2026-11-02):** #3663 (117 of 208 tags render different markup per engine) and #3669 (`dj-*` attributes differ on 12 tags) stay open; each touches 100+ tags or needs a call on which engine's markup wins.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#3676 — Native raw `@register.tag` handlers refuse a bare operand at parse time with Django's message (`Unexpected argument 'val'. Use key=value format.`), so a variable's value is never read as `key=value` pairs (117 of 136 tags)~~ ✅ (#3746) | v1.3.0 |
| ~~**P2**~~ | ~~#3677 — `djust_theming` sanitises URLs with the `djust_components` allowlist (`safe_url` / `url_attr`), not a denylist; the #3675 sweep runs over the theming tags as a regression net~~ ✅ (#3747) | v1.3.0 |
| ~~**P2**~~ | ~~#3666 — `Form` / `BoundField` arguments reach the native Rust component handlers (`{% field_error field=form.name %}` renders the same under both engines)~~ ✅ (#3753) | v1.3.0 |
| ~~**P2**~~ | ~~#3667 — Native Rust handlers raise the errors the Python tags raise for invalid input, and the leaked method repr in `notification_popover` is fixed~~ ✅ (#3753) | v1.3.0 |

### v1.3.0-19 — accessibility semantics and live form paths, from a downstream app on 1.3.0 (drain bucket → ships in 1.3)

*Kind:* fourteen issues filed 2026-11-10/11 from one downstream app's accessibility and forms work, all re-checked against `main` at 1.3.2. Three groups, each one PR: **A, component and flash ARIA/CSP** (the template-engine markup and the Y005 check), **B, server-side form paths** (`WizardMixin`, formsets, `ModelFormMixin`), **C, client-side form events** (`dj-submit`, multi-value fields, `dj-disable-with`). **#3972 is not drained here:** its opt-in form mode (`form_field=True`) is delivered by the open PR #3962, which also carries the `type="button"` fix; it closes with that PR. PRs #3960 and #3962 are the downstream author's own and stay theirs.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P2**~~ | ~~**A.** #3971 — `{% status_indicator %}` renders `role="status"`, making every indicator a live region~~ ✅ (#3980) | v1.3.0 |
| **P2** | **A.** #3968 — Flash messages are announced through nested live regions (`role="alert"` inside `role="status"`) — fix merged in #3980; left open until a screen reader (VoiceOver/NVDA) confirms the announcements | v1.3.0 |
| ~~**P2**~~ | ~~**A.** #3970 — `{% stepper %}` steps are click-only divs: not keyboard operable, no `aria-current`, not a list~~ ✅ (#3980) | v1.3.0 |
| ~~**P2**~~ | ~~**A.** #3969 — `{% progress %}` fill is an inline style (blocked by a strict CSP) and the bar has no `progressbar` role~~ ✅ (#3980) | v1.3.0 |
| ~~**P2**~~ | ~~**A.** #3961 — Radio components have no group semantics (`dj_radio`, `live_input type="radio"`)~~ ✅ (#3980) | v1.3.0 |
| ~~**P3**~~ | ~~**A.** #3973 — `djust.Y005` flags an `<svg>` inside an `aria-hidden="true"` ancestor~~ ✅ (#3980) | v1.3.0 |
| ~~**P1**~~ | ~~**B.** #3964 — `WizardMixin.next_step` ignores the submitted step form, and `validate_field` does not validate~~ ✅ (#3981) | v1.3.0 |
| ~~**P1**~~ | ~~**B.** #3966 — `FormSetHelpersMixin.add_row` / `remove_row` drop `instance`, `queryset` and the other formset kwargs~~ ✅ (#3981) | v1.3.0 |
| ~~**P2**~~ | ~~**B.** #3965 — `WizardMixin.mount` always restarts at step 0, with no hook to resume stored progress~~ ✅ (#3981) | v1.3.0 |
| ~~**P2**~~ | ~~**B.** #3967 — `ModelFormMixin`: let read-only events reuse the authorized object, and take the lookup from params (design call: ADR-017 guarantee for writes stays)~~ ✅ (#3981) | v1.3.0 |
| ~~**P1**~~ | ~~**C.** #3959 — Multi-value form fields lose values: `dj-submit` keeps only the last `FormData` entry, `dj-change` on a checkbox sends its checked state~~ ✅ (#3976) | v1.3.0 |
| ~~**P2**~~ | ~~**C.** #3958 — `dj-submit`: the pressed submit button is lost under strict event parameters (ADR-036)~~ ✅ (#3976) | v1.3.0 |
| ~~**P2**~~ | ~~**C.** #3963 — `dj-disable-with` restores a button's old text over the text the server just rendered~~ ✅ (#3976) | v1.3.0 |
| **P3** | Follow-ups filed from the group reviews: #3975 (`dj-lock` restore order), #3978 (draft manager / `dj-model` / adapters flatten multi-value fields), #3977 (`LiveViewTestClient.mount()` cannot mount a routed `ModelFormMixin` view), #3979 (inline-width progress fills in `ui/` variants and docs), #3982 (`on_wizard_complete` undeclared names), #3983 (record fingerprint cost) | v1.4.0 |
| ~~**P2**~~ | ~~#3972 — `{% toggle_group %}` form mode~~ covered by open PR #3962 (`form_field=True`); closes with it | v1.3.0 |

## Next: v1.2.1 — non-breaking fixes (drain)

> Planned 2026-09-24 from a triage of every open issue. **Policy:** non-breaking bug fixes ship in 1.2.1; anything breaking, new features, and parser/dependency upgrades go to 1.3. Issues split into a 1.2.1 part and a 1.3 part are marked. The ADR-034–038 stack (#2944, #2954) merges after 1.2.1 is cut. Already shipped toward 1.2.1 on `main`: #3009 (inline whitespace, #2999/#3010), the CSRF resolver (#2978), SerializerCache removal (#2992), the audit gate (#2989).

### v1.2.1-1 — CSRF on socket-rendered pages (drain bucket → ships in 1.2.1)

*Kind:* security, broken core.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#2998 — `{% csrf_token %}` in a WebSocket-rendered view posts a token the browser can't satisfy (403 after dj-navigate)~~ ✅ (#3017) | v1.2.1 |
| ~~**P1**~~ | ~~#2987 — CSRF meta / debug-CSS injection target the first/every `</head>` string~~ ✅ (#3017) | v1.2.1 |

### v1.2.1-2 — Server-originated turns and tick lifecycle (drain bucket → ships in 1.2.1)

*Kind:* broken core, lost updates; high risk — consumer concurrency.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#3000 — WS closed right after an event reply never reaches `disconnect()`: zombie session (root-cause spike first; tick backstop regardless)~~ ✅ (#3035) | v1.2.1 |
| ~~**P1**~~ | ~~#2945 — A view whose `tick_interval` is shorter than its mount time never ticks~~ ✅ (#3035) | v1.2.1 |
| ~~**P1**~~ | ~~#3001 — `server_push` drops a push when the session is busy, with no retry~~ ✅ (#3035) | v1.2.1 |
| ~~**P1**~~ | ~~#2955 — `start_async` queued in `handle_tick` / `server_push` / `handle_info` never runs (port 56c36d726 from #2954 without its ADR-038 part)~~ ✅ (#3035) | v1.2.1 |
| ~~**P1**~~ | ~~#2963 — `async_pending` is never sent for `start_async` work, so loading states end early~~ ✅ (#3035) | v1.2.1 |

### v1.2.1-3 — dj-root / dj-view detection (drain bucket → ships in 1.2.1)

*Kind:* silently broken mounting and patching.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#2981 — A `dj-root` with any other attribute never mounts its WebSocket~~ ✅ (#3023) | v1.2.1 |
| ~~**P1**~~ | ~~#2892 — `dj-view` / `dj-root` on a non-`<div>` silently skips normalisation~~ ✅ (#3023) | v1.2.1 |

### v1.2.1-4 — Security hygiene: logging, tenant isolation, advisory process (drain bucket → ships in 1.2.1)

*Kind:* security.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#2947 — `DjustLogSanitizerFilter` never sees records from `djust.*` child loggers (attach at `ready()` — non-breaking option)~~ ✅ (#3047) | v1.2.1 |
| ~~**P1**~~ | ~~#2973 — Tenant isolation, part 1: `tenant_redis` presence falls back to memory; MRO-independent tenant key; system check for unknown `PRESENCE_BACKEND` (state-key prefix → 1.3)~~ ✅ (#3047) | v1.2.1 |
| ~~**P1**~~ | ~~#2878 — Advisory credits published unverified; documented intake channel is not the one used (runbook)~~ ✅ (#3047) | v1.2.1 |

### v1.2.1-5 — Runtime routing, mount and sticky lifecycle (drain bucket → ships in 1.2.1)

*Kind:* correctness.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#2962 — `self.listen()` in `mount()` never subscribes the view to NOTIFY~~ ✅ (#3039) | v1.2.1 |
| ~~**P1**~~ | ~~#2924 — `_skip_render` is never consumed on the component_id route and leaks into the next view event~~ ✅ (#3039) | v1.2.1 |
| ~~**P1**~~ | ~~#2969 — Sticky unmount calls `cancel_async_all()`, which does not exist~~ ✅ (#3039) | v1.2.1 |
| ~~**P1**~~ | ~~#2919 — `live_render` sticky reuse drops later kwargs (1.2.1: document mount-time-only kwargs and warn when they change; re-applying them → 1.3)~~ ✅ (#3039) | v1.2.1 |
| ~~**P1**~~ | ~~#2961 — Observability SQL capture misses queries from sync event handlers~~ ✅ (#3039) | v1.2.1 |

### v1.2.1-6 — Realtime / multiplayer correctness and DX (drain bucket → ships in 1.2.1)

*Kind:* correctness, DX.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#2968 — Presence users drop out after ~60 s: the client never sends `presence_heartbeat`~~ ✅ (#3039) | v1.2.1 |
| ~~**P1**~~ | ~~#3002 — V004 flags push-only `handle_*` handlers (1.2.1: stop flagging / fix the hint)~~ ✅ (#3039) | v1.2.1 |
| ~~**P1**~~ | ~~#3003 — `@rate_limit` rejections count toward the 4429 disconnect (1.2.1: document; semantics change → 1.3)~~ ✅ (#3039) | v1.2.1 |
| ~~**P1**~~ | ~~#3007 — Schema advertises `connected()`/`disconnected()` hooks the server never calls (1.2.1: correct the schema and docs; implementing the hooks → 1.3)~~ ✅ (#3039) | v1.2.1 |

### v1.2.1-7 — LiveView state: dirty tracking, snapshots, forms (drain bucket → ships in 1.2.1)

*Kind:* correctness.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#2956 — `is_dirty` / `changed_fields` never see `state()` fields~~ ✅ (#3042) | v1.2.1 |
| ~~**P1**~~ | ~~#2912 — Dirty baseline never sees a class-level component's state~~ ✅ (#3042) | v1.2.1 |
| ~~**P1**~~ | ~~#2896 — Signed back-navigation snapshot captures `__components__` but `_restore_snapshot` never applies it~~ ✅ (#3042) | v1.2.1 |
| ~~**P1**~~ | ~~#2959 — Legacy views save `state()` backing slots and framework state in the private session~~ ✅ (#3042) | v1.2.1 |
| ~~**P1**~~ | ~~#2974 — `FormMixin.reset_form` is not an `@event_handler` and is undone by `_sync_form_data`~~ ✅ (#3042) | v1.2.1 |

### v1.2.1-8 — VDOM diff correctness (after #3009) (drain bucket → ships in 1.2.1)

*Kind:* correctness.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#2997 — Keyed list (`dj-key`) out of order after filter-to-subset then restore (verify against #3009; regression test)~~ ✅ (#3042) | v1.2.1 |
| ~~**P1**~~ | ~~#2898 — VDOM diff double-escapes a SafeString value whose first render carried no HTML entity~~ ✅ (#3042) | v1.2.1 |
| ~~**P1**~~ | ~~#3012 — Text patches whose path crosses whitespace inside `<code>`/`<pre>` fail with 'node not found'~~ ✅ (#3042) | v1.2.1 |

### v1.2.1-9 — Rust template renderer gaps (drain bucket → ships in 1.2.1)

*Kind:* correctness; Rust.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#2890 — `{% verbatim %}` inside a `{% block %}` breaks the LiveView render path~~ ✅ (#3042) | v1.2.1 |
| ~~**P1**~~ | ~~#2958 — Rust renderer has no handler for `dj_activity`, `colocated_hook`, `live_form`/`live_field`/`live_errors`~~ ✅ (#3042) | v1.2.1 |
| ~~**P1**~~ | ~~#2918 — Bridged tags under an armed `block.super` run the handler 60× vs Django's 12× (may slip to 1.3 if invasive)~~ → 1.3 (memoising diverges from Django; lazy `block` object needed; design on #2918) | v1.2.1 |

### v1.2.1-10 — Client JS behaviour (drain bucket → ships in 1.2.1)

*Kind:* correctness; rebuilds client.js.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#2965 — `push(page_loading=True)` starts the page-loading bar and never stops it~~ ✅ (#3039) | v1.2.1 |
| ~~**P1**~~ | ~~#2971 — `clear_draft()` from a handler does not clear the open page's draft (+ `drafts.py` re-arm bug)~~ ✅ (#3039) | v1.2.1 |
| ~~**P1**~~ | ~~#2949 — State snapshots keyed by pathname only, so query strings collide (client key = pathname + search)~~ ✅ (#3039) | v1.2.1 |
| ~~**P1**~~ | ~~#2964 — Stream `limit=` / `stream_prune` operations never reach the browser~~ ✅ (#3039) | v1.2.1 |
| ~~**P1**~~ | ~~#2966 — `dj-track-static` cannot detect a new deploy~~ → 1.3 (needs a mount-frame manifest check; design on #2966) | v1.2.1 |

### v1.2.1-11 — Offline sync, uploads, PWA command (drain bucket → ships in 1.2.1)

*Kind:* correctness.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#2957 — Globally registered PWA sync handlers are never called by `sync_endpoint_view`~~ ✅ (#3039) | v1.2.1 |
| ~~**P1**~~ | ~~#2972 — Resumable uploads cannot resume after a WebSocket drop: disconnect cleanup deletes resume state~~ ✅ (#3039) | v1.2.1 |
| ~~**P1**~~ | ~~#2967 — `manage.py generate_sw` crashes: its `--version` option clashes with Django's (rename to `--sw-version`)~~ ✅ (#3039) | v1.2.1 |

### v1.2.1-12 — Components and theming CSS (drain bucket → ships in 1.2.1)

*Kind:* correctness, a11y.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#3008 — `CodeBlock` Copy button has no behaviour (add `dj-copy`)~~ ✅ (#3016) | v1.2.1 |
| ~~**P1**~~ | ~~#2996 — `.dj-btn` label fallback → `--primary-foreground`; empty rating stars ≥ 3:1 (brand preset change → 1.3)~~ ✅ (#3016) | v1.2.1 |
| ~~**P1**~~ | ~~#2993 — Alert/Progress/Avatar render unstyled: document as unstyled and list the `--dj-*` properties (shipping CSS → 1.3)~~ ✅ (#3016) | v1.2.1 |
| ~~**P1**~~ | ~~#2985 — Silence the false 'No hook registered' for components that ship a hook (implementing the missing hooks → 1.3)~~ ✅ (#3016) | v1.2.1 |

### v1.2.1-13 — Scaffolding, CLI, config and checks (drain bucket → ships in 1.2.1)

*Kind:* DX.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#2889 — `djust new` allowlist blocks djust's own LiveViews (1.2.1: scaffold emits `"djust"` + warning check; always-allow → 1.3)~~ ✅ (#3047) | v1.2.1 |
| ~~**P1**~~ | ~~#2983 — Deploy doctor warns about sqlite3 on every `djust new` project~~ ✅ (#3047) | v1.2.1 |
| ~~**P1**~~ | ~~#2982 — `djust deploy <slug> --from-git` fails with 'No such option'~~ ✅ (#3047) | v1.2.1 |
| ~~**P1**~~ | ~~#2883 — Admin index 500s (KeyError `user`) when the djust TEMPLATES entry lacks context processors (check + docs)~~ ✅ (#3047) | v1.2.1 |
| ~~**P1**~~ | ~~#2884 — `djust init` comment cites the fixed #2872 as a blocker (rewrite the stale comment)~~ ✅ (#3047) | v1.2.1 |
| ~~**P1**~~ | ~~#2984 — Seven `LIVEVIEW_CONFIG` keys never read (1.2.1: make `jit_serialization=False` work, deprecation check for the rest; removal → 1.3)~~ ✅ (#3047) | v1.2.1 |
| ~~**P1**~~ | ~~#3006 — U001 update check flags a patched release for up to 24 h after an advisory range fix~~ ✅ (#3047) | v1.2.1 |
| ~~**P1**~~ | ~~#3013 — `fragment_text_map` rebuilt after every full parse (build lazily)~~ ✅ (#3047) | v1.2.1 |
| ~~**P1**~~ | ~~#3014 — `MoveSubtree`/`InsertSubtree` scan the whole document for their dj-if marker (one marker map per batch)~~ ✅ (#3047) | v1.2.1 |

### v1.2.1-14 — Template and rendering follow-ups (drain bucket → ships in 1.2.1)

*Kind:* rendering correctness, Python/Rust parity, DX. Filed during the v1.2.1 drain or by users since; no triage file.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#3018 — Handler-metadata script is injected before every `</body>` string (use the #3017 masked `</body>` lookup)~~ ✅ (#3053) | v1.2.1 |
| ~~**P1**~~ | ~~#3019 — Raw-text masker is quadratic on many `<script` without `>`~~ ✅ (#3053) | v1.2.1 |
| ~~**P1**~~ | ~~#3020 — T018 reports quoted literals and filter names in `{% if %}` comparisons as undefined~~ ✅ (#3053) | v1.2.1 |
| ~~**P1**~~ | ~~#3024 — Third-party inclusion tags crash in LiveView templates ("context must be a dict")~~ ✅ (#3053) | v1.2.1 |
| ~~**P1**~~ | ~~#3025 — `{% badge %}` output is unstyled (1.2.1: document as unstyled; shipping CSS and the BEM class audit → 1.3)~~ ✅ docs (#3053); CSS → 1.3 | v1.2.1 |
| ~~**P1**~~ | ~~#3026 — `highlight_code` drops spaces between bare words (bash)~~ ✅ (#3053) | v1.2.1 |
| ~~**P1**~~ | ~~#3030 — Python and Rust root locators disagree on a quoted value containing `<… dj-root>`~~ ✅ (#3053) | v1.2.1 |
| ~~**P1**~~ | ~~#3031 — dj-root vs dj-view precedence differs between Python and the Rust VDOM~~ → 1.3 (either rule moves the root of some existing pages: a dj-view-only parent embedding a `{% live_render %}` child with its own dj-root; design on #3031) | v1.2.1 |
| ~~**P1**~~ | ~~#3043 — `live_form` / `live_field` / `live_errors` render escaped HTML (tag markup safe, user values escaped)~~ ✅ (#3053) | v1.2.1 |
| ~~**P1**~~ | ~~#3044 — `live_input`, `djust_skeleton`, `djust_track_static` have no Rust handler~~ ✅ (#3053) | v1.2.1 |
| ~~**P1**~~ | ~~#3045 — VDOM `write_html` escapes text inside noscript, xmp and other raw-text elements~~ ✅ (#3053) | v1.2.1 |

### v1.2.1-15 — Runtime and client follow-ups (drain bucket → ships in 1.2.1)

*Kind:* broken behaviour, hardening, flaky test.

| Priority | Task | Milestone |
|---|---|---|
| ~~**P1**~~ | ~~#3027 — A view whose `mount()` raises keeps its tick task running~~ ✅ (#3052) | v1.2.1 |
| ~~**P1**~~ | ~~#3028 — `djust_theming.E001` is an Error for an optional context processor (1.2.1: downgrade to a Warning; lazy processor → 1.3)~~ ✅ (#3052) | v1.2.1 |
| ~~**P1**~~ | ~~#3036 — `dj-navigate` keeps the previous page's `<title>` and `<head>` assets (1.2.1: title from the destination's rendered `<title>` + docs; `<head>` asset diffing → 1.3)~~ ✅ (#3052) | v1.2.1 |
| ~~**P1**~~ | ~~#3038 — HTTP-POST fallback ignores `_skip_render` (view and component events)~~ ✅ (#3052) | v1.2.1 |
| ~~**P1**~~ | ~~#3041 — `dj-offline-hide`/`show`/`disable` never respond: nothing sets `body.djust-online`/`djust-offline`~~ ✅ (#3052) | v1.2.1 |
| ~~**P1**~~ | ~~#3046 — Snapshot/private-state restore hardening (1.2.1: method-shadow + dangerous-attr screens; replay nonce/TTL → 1.3)~~ ✅ (#3052) | v1.2.1 |
| ~~**P1**~~ | ~~#3048 — Flaky `presenter_reverse` crossing assertion in `test_model_backed_render_2532`~~ ✅ (#3052) | v1.2.1 |
| ~~**P1**~~ | ~~#3051 — Offline indicator (`show_when="offline"`) and offline banner never show; indicator text and class never switch~~ ✅ (#3057) | v1.2.1 |

### Planned for 1.3 (not in 1.2.1)

| Task | Why 1.3 |
|---|---|
| #3011 | Upgrade html5ever / markup5ever / markup5ever_rcdom to 0.40 together (parser upgrade) |
| #3005 | Room/group clock: one tick per room instead of per session (new API) |
| #3004 | Room-scoped server push (new API) |
| #2951 | ADR-038 follow-up: owner-less log sites (fixed on #2954; closes when it merges) |
| #2950 | PWA sync failures persist `str(exc)` (fixed on #2954; closes when it merges) |
| #2948 | Service-worker state cache: no at-rest TTL and no clearing on logout (fixed on #2954; closes when it merges) |
| #2960 | Legacy template context includes LiveView configuration attributes (breaking for templates that read them) |
| #2894 | `theme_card` cannot take a body of template tags (tag signature change) |
| #2885 | Branded-palette contrast remediation: 350 AA failures across 63 legacy presets (visual change) |
| #3031 | dj-root vs dj-view root precedence: one rule for Python and the Rust VDOM that skips embedded/sticky child roots (either current rule moves some pages' root) |

## v1.2.0 — Template engine: Django conformance, measured by Django (HEADLINE)

> **Opened 2026-09-01** from a packaging question — should the Rust template
> engine become its own package and a plugin `TEMPLATES` backend for Django?
> The investigation answered the packaging question with a **no, for now**, and
> turned up four things worth an arc of their own. The facts it rests on, each
> checked against the tree on the day:
>
> - The plugin backend **already exists**. `DjustTemplateBackend`
>   (`python/djust/template/backend.py`, a 123-line `BaseEngine`) has been the
>   first `TEMPLATES` entry on djust.org and docs.djust.org since 2025-11, and
>   the `djust new` scaffold configures it (`scaffolding/templates.py:135`).
> - A separate wheel would buy nothing today. The cdylib (`djust_live`) calls
>   the templates crate as a Rust library at 47 sites across 9 files, and the
>   crate depends on `djust_core` (the value bridge), `djust_vdom`
>   (`loop_cache.rs:109`) and `djust_components` (`renderer.rs:7`). A second
>   wheel is a second copy of the engine, a second entry in the 4-OS × 5-Python
>   publish matrix, and two tag registries in any process that installs both.
>   ADR-007's taxonomy ("runtime extensions that depend on djust core belong in
>   core") already covers this case.
> - The engine's parity is **measured by a corpus we invented**
>   (`scripts/filter-parity-differential.py`, 4,259 lines) — which has found
>   five of its own blind spots one at a time (the #2345 manifest). Django
>   ships ~1,600 template tests of its own, and we have never run them.
> - The engine converts the whole context to a Rust `Value` tree before
>   rendering, then reaches object attributes afterwards through a **sidecar**.
>   On the order of forty issues have lived in that conversion layer, including
>   six of the six issues open today (#2502, #2504, #2505, #2509, #2513, and
>   the #2510 panic, fixed in PR #2514 in the same extraction walk), two security
>   findings (#2506 fail-open, #2507 mutators auto-callable), and a whole ADR
>   (ADR-024) to recover auto-call. I checked whether the tree at least buys a
>   GIL-free render: it does not — the render path holds the GIL throughout
>   (only `render_markdown` and `fast_json_dumps` detach,
>   `crates/djust_live/src/lib.rs:1588` / `:1938`). The conversion is paying
>   its cost without collecting the benefit.
> - Importing the backend alone loads 167 djust modules including `channels`,
>   `live_view` and `presence`, and `channels[daphne]` is a hard dependency
>   (`pyproject.toml`) — so "use djust just for its templates" is true in code
>   and false at install.
>
> **The arc, drained in order.** Measure first, so every later iteration moves
> a number; then converge resolution on Django's rules; then close the
> plain-Django gaps; then fix the install and tell people. The separate-wheel
> question gets a decision gate at the end, with the criteria written down now
> so nobody re-derives them.
>
> - **v1.2.0-1 — Measure**: Django's own template test suite as the
>   conformance gate; a feature-gated build that defines the engine/LiveView
>   boundary; the model-backed benchmark later iterations are scored on.
> - **v1.2.0-2 — Resolve like Django (headline)**: ADR-027 — variable
>   resolution follows `Variable._resolve_lookup` at one sink; the sidecar
>   class retires.
> - **v1.2.0-3 — Plain-Django completeness**: `{% load %}` imports Django tag
>   libraries; the six missing built-in tags; i18n; error diagnostics.
> - **v1.2.0-4 — Install and positioning**: a backend-only import path; the
>   README and site headline; a system check for the `TEMPLATES` shape.
> - **v1.2.0-5 — the discussion #2437 cluster**: the documented `dj-view`
>   context variable does not exist, so the README quickstart cannot mount;
>   plus the component-escaping half deferred out of #2501.
> - **Decision gate — a separate `djust-templates` wheel**: criteria below.
>   Not scheduled.

### v1.2.0-1 — Measure (drain bucket → ships in 1.2.0)

*Goal:* a scoreboard before any engine change. Every later row in this arc is
accepted or rejected by a number one of these three rows produces.

| Priority | Issue | Summary | Target |
|---|---|---|---|
| ~~**P1**~~ | ~~Run Django's own template test suite against `DjustTemplateBackend` (#2517)~~ ✅ **PR #2525** | A script that checks out the Django tag matching the installed version, patches `tests/template_tests` so its engine fixtures route through the djust backend, runs it, and prints `OK / FAIL / ERROR` plus a percentage. Django's ~1,600 template tests are a corpus maintained by Django, covering tags, filters, loaders, context, autoescape and inheritance — every axis our own differential has had to grow one blind spot at a time (#2345). Ship as a **non-gating** CI job first (the #1534 rule: a job the dev machine cannot fully mirror stays `continue-on-error` until it is runner-green), then promote it to a **ratchet**: the percentage on a PR may not drop below `main`'s. The baseline number is the arc's scoreboard and goes in the README in v1.2.0-4. **Shipped 2026-09-02.** Seam: an in-process `Engine` subclass overriding only `from_string`/`get_template`, installed after `django.template.backends.django` binds the real class — nothing in Django's checkout is edited, so it re-applies to any tag. Baseline in `scripts/django-template-suite-baseline.json`: **43.55%** on the 1047 tests that reach the engine (456 OK / 227 FAIL / 364 ERROR), 59.41% across the whole label; the headline is the engine subset because 409 tests never construct an engine. Seven `template_tests` cases segfault the interpreter (the #2516 class) and are isolated per test. The ubuntu runner reproduced the macOS baseline to the digit on the job's first run; promotion to a ratchet is #2522. The first run filed #2518, #2520, #2521 and the `<!--dj-if-->` leak in #2519; the process cost (four pre-push hook runs on one commit) went to #2526. | v1.2.0 |
| ~~**P1**~~ | ~~Feature-gate the engine/LiveView boundary (#2519)~~ ✅ **PR #2534** | A `liveview` cargo feature on `djust_templates` (default on) gating the `djust_vdom::VNode` cache in `loop_cache.rs`, the `dj-if` boundary markers, and the `djust_components` path in `renderer.rs`; plus a CI step `cargo check -p djust_templates --no-default-features`. This is not the split — it is the measurement of what a split would have to carry, and a tripwire against LiveView concerns leaking into the engine. Prerequisite for the decision gate. **Shipped 2026-09-02.** Root cause of the leak: parallel-path drift between the two plain Rust entries (`render_template` stripped markers post-render; `render_template_with_dirs`, the backend's entry, never did). Fixed structurally: an `emit_dj_if_markers` switch on `Context`, plain entries off, strip deleted (it cost 26–30% of render time), `{% include … only %}` copies it. `liveview` feature gates the VNode loop cache, the components path and marker emission; registries/parser/sidecar stay by decision; CI `--no-default-features` check + `cargo tree` pin. Scoreboard 43.55% → 44.03% (five of six `dj-if` cases; the sixth is #2528). Behaviour change: `LiveComponent.template_name` HTML no longer carries leaked markers (#2530). Findings: #2528 #2529 #2530 #2531 #2537. First push to survive the full hook via the repo-local SSH keepalive (#2526). | v1.2.0 |
| ~~**P2**~~ | ~~#2532 (carried from v1.1.1-2)~~ ✅ **PR #2543** | **Model-backed render benchmark** (`PERFORMANCE_BRAINSTORM.md` §7). Still no `models.Model` under `tests/benchmarks/`, so the Python↔Rust boundary cost is invisible to CI. v1.2.0-2 changes exactly that boundary, so this benchmark is its performance gate and must land first. Fixture requirements unchanged: a `@property` column, a reverse-relation call, an un-`select_related` FK, an attribute-change event, and instrumentation of whether the `SetText` fast path was taken. **Shipped 2026-09-02 (PR #2543)**: lists never cross the sidecar — the presenter shape is the sidecar path (302 crossings / 50 queries per render); the four `list_*` variants' zero-crossing count is the ADR-027 flip's invariant. | v1.2.0 |
| ~~**P3**~~ | ~~#2533~~ ✅ **PR #2546** | **Generate the backend's supported/unsupported lists from the engine.** `docs/TEMPLATE_BACKEND.md:281-283` says `escapejs` is unsupported and offers a `json.dumps` workaround; `{{ s\|escapejs }}` renders Django's exact output today (verified 2026-09-01), and `:454` still lists it as a todo. Hand-maintained lists drift; emit them from the filter and tag registries the way `client-sizes.json` is emitted (#2138), and check them the same way. **Shipped 2026-09-02 (PR #2546)**: `scripts/generate-template-backend-lists.py` emits both lists from the registries (57/57 filters, 18/25 tags), cross-checks them against the Django-suite results, and runs in pre-commit and CI; the drift it found in the hand-written lists is #2540. | v1.2.0 |

### v1.2.0-2 — Resolve like Django (drain bucket → ships in 1.2.0) — HEADLINE

*Goal:* one resolution sink that applies Django's documented lookup rules to a
live Python object, replacing a conversion layer that has produced the arc's
whole open-issue list. This is the #1646 cure shape (retire the class) applied
to the template-resolution axis, and it follows the v1.1.0-3 playbook:
characterize, define dormant, wire, flip, delete.

| Priority | Issue | Summary | Target |
|---|---|---|---|
| ~~**P1**~~ | ~~ADR-027 — variable resolution follows Django's lookup rules at one sink (#2535)~~ ✅ **PR #2538** | **ADR-027 — variable resolution follows Django's lookup rules at one sink.** Django resolves `{{ a.b.c }}` one segment at a time: dict key, then attribute, then list index; a callable is called unless it sets `do_not_call_in_templates`, and one that sets `alters_data` renders as `string_if_invalid`; a lookup that raises is silent only if the exception sets `silent_variable_failure`. djust today converts the context to a `Value` tree up front (`djust_core::Value`, with `Value::Encoded` for anything without a variant) and reaches attributes afterwards by enumerating container shapes in the sidecar (#2509). The ADR decides three things: **(a)** an opaque value becomes a live-object handle resolved lazily at lookup time by exactly those rules, at ONE sink; **(b)** what stays eager — models under the `_ALWAYS_EXCLUDED_FIELDS` floor (`serialization.py:57`), and whatever the msgpack snapshot round trip (the #2484 class) and `changed_keys` partial re-render need materialised; **(c)** the security posture — the floor must hold at the lazy sink too, or models keep the eager path. GIL cost is not a new class, because the render already holds the GIL. Options considered per #1056; every cited position grep-verified per #1197. **Shipped 2026-09-02 (e7d74374).** Option A's resolution rule with Option C's storage split; 34-shape probe table; a second segfault mechanism bisected onto #2516; the #2532 spike's premise correction absorbed (model lists never cross the sidecar, so the handle is for nested opaque objects only); ADR-024 erratum. Honest flip expectation ~7 of 1047 cells + 1 of 7 crashes, the rest being v1.2.0-3 work. Implementation is #2539 (four movements). | v1.2.0 |
| ~~**P1**~~ | ~~#2539~~ ✅ **PR #2553 / #2569 / #2620** | **Implement ADR-027 as dormant-define → wire → flip.** (1) Characterization tests against the CURRENT sidecar for every open instance — #2502 (`do_not_call_in_templates` renders the marker dict), #2504 (a filtered or dict-view `{% for %}` operand cannot reach attributes), #2505 (a loop variable shadowing an outer name resolves against the outer object), #2513 (the page-shell path has no sidecar at all), #2516 (a reference cycle in the context segfaults the interpreter; the #2517 runner isolates seven `template_tests` cases of it), #2542 (a plain object inside a top-level list/tuple cannot reach attributes on the LiveView path) — each with a gate-off sibling (#1468); the closed security findings #2506 (any exception swallowed, fail-open) and #2507 (`{{ c.unmount }}` runs a mutator during render) become permanent pins. (2) The lazy sink, defined and tested but not routed. (3) The flip, gated by the Django-suite percentage and the v1.2.0-1 benchmark. (4) Delete the enumeration arms. Expected dividend (the #1898 rule): the flip will surface divergences the sidecar hid — budget for them; they are findings, not regressions. **Movement 1 shipped 2026-09-02 (PR #2553)**: 402 characterization cases over 45 shapes on every render path, the #2506/#2507 pins made permanent, the #2516 crashes held in subprocess cells, and `Context::walk_live` defined with eleven Rust tests but routed nowhere (scoreboard unchanged at 44.03%, the no-behaviour-change proof). Movement 2 requirements are recorded on #2539. **Movement 2 shipped 2026-09-02**: the sink is routed at one call site behind `LIVEVIEW_CONFIG['template_resolve_lazy']` (default off; bytes identical to before); flag on, 29 of 37 wrong cells answer Django's bytes and the #2516 crash cells stop crashing; six cells held for movement 3 (component/reader rows + four LiveView rows where `normalize_django_value` drops callables). **Movement 3 shipped 2026-09-03**: the flag defaults ON (both the Python default and the Rust thread-local, which a fresh thread reads); `False` is the escape hatch, deleted with the enumeration arms in 1.3.0. Scoreboard 70.39% → 70.96% engine (737 → 743 of 1047), 78.71% → 79.12% whole (the +6/-7-crash delta measured identically against three different bases as the week's other template PRs landed underneath it), **0 OK→FAIL transitions**, and all seven segfaulting cells stop crashing (the ADR predicted one). #2502/#2504/#2505/#2510 close outright on both paths against Django's bytes. Six cells stay held with named reasons (the transient `safe` bit and the gated callable arm are movement 3's follow-on PR). **Closed 2026-09-03** at the 1.2.0 boundary — movements 1–3 shipped; the six held cells (#2621) and movement 4 (delete, #2628) carry forward to 1.3.0 by design. | v1.2.0 |
| ~~**P2**~~ | ~~#2509~~ ✅ closed with a pointer | **Floor the tag-handler sidecar at the sink, not by enumerating container types.** Absorbed by the two rows above — the "enumerate container types" mechanism is what ADR-027 replaces. Stays open until the flip lands, then closes with a pointer rather than by adding one more type. **Closed 2026-09-03**, pointing at ADR-027 movement 3 (PR #2620) as promised. | v1.2.0 |

### v1.2.0-3 — Plain-Django completeness (drain bucket → ships in 1.2.0)

*Goal:* a Django project that has never heard of LiveView can point its
`TEMPLATES` at the backend and have its existing templates, tag libraries and
translations work. Each row is scored by the slice of the Django suite it turns
green. The first #2517 baseline run filed #2518 (OPTIONS keys silently dropped),
#2520 (`as var` never written back to the caller's Context) and #2521 (recursive
`{% extends %}` across loaders), and the #2519 review added #2531 (`{{ block.super }}`
drops the parent block on the backend path); they belong here. The #2539 planning and
review added #2549 (`from_string` compiles eagerly, so 111 suite cells error at
construction), #2550 (`Context.use_l10n` / `autoescape` dropped at flatten), #2551 (a
render-path panic) and #2552 (the parser panics on any non-ASCII byte inside `{{ }}`).
Rows run as conformance-loop pipelines (`.pipeline-templates/conformance-state.json`):
one family, one loop, one review.

| Priority | Issue | Summary | Target |
|---|---|---|---|
| ~~**P1**~~ | ~~#2549~~ ✅ (see the shipped row below) | **111 `TemplateSyntaxError`-timing cells.** `DjustTemplate` never compiles at `from_string` / `get_template`, so a `TemplateSyntaxError` Django raises at construction surfaces at render, and every `assertRaises` around construction errors instead. The #2557 plan found it is the timing half of the error-diagnostics row, PR-B; the smallest change per cell in the bucket (compile eagerly, raise at the same point Django does). Largest single family on the scoreboard.  | v1.2.0 |
| ~~**P2**~~ | ~~#2556~~ ✅ **PR #2595 / #2596** | **Six built-in tags the parser does not know:** `autoescape`, `filter`, `lorem`, `debug`, `resetcycle`, `querystring` (by grep of the tag match in `parser.rs` / `tags.rs`, 2026-09-01). `autoescape` first — it is what makes the `needs_autoescape` flag observable, which #2284 left as "a decision, not a patch". `querystring` is Django 5.1+; gate on version. **Closed 2026-09-03.** All six on the parser/registry: `autoescape`/`filter`/`resetcycle` native Rust, `lorem`/`debug`/`querystring` Python handlers. Scoreboard 44.03% → 62.85% across the pair. | v1.2.0 |
| ~~**P1**~~ | ~~#2547~~ ✅ **PR #2594** | **`{% load app_tags %}` imports the Django template library.** Today `parser.rs:812` keeps the library names so inheritance can re-emit the tag, and nothing imports them; a project's existing `templatetags/` modules are invisible to the Rust engine and must be re-registered by hand through `register_tag_handler` / `register_django_filter` (`template_filters.py:113`). Resolve the name with Django's own `get_installed_libraries()` and `django.template.library.import_library`, then bridge each entry by kind: `filters` through `register_django_filter`, `simple_tag` / `simple_block_tag` / `inclusion_tag` through the tag-handler sidecar (ADR-001). The `builtins` option of `TEMPLATES` gets the same treatment. Django's `template_tests/test_custom.py` is entirely this. **Closed 2026-09-03.** Django's own `get_installed_libraries()` / `import_library`; filters through `register_django_filter`, simple/block/inclusion tags through the tag-handler sidecar. | v1.2.0 |
| **P2** | #2558 (carried from v1.1.1-2) | **`{% translate %}` / `{% blocktranslate %}` and the `_("…")` literal.** Still `Unsupported template tag`, so no i18n project can use the Rust engine at all. Sequence per #1077: bridge through the Python tag registry first (gettext runs in Python, the catalogs stay Django's), measure, port catalog lookup into Rust only if the numbers say so. Pieces 2 and 3 of #2221 (localized month/day names, per-locale `DATE_FORMAT`) are catalog lookups too and ride the same bridge; `{% localize %}` and the `tz` library tags come with them.  **Shipped 2026-09-03 (PR #2597).** `{% load i18n %}` / `l10n` / `tz` bridges Django's own library, so the catalogs, plural rules, `%`-formatting and escaping are Django's — the bridge runs Django's compile functions and nodes. Three mechanisms: a fourth tag-registration kind whose body crosses as un-rendered SOURCE (`{% blocktranslate %}`'s body IS the msgid, so Django's lexer must build the `%(var)s` placeholders and its parser must be the one to refuse a nested `{% block %}`), a render-time translator hook at the literal recogniser for `_("…")`, and native Rust scope nodes for `{% language %}` / `{% localize %}` / `{% localtime %}` / `{% timezone %}` that switch Python's thread-local and re-push the locale/zone state around their children. Scoreboard **62.85% → 70.39%** (658 → 737 of 1047, +79 cells and none worse; whole label 73.28% → 78.71%), measured on this branch merged with `main` against `main`'s own committed baseline: all 116 cells of `syntax_tests/i18n` pass and the `blocktrans` (27) / `trans` (15) error classes are gone (FAIL 212 → 183, ERROR 177 → 127). What the issue got wrong: `{% blocktranslate %}` cannot go through any existing registry (the body is data, not a nodelist); nothing about translation "rides `render_env`" — gettext runs on the render thread and `render_env` matters only for the INVERSE direction; and `{% localize %}` / the `tz` tags have zero scoreboard cells. Residues, each a named test: the three `tz` filters and the `{% localize off %}` DATE half (#2216 / #2221-3), and `{% localtime on %}` under `USE_TZ = False`. | v1.2.0 |
| ~~**P2**~~ | ~~#2557~~ ✅ **PR #2623** | **Template errors that Django's debug page can render.** The backend raises a generic `Error rendering template: …` (`docs/TEMPLATE_BACKEND.md:426`) and attaches no `template_debug` to it (`rendering.py`, none), so the technical 500 shows no template name, line, or source excerpt. Attach Django's `template_debug` dict (`name`, `line`, `during`, `source_lines`, `top`, `bottom`) from the parser's position information, and raise `TemplateSyntaxError` at parse time the way Django does. An unknown filter already refuses at parse time (#2419); extend that contract to every error. **Shipped 2026-09-03.** `template_debug` (`name`, `line`, `during`, `source_lines`, `top`, `bottom`) attached, verified against Django's own `Template.get_exception_info` and a real `technical_500_response` render; also closed the #2552 non-ASCII parse panic. Engine 70.96% → 71.35% (+4, 0 regressions). | v1.2.0 |
| ~~**P2**~~ | ~~#2549~~ ✅ **PR #2593, closed 2026-09-03** | **`DjustTemplate` parses at construction, so `TemplateSyntaxError` surfaces where Django's does.** The Rust parse ran at first `render`, so a syntax error surfaced one call later than `Engine.from_string` / `get_template`, and a defect in an untaken branch never surfaced at all; 111 suite cells asserted the timing. Parse in `DjustTemplate.__init__` through `TEMPLATE_CACHE`, raise `DjustTemplateSyntaxError` (Django's `TemplateSyntaxError` + `RuntimeError`), and promote the two render-time refusals Django has at parse (`Unsupported template tag`, `Unknown templatetag argument`). **Shipped 2026-09-02**: parse at construction; 47.09% engine (+32 cells); the 75 remaining `not raised` cells are engine-grammar gaps filed as follow-ups (#2576–#2580; message text #2581). Final residue count at close: **65** `TemplateSyntaxError`-not-raised cells (from 111), plus 5 of a different class. Mechanism done; residue sliced into #2576–#2581 and #2617. | v1.2.0 |
| ~~**P3**~~ | ~~#2563~~ ✅ **PR #2607** | **`{% url %}` fails soft to `''` where Django raises `NoReverseMatch`.** Inherited, not decided. With the Django suite in place this becomes a measurable choice: `template_tests/syntax_tests/test_url.py` encodes Django's answer. Decide, document, and either match it or write the rule down. **Closed 2026-09-03.** Matches Django: raises `NoReverseMatch`. | v1.2.0 |
| ~~**P1**~~ | ~~#2548 (security)~~ ✅ **PR #2554** | **Custom filters declared `is_safe=True` must not mark UNSAFE input safe.** A registered filter with `is_safe=True` marks its output safe unconditionally; Django's contract is `is_safe` *preserves* safety, so an unsafe input stays unsafe (the same class as the #2285 advisory). `{% load %}` (next row) widens the filter surface to every library a project installs, so this lands FIRST. Fix at the single sink in `renderer.rs`; re-point the test that pins the wrong behaviour; probe encoded variants end-to-end (#1825). | v1.2.0 |

### v1.2.0-4 — Install and positioning (drain bucket → ships in 1.2.0)

*Goal:* the sentence "use djust just for its templates" is true at `pip
install`, at `import`, and on the front page, with the v1.2.0-1 number next to
it.

| Priority | Issue | Summary | Target |
|---|---|---|---|
| ~~**P1**~~ | ~~#2559~~ ✅ **PR #2573** | **Importing the backend must not import the LiveView stack.** `djust/__init__.py:10` imports `live_view` eagerly, so `djust.template_backend` pulls `channels`, `presence` and over 160 other modules into a project that only wanted templates. Make the package init lazy (PEP 562 `__getattr__` for the public names) and pin it: a test that imports the backend in a fresh interpreter and asserts `channels` is absent from `sys.modules`. Non-breaking. **Closed.** | v1.2.0 |
| ~~**P2**~~ | ~~#2560~~ ✅ decided | **Decide the extras shape for a templates-only install.** `channels[daphne]` and `msgpack` are hard dependencies (`pyproject.toml`). Moving them behind `djust[live]` makes a bare `pip install djust` lose the WebSocket stack — a breaking change that needs a deprecation cycle and belongs at a 2.0 boundary — or there is an additive alternative (a documented `djust[templates]` that adds nothing, or a metadata-only companion). A decision row: write the options down, pick one, record it in ADR-007's taxonomy table. **Decided 2026-09-02**: no extra in 1.x (an extra can only add deps); ship the additive half (#2559 lazy init + C016); `djust[live]` at the 2.0 boundary with a 1.x deprecation warning. Written in `docs/TEMPLATE_BACKEND.md` Quick Start. | v1.2.0 |
| ~~**P2**~~ | ~~#2561~~ ✅ **PR #2629** | **"Rust templates for any Django view" as a headline, with numbers.** The README and djust.org get a section saying what `docs/TEMPLATE_BACKEND.md` already knows: any `TemplateView` or `render()` call, one `TEMPLATES` entry, no client.js. It carries two numbers and nothing softer — the Django-suite percentage from v1.2.0-1, and the measured "7–11x on filter-heavy templates, no faster on static markup" the README already claims (`README.md:22`). The scaffold already configures the backend; say so. **Shipped 2026-09-03.** README section carrying 71.35% (pinned by the generalized `<!-- django-suite-claim -->` test) and the existing 7–11x benchmark figure. djust.org copy not yet done — the issue's own site half is a separate repo and stays open there if wanted. | v1.2.0 |
| ~~**P3**~~ | ~~#2562~~ ✅ **PR #2574** | **A `C`-category system check for the `TEMPLATES` shape.** Warn when `DjustTemplateBackend` is configured without a `DjangoTemplates` entry after it (admin and contrib templates need one; the scaffold emits both, `scaffolding/templates.py:201`), and when two entries share a `NAME`. Next free `C5xx` id, checked against the registry at registration time (the #1561 V012/V014 collision). **Closed.** | v1.2.0 |

### v1.2.0-5 — the discussion #2437 cluster: getting-started is broken (drain bucket → ships in 1.2.0)

*Goal:* a reader who follows `README.md` gets a page that mounts. Opened
2026-09-03 from [discussion #2437](https://github.com/djust-org/djust/discussions/2437),
an external report whose second half we closed as user error on #2501 and which
was in fact our own quickstart. Four issues, one of them release-blocking.

| Priority | Issue | Summary | Target |
|---|---|---|---|
| **P0** | #2631 | **Every documented `dj-view="{{ dj_view_id }}"` renders an EMPTY attribute.** `dj_view_id` has never existed in the code — `git log -S` finds no commit; it lives in 18 Markdown lines and nowhere else. Django resolves it to `''`, so the snippet emits `dj-view=""`, `03-websocket.js:1324` refuses the mount and `:1340` warns. Verified end-to-end on 1.2.0rc1 through a real HTTP GET. Two further phantoms: `{{ view_name }}` (`schema.py:1302,1348`, the MCP surface, so agents generate it too) and `{{ view_id }}` (`docs/guides/turbonav-integration.md:69`). `docs/website/api-reference/liveview.md:73` asserts `super().get_context_data()` provides it; `QUICKSTART.md:180` offers the broken form as the *fix* for the sibling warning. Docs split 45 correct / 18 broken; every shipped scaffold emits the dotted path. **Blocks 1.2.0 GA** — it breaks the front-page quickstart for every new user. | v1.2.0 |
| **P2** | #2632 | **`autoMount` picks a valueless `dj-view` on a sticky/embedded root.** `03-websocket.js:1316` uses a bare `[dj-view]` while its two siblings at `:542` and `:688` use `[dj-view]:not([dj-sticky-root])`; `{% live_render %}` emits a valueless `dj-view` (`live_tags.py:1434,1900,2207`), so document order decides whether the page mounts. Same warning as #2631 but reachable with a correct template, so the docs fix does not close it. #1646. The `:1319` fallback is also dead code (`[dj-view]` strictly contains `[dj-root][dj-view]`). | v1.2.0 |
| **P2** | #2633 | **Component markup is still ESCAPED on all four render paths** — "PR 2 of #2501", deferred in PR #2508's body and never filed, so the reporter's original complaint still reproduces. The suite carries a `strict=True` xfail citing an issue number that did not exist (`test_object_attribute_resolution_2501.py:153`). Needs *two* mechanisms, not one: reorder `_collect_safe_keys` past `normalize_django_value` on the LiveView path (`rust_bridge.py:988-1002` — a Component is flattened to a `SafeString` *after* the scan, so it never becomes an `Encoded` and #2621 cell O cannot reach it), plus the value-carried safe bit for the plain path and for `{{ c.render }}`, which no name-keyed scan can ever cover. Decided: `{{ component }}` renders unescaped rather than requiring `|safe` — Django's `conditional_escape`/`__html__` contract, and `|safe` at the call site cannot catch anything the component already built. Open question: #2621 pins *escaped after a msgpack round trip* as intended, which for a component means non-deterministic output; reachability unestablished. **Scope now also covers the unescaped `_render_custom` fallback tier** (`base.py:349` blanket-`mark_safe`s six raw f-string sites in `components/ui/`); bounded — the Rust and template tiers escape, so it needs `_RUST_AVAILABLE == False`. | v1.2.0 |
| **P3** | #2634 | **Teach `{{ component }}` as the canonical spelling; sweep 27 `{{ x.render }}` occurrences across 15 files.** The #2511 follow-up that was recorded as "filed separately" and never filed. Byte-identical output (`__str__` is `return self.render()`), but `.render` depends on auto-call: under `LIVEVIEW_CONFIG['template_auto_call'] = False` it prints `<bound method …>` into the page while `{{ component }}` still renders. Sequence before #2633 so the `|safe` caveat stays accurate mid-flight. Also decides whether orphaned `docs/website/guides/components.md` gets linked or removed. | v1.2.0 |

### v1.2.0-6 — transport fidelity, wire versioning, and check coverage (drain bucket → ships in 1.2.0) ✅

*Goal:* close the defects filed by an external source review of `main @ 704ab688`
(2026-09-15), each verified by the reviewer against the tree before filing. Two
are **recurrences** of closed issues whose fixes covered only one of several
parallel paths — the #1646 class this repo names as its most-recurring failure
mode — and two were accompanied by a test that passes while the bug executes,
which is why they survived. #2821 and #2823 landed separately as PR #2835: both
had been left as uncommitted worktree state and were rescued rather than
re-derived.

| Priority | Issue | Summary | Target |
|---|---|---|---|
| **P1** | #2829 | **Server-initiated patches (tick/async) still desync the VDOM version.** The `Expected v7, got v8` class #1677 closed for `push_to_view` self-broadcast is live on the two paths that fix did not touch: the client buffers a server-initiated frame (`03-websocket.js:865-874` `break`s before `handleServerResponse`, so its version is never applied) while the server has already allocated that version (`_next_version_armed` runs for `_tick_once` and `_run_async_work`), so the next applied frame fails the strict `clientVdomVersion !== data.version - 1` check (`02-response-handler.js:58`) and forces a full `request_html` recovery. `tests/js/event_sequencing.test.js:166` asserts only that the buffer drained — the flush it asserts is what fires the mismatch. #1646. | v1.2.0 |
| **P1** | #2830 | **`_run_async_work` renders without `_render_lock`** — the one render path of four that does. `server_push`, `db_notify` and `_tick_once` all acquire it; the async path's body contains no reference at all, while it calls `render_with_diff` and `_next_version_armed`. `websocket.py:1556` documents that the render helper's *caller must already hold the lock*, so this violates a stated precondition, on a PyO3 view whose VDOM state is not thread-safe. It is also the enabler for #2829 — a lock-free async render is what can put a server-initiated frame in flight mid-event. | v1.2.0 |
| **P2** | #2831 | **Dotted `dj-keydown.enter` / `.escape` / `.space` never fire.** The delegated selector uses `closest('[dj-keydown]')` and the handler reads `getAttribute('dj-keydown')`, so the dotted form matches neither — and because `keyHandler` is then dot-free whenever it is truthy, `requiredKey` is always null: the modifier-parsing block is dead by construction, not merely unreached. `tests/js/dj-input-modifier-warning-1999.test.js:89` writes the broken form and asserts only that no warning was emitted, so it passes *because* the directive is ignored. Secondary: even once wired, only enter/escape/space are mapped, so `.arrowup` would match any key. | v1.2.0 |
| **P2** | #2832 | **`dj-shortcut` / `dj-click-away` keep firing after the attribute is removed.** #2108 fixed exactly this for the `dj-window-*`/`dj-document-*` registry — its comment names the failure mode verbatim ("morphdom PATCHES a surviving element's attributes … would otherwise keep dispatching a directive the template no longer declares") — but `_sweepOrphanedScopedListeners` still evicts on `!document.contains` alone. With `_isHandlerBound` keying a WeakMap by element, a surviving element keeps both its bound-marker and its listener. #1646. | v1.2.0 |
| **P2** | #2825 | **V008's documented remedy cannot work.** Its return-annotation escape hatch walks `tree.body` only (methods are never collected) and compares a bare name set against the dotted `_get_call_name`, so a call through a module never matches either: `game.claim` and `game.helper` both miss; only a bare `helper()` hits. Recurrence of closed #1609/#1628. `# noqa: V008` still works, which is why it is P2 not P1. | v1.2.0 |
| **P2** | #2827 | **T018 false-positives on framework mixins that set `self.x` dynamically** (`FormMixin.form_setup` → `form_data`/`field_errors`), because the extraction skips any class whose module starts with `djust.`. Found dogfooding the check against `demo_project`; the module involved is unrouted, but the same false positive would hit any routed app using `djust.forms.FormMixin`. Filed by the check's own author, not the external review. | v1.2.0 |
| **P2** | #2833 | **T018 does not fire on `{% extends %}` templates in the system-check path, while `djust_typecheck` does.** The skip itself is a documented, deliberate v1 trade-off — this is about the divergence and its invisibility: on a two-LiveView app whose templates both extend, `manage.py check` and `djust_check` print "all checks passed" having examined zero templates, while `djust_typecheck` reports the same variable on the same tree. The docs claim the two entry points "can never drift apart". | v1.2.0 |
| **P3** | #2834 | **The tick path resolves `_skip_render` + `_force_full_html` differently from the three paths it cites as its model** (tick renders, `dispatch_event`/`server_push`/`db_notify` skip). The new behaviour is arguably the correct one — the commit's own #1646 reasoning says so — which makes this a propagation-or-document task, not a revert. Follow-up to #2822 / PR #2826. | v1.2.0 |

---

### Decision gate — a separate `djust-templates` wheel (not scheduled)

Not a milestone. A gate, with its criteria fixed on 2026-09-01 so that the next
time the question comes up it is answered by measurement rather than re-derived.
Open the split when **all** of the following hold:

1. `cargo check -p djust_templates --no-default-features` has been green for a
   full release (v1.2.0-1).
2. The Django template suite passes at **≥ 95%** through `DjustTemplateBackend`,
   and the number has been stable across two releases.
3. Template-engine issue inflow is under three per month for two consecutive
   months (on 2026-09-01 it was six of the six open issues).
4. Someone outside the project has asked for it.

What the split costs, recorded so it is not rediscovered: a second cdylib (the
templates crate cannot become a Python-level dependency of `djust_live`, which
calls it as Rust), a second entry in the 4-OS × 5-Python publish matrix, two
engine copies and two tag registries in any process that installs both, a
version-skew axis between the two packages, and a decision about the Python half
of the value bridge (`serialization.py` goes with it or gets split). If the
criteria are met, the split is a `[tool.maturin]` entry and a publish job. If
they are not, the answer stays no.

---

## v1.1.1-7 — filter-layer semantics, and one security finding (drain bucket → ships in 1.1.1)

Opened 2026-08-27. Six issues, every one filed by a v1.1.1-6 PR's own differential.

**The security finding first.** Fixing #2274 (`|safe` not surviving an
`is_safe=True` filter) uncovered a **live XSS in shipped 1.1.0**:
`{{ user_bio|unordered_list }}` and `|safeseq` render attacker markup unescaped.
Both filters sit in `SAFE_OUTPUT_FILTERS` — an unconditional "emit unescaped"
grant, *earned* for a sequence because they escape every item they emit. Given a
non-sequence they emit nothing and hand the input straight back, still under the
grant. Correct for the case it was written for; wrong for the case nobody
checked.

It also could not be fixed separately: once an `is_safe` filter preserves the
safety it is handed, that grant survives arbitrarily far down a chain. The
parity fix alone measured **+1067** more-permissive cells; **−663** with the sink
fix included. Shipped together in PR #2285. Draft advisory
**GHSA-9395-2g46-rj3f**, unpublished pending 1.1.1 on PyPI.

**The methodological finding.** PR #2282 established that CPython's own
`html.parser` is not stable across the interpreters CI runs — 3.12.9 vs 3.12.13
differ on 1,108 of 4,000 values, and **3.12.13 vs 3.14.6 differ on 224**. So no
fixed port matches every supported host, and a differential that computes its
reference at run time silently changes meaning with the runner. #2286 asks
whether a Rust reimplementation should track the host version at all.

**Priority Matrix**

| Priority | Issue | Summary | Target |
|---|---|---|---|
| **P1** | `{{ p\|escape\|X }}` passes the UNescaped value to X (#2281) | If `\|escape` is a no-op in a chain, this is a second instance of the #2285 class. Being established as exploitable-or-not before anything else. | v1.1.1 |
| **P1** | Sequence filters do not iterate a string as characters (#2283) | Python iterates `"abc"` as `['a','b','c']`; djust does not, so `join`/`safeseq`/`unordered_list`/`random`/`first`/`last`/`slice` all diverge. Same filters as the #2285 sink — check whether that escape stays load-bearing. | v1.1.1 |
| **P1** | `{{ p\|length }}` counts BYTES, not characters (#2279) | `len("é")` is 1 in Python, 2 in djust. Unmasked 20 pre-existing flips in #2282's differential, where the old `striptags` deleted the non-ASCII tail and the two bugs cancelled. | v1.1.1 |
| **P2** | `needs_autoescape` is ignored (#2284) | Over-escaping only, so not a security gap. But djust has no `{% autoescape %}` tag, so the flag is unobservable — the real question is whether it should exist at all. A decision, not a patch. | v1.1.1 |
| **P3** | `pprint` never wraps (#2277) | `pprint.pformat` wraps at width 80 via a real line-breaking algorithm, not a width check. Measure before scoping; "close with rationale" is legitimate. | v1.1.1 |
| **P3** | Should `striptags` be version-aware? (#2286) | 224 of 4,000 values differ between 3.12.13 and 3.14.6, and 3.14 is in CI's push matrix. Pin one behaviour, track the host, or declare djust's own — argued, not assumed. | v1.1.1 |

---

## v1.1.1-6 — the v1.1.1-5 chain links (drain bucket → ships in 1.1.1)

**COMPLETE 4/4 ✅** — #2273 (PR #2282), #2274 (PR #2285), #2276 (PR #2278), #2277 deferred to v1.1.1-7. #2274's fix uncovered a **shipped XSS** (draft advisory GHSA-9395-2g46-rj3f); see below.

Opened 2026-08-27. Four issues, each surfaced by a v1.1.1-5 PR's own differential
rather than by inspection — and each one an axis that PR's sample did not reach.
That is the recurring shape now: **the sweep finds what the sweep was shaped to
find, and the next issue is whatever axis it held fixed.**

Two are the sharpest kind — silent data loss:

**#2273** — `striptags` deletes everything after a lone `<`, so `"a < b"`
renders `"a "`. Found by #2272's chain axis while porting `Truncator`;
reproduces on `main` independent of that branch.

**#2274** — `|safe` does not survive an `is_safe=True` filter. **24 of Django's
27** such filters diverge on `{{ p|safe|X }}`. #2272 measured it and improved it
(24 → 23, and 5 → 1 on the unchained axis) without closing it, because the
propagation rule itself is the defect rather than any one filter.

The other two are representation gaps #2275's float work walked into:

**#2276** — `normalize_django_value` flattens a Python tuple to a list at the
PyO3 boundary, so `Value::Tuple` is unreachable from a view context and
`{{ (1.0,) }}` renders `[1.0]`. Both `py_repr` and `pprint_value` carry `Tuple`
arms, one with a comment asserting it "must stay reachable" — it is not.

**#2277** — `pprint` never wraps where `pprint.pformat` wraps at width 80:
`[1.5]*40` is 39 newlines in Django and 0 in djust. #2275's differential
reported full `pprint` parity because every container in its sample was short —
the divergence lives entirely on the axis it held fixed.

**Priority Matrix**

| Priority | Issue | Summary | Target |
|---|---|---|---|
| **P1** | `striptags` deletes everything after a lone `<` (#2273) | `"a < b"` → `"a "`. Silent data loss on ordinary prose containing a mathematical `<`. Django's `strip_tags` loops `MLStripper` until the output stops changing and does not swallow the tail. | v1.1.1 |
| **P1** | `\|safe` does not survive an `is_safe=True` filter (#2274) | 24 of Django's 27 `is_safe=True` filters diverge on `{{ p\|safe\|X }}`. The rule, not any one filter, is the defect — `filter_output_is_safe` (added by PR #2269) is the single consumer to fix. | v1.1.1 |
| **P2** | A Python tuple is flattened at the PyO3 boundary (#2276) | `Value::Tuple` is unreachable from a view context, so `{{ (1.0,) }}` renders `[1.0]` where Django renders `(1.0,)`. #2203 added the variant *specifically* so a tuple would render with parentheses; the boundary undoes it. | v1.1.1 |
| **P3** | `pprint` never wraps (#2277) | `pprint.pformat` wraps at width 80; djust emits one line. Needs Python's line-breaking algorithm, not a width check — measure before assuming it is small. | v1.1.1 |

---

## v1.1.1-5 — Django filter-parity divergences surfaced by the #2250 sweep (drain bucket → ships in 1.1.1)

**COMPLETE 9/9 ✅** — shipped 2026-08-27 (PRs #2263, #2269, #2271, #2272, #2275). Four further links collected in v1.1.1-6 above.

Opened 2026-08-27. Unlike v1.1.1-4, these are **not** chain links off a fix —
they are pre-existing divergences that differentials walked into while verifying
something else — nine in total, from #2250's 129,360-cell sweep and #2253's
sibling-filter check, and every one reproduces with a plain string and no
`Decimal` anywhere. They are collected rather than scattered because they share
a cause: djust's filter implementations were written against Django's
*documentation* rather than differentialed against its *behaviour*, so each is
correct-looking and wrong in a detail.

The methodological point worth keeping: the sweep that found them had a **chain
axis** (`escape|X`, `upper|X`, `safe|X`), and that axis is the only reason #2250
caught a 1,195-cell regression in its own candidate fix before shipping it. A
single-filter sweep would have missed it. Whoever picks these up should keep the
chain axis.

**Priority Matrix**

| Priority | Issue | Summary | Target |
|---|---|---|---|
| **P1** | A Python `int` past `i64` loses precision (#2260) | `1234567890123456789012345` does not fit `Value::Integer`, so it lands as a float and renders in exponent form. Same class as #2214's Decimal loss, one type over, and unlike Decimal there is no variant to carry it. | v1.1.1 |
| **P2** | `\|linebreaks` output is HTML-escaped (#2259) | djust escapes its own generated `<p>`/`<br>` markup, so the filter emits visible tags instead of formatting. Django marks it safe. | v1.1.1 |
| ~~**P2**~~ | ~~`escape`/`safe` are no-ops where Django's are stringfilters (#2257)~~ ✅ **closed by PR #2263** | The residue #2250 measured at 22,707 fixed / 1,195 regressed. Its blocker was the numeric-string parse question, which #2253's `floatformat` port settled — Django's `floatformat` is `Decimal(str(text)).quantize(...)` on every input type, so a coerced string is absorbed rather than dropped. Closed without its own PR. | v1.1.1 |
| **P3** | `Display` for `Value::Float` diverges from `str()` (#2258) | `1e300` and `NaN` render differently from Python. The #2203 `django_value_repr` work covered the integral-float `.0` case and not these. | v1.1.1 |
| **P3** | Five filter-algorithm divergences (#2262) | `truncatechars_html` ×2, `truncatewords_html`, `truncatewords`, `urlencode` — each a distinct algorithm difference, batched because they share the "written from docs" cause. | v1.1.1 |
| **P3** | `slugify` maps `.` to `-`; `title` strips whitespace (#2261) | Two small algorithm divergences in the same pair of filters. | v1.1.1 |
| **P1** | `filesizeformat` diverges on EVERY value (#2264) | Django separates number and unit with U+00A0 and djust uses a plain space, plus a pluralization difference — so *every* call is wrong by a byte. Surfaced by #2253's sibling sweep. This is the class #2228 recorded: **a test written with an ordinary space passes while shipping the wrong byte.** | v1.1.1 |
| **P2** | `stringformat:"d"` saturates a >i64 Decimal (#2265) | `9223372036854775807` where Django prints the digits. Same defect as #2260 at a second boundary — plausibly one fix. | v1.1.1 |
| **P3** | `floatformat`'s `u`/`gu` suffixes ignore an overridden `DECIMAL_SEPARATOR` (#2266) | With `DECIMAL_SEPARATOR="!"` Django gives `6666!67`, djust `6666.67`. Falsification-tested rather than assumed when filed. Measured against the pre-#2263 implementation, so re-measure first. | v1.1.1 |

---

## v1.1.1-4 — the v1.1.1-3 chain links (drain bucket → ships in 1.1.1)

**4/6 shipped** — #2244 (PR #2255), #2249 + #2246 (PR #2256), #2250 (PR #2267). #2253 and #2252 in flight.

Opened 2026-08-27. Every issue here was surfaced by a v1.1.1-3 PR's own review or
implementation — this is the chain-shaped case (#2142), where you only learn the
root cause is a *class* rather than an instance from the fix for the previous
link. Filed as they appeared rather than batched, so the chain is visible in the
issue graph instead of only in the PR trail.

Three chains run through it.

**Numeric-equality arms.** #2243 added `(Integer, Float)` arms to `values_equal`;
its implementer measured that **#2244** is the identical hole one type over —
Django says `True == 1` and `True > 0`, djust says false to both, and
`compare_values` has no `Bool` arm either. Pinned as-is rather than fixed, with
`values_identity` noted as the arm that must NOT widen (`True is 1` is false in
Python and both engines already agree).

**Source-grepping pins.** #2238 replaced one prose-counting pin with a shared
`tokenize` stripper — and that fix established a capability limit rather than
removing the class: **#2249** is #2241's pin over *Rust* source, which
`tokenize` cannot parse (it returns the input unchanged, silently, so wiring it
up would look like a fix and be a no-op), and **#2246** is a third Python-side
variant that strips only the module docstring.

**Decimal representation.** #2239 gave each of the three destinations the
representation it needs. **#2252** — the round trip back onto the view, which had
to survive Django's own encoder-less `json.dumps` — is closed by a tagged form
(`{"__djust_decimal__": "…"}`, the Rust `DECIMAL_TAG` name) decoded at every
restore site. What remains is **#2253** (the Rust filter
layer parses `Value::Decimal` through f64, so `floatformat`/`add` lose the digits
the variant exists to carry). **#2250** is the residue #2242 measured and
explicitly declined: string filters consume djust's numberformat rendering where
Django's `@stringfilter` consumes `str(Decimal)` — a different mechanism, and not
confined to the 200-digit cutoff.

**Priority Matrix**

| Priority | Issue | Summary | Target |
|---|---|---|---|
| **P1** | `floatformat`/`add` parse a Decimal through f64 (#2253) | The filter layer discards the digits `Value::Decimal` was added to carry. Measured as an exact set of divergent cells against Django, all equally wrong before the variant — so not a regression, but the half of #2214 that its own filter arms did not reach. | v1.1.1 |
| **P1** | `{% if <bool> == <number> %}` always false (#2244) | Same hole as #2243 one type over: `True == 1`, `False == 0`, `True > 0` all false where Django says true. Both `values_equal` and `compare_values` need `Bool` arms; `values_identity` must not widen. | v1.1.1 |
| ~~**P2**~~ | ~~A Decimal in the session or a signed snapshot is still a float (#2252)~~ ✅ | ~~The one destination #2239 could take neither answer for~~ — Fixed with the tagged round trip: `decimal_for_state_roundtrip` writes `{"__djust_decimal__": "19.99"}` (the Rust `DECIMAL_TAG` name, #2214) and `decode_state_roundtrip` restores a real `Decimal` at eight sites found by grepping the SINK. The issue's framing was corrected by measuring it: the residue is **not** ">15 significant digits" — `float` also changes the **type** (`self.price + Decimal('1')` raises after a reconnect) and drops **trailing zeros** (`Decimal('19.90')` → `19.9`), so 10 of 20 ordinary-money template cases disagreed with Django, against 2 of 20 now (both the separate #2253 gap). Its read-side list was wrong in both directions: `mixins/rust_bridge.py` has no restore path, and `runtime.py`'s `_restore_snapshot`, `time_travel.py` and `_restore_component_state` were omitted. | v1.1.1 |
| **P2** | String filters see the numberformat rendering (#2250) | `truncatechars` 96/600, `make_list\|first` 1/600 against Django. Django's `@stringfilter` consume `str(Decimal)`; djust's consume the rendered form. **Not** confined to the cutoff — `Decimal('1E-9')` diverges. Declined by #2242 with measurements rather than assumed covered. | v1.1.1 |
| **P2** | #2241's pin greps raw Rust source (#2249) | `tokenize` is CPython's, so pointing it at `filters.rs` returns the input unchanged **silently** — a no-op that looks like a fix. Options: a Rust-aware stripper, or move the pin into a `#[test]` over the token stream. Falsification-tested in #2238's helper so nobody wires it up by mistake. | v1.1.1 |
| **P3** | `test_bug_capture_views`' pin strips only the module docstring (#2246) | Third Python-side variant of the same class; migrate it onto the shared `without_prose` / `code_only` helper #2238 introduced. | v1.1.1 |

---

## v1.1.1-3 — the #2214 Decimal follow-ups (drain bucket → ships in 1.1.1)

**COMPLETE 5/5 ✅** — #2238, #2239, #2241, #2242, #2243 all shipped 2026-08-27 (PRs #2245, #2254, #2247, #2251, #2248). Every one surfaced at least one further link; those are collected in v1.1.1-4 above.

Opened 2026-08-26 out of PR #2240 (#2214: `Decimal` reached the client and the
template engine as a lossy binary float). Five follow-ups, each split out under
#1079 rather than bundled, and each carrying a verified reproduction and a fix
shape from the eight review rounds that produced them.

Two are the same defect seen from opposite ends. **#2239** is the half of #2214
that was deliberately not fixed: the Python `normalize_django_value` /
`__default__` pair still returns `float()`, and it is NOT a rare path —
`mixins/jit.py` reaches it at seven fallback sites, so a model with a
`@property` in the template sends the whole object down it. **#2243** is a
pre-existing divergence that #2214 briefly masked and then un-masked when its
equality widening was correctly restricted: `{% if x == 0 %}` is false for
`0.0`, where Django says true, because `values_equal` has explicit arms for
like-for-like types and nothing for mixed int/float. `compare_values` already
has those arms — only equality is missing them.

The remaining three are narrower. **#2241** and **#2242** are both residual gaps
inside strict improvements: a third partial JSON escaper on the object-key path
that emits raw control characters, and a scientific-form coefficient that skips
localization — the latter carrying two folded-in consequences that measurement
showed are a *different* root cause, now split out as #2250. **#2238** is a structural pin that counts prose — a docstring
naming the pattern it guards inflated its own count, which is a false positive
today and a false negative the moment a real call site is commented out.

**Priority Matrix**

| Priority | Issue | Summary | Target |
|---|---|---|---|
| ~~**P1**~~ | ~~The Python Decimal converters are still lossy (#2239)~~ ✅ | ~~`normalize_django_value` / `__default__` return `float()`~~ — Fixed: the audit found the pair is one function with **three** destinations, so each takes the representation its destination needs. Template context keeps the `Decimal` (Rust renders it identically to Django); the wire takes the exact digit string (byte-for-byte Django's own encoder); a round trip back onto the view keeps `float` via one new chokepoint, `decimal_for_state_roundtrip`. Two of the three cited blockers were corrected by running them: the parity invariant keeps holding once restated as `dumps(normalize(x)) == dumps(x)` (stronger, and still covers `Decimal`), and `runtime.py:2561` was never at risk — its state is JSON-round-tripped first; the real unguarded consumers are the ten Django session writes. Residue tracked in #2252 (tagged lossless round trip) and #2253 (`floatformat`/`add` parse a `Value::Decimal` through f64). | v1.1.1 |
| **P1** | `{% if <float> == <int literal> %}` is always false (#2243) | `values_equal` has `(Integer, Integer)`, `(Float, Float)`, `(Bool, Bool)`, `(String, String)` and nothing for mixed numerics, so `0.0 == 0` and `19.0 == 19` are both false where Django says true. Ordering already works — `compare_values` carries the mixed arms. Fix shape: mirror those arms and compare **exactly**, not with an epsilon, which is what avoids re-creating the residue bug #2240 round 6 found (`0.1 + 0.2 - 0.3 == 0` answering true). | v1.1.1 |
| **P2** | `value_to_json`'s object-key path has its own partial escaper (#2241) | Escapes `\` and `"` only — no `\n`/`\r`/`\t` — so a dict key with a newline emits a raw control character into a `<script type="application/json">` body and `json.loads` raises. Raw control chars `0x00`–`0x1F` are unescaped in every arm, key and value alike. One fix covers both: escape the full control range in `json_string_body` and route the key path through it. | v1.1.1 |
| **P2** | A scientific-form Decimal's coefficient is not localized (#2242) | Past Django's `>200`-digit cutoff a Decimal renders scientific, and `localize_number_with` bails on any string holding an `e`: `1.230E-250` stays `1.230e-250` where Django gives `1,230e-250`. Not a regression — the previous release rendered an f64 further from Django than either. The issue folds in `truncatechars` and `make_list\|first` as "the same root cause", but measuring after the fix falsified that: those filters never reach `localize_number` (Django's are `@stringfilter` and consume `str(Decimal)`; djust's consume the numberformat rendering), and their divergence is not confined to the cutoff — `Decimal('1E-9')` diverges at nine digits. Split out as **#2250**. | v1.1.1 |
| **P2** | The #1817 render-send structural pin counts prose (#2238) | `test_every_client_checked_send_path_uses_next_version` regexes raw source, so a comment naming the pattern is counted as a call site — a docstring inflated it from 13 to 14. False positive today; false **negative** the moment a real call site is commented out. Cure is the #2213 one: strip comments and docstrings with `tokenize` first. `tests/test_reset_fixture_hygiene_2234.py::_code_only` already implements it, including the PEP 701 f-string handling a first pass missed, so it can be lifted rather than rewritten (#1077). | v1.1.1 |

---

## v1.1.1-2 — Django-parity sweep: locale/timezone blindness + unported subsystems (drain bucket → ships in 1.1.1)

Opened 2026-08-23 out of a Django-subsystem sweep (`PERFORMANCE_BRAINSTORM.md`
§9) that asked which parts of Django *outside* the template renderer sit on
djust's hot paths, and which have been ported to Rust, bridged back to Python, or
silently skipped. The sweep used **differential probes against Django's own
template engine** rather than inspection, and the first two findings were not
performance items at all — they were wrong output shipping today.

The unifying defect: **the Rust engine is locale- and timezone-blind.** #2209 and
the `floatformat` row below are one defect seen through two filters; the i18n row
is the same subsystem never implemented at all. All three share a fix mechanism —
resolve the active timezone and locale ONCE per render and pass them into Rust,
mirroring the existing `_apply_loop_render_cache_flag` /
`_apply_template_auto_call_flag` plumbing — which is why they bucket together
rather than scattering as unrelated bugs. Doing them separately would produce
three per-value Python round trips where one per-render handoff suffices.

| Priority | Issue | Summary | Target |
|---|---|---|---|
| ~~**P1**~~ | ~~Rust engine ignores `USE_TZ`/`TIME_ZONE` (#2209)~~ ✅ **PR #2218** | Every rendered timestamp is off by the UTC offset. Reproduced end-to-end through `LiveView.render()`: a UTC `23:30` renders `2026-08-22 23:30` where Django renders `19:30` — 4 hours, in the **default scaffold config** (`scaffolding/templates.py:171` sets `USE_TZ = True`). No timezone conversion exists anywhere in `python/djust/` or `crates/`; the only `chrono::Local` is `renderer.rs:1208` (`{% now %}`). Affects both value shapes (`.isoformat()` eager dict, `str()` sidecar). **Shipped 2026-08-25.** Fixed in Rust at format time via `chrono-tz`, with the zone pushed per render as a **thread-local** — mirroring Django's own `timezone._active`, which is what makes per-request `timezone.activate()` work and what keeps two `sync_to_async` worker threads from interleaving. A fixed per-render offset was measured and rejected: one render can straddle a DST boundary. tzdata cost measured before adopting — **+1.16 MB raw, +136 KB compressed**. Also implements the five timezone format codes plus `U`, which had been rendering as their own letter (`H:i T` → `19:30 T`). Two corrections to the issue's own premises: the "naive fix costs a GIL crossing" reasoning is wrong (the serializer is already Python) — the real objection is that it corrupts transported state; and the fix needed TWO render paths, not one (#1646, found by grepping the shape rather than the symbol). Surfaced #2216, #2217, #2219. | v1.1.1 |
| ~~**P2**~~ | ~~`date`/`time` filters diverge on bare `date` / `time` objects (#2216)~~ ✅ **PR #2226** (the `time` half) | `{{ v|time:"H:i" }}` on a `datetime.time` **returns its input verbatim** (`23:30:00` where Django gives `23:30`) — the exact class #2203/PR #2208 fixed for datetimes, still live for a different type, because `format_date`'s parse list carries four datetime shapes and one date-only shape and no time-only shape. A `TimeField` through `|time` is ordinary. The `date` half is a fail-soft divergence (djust renders midnight where Django raises `TypeError`) that Rust cannot replicate without type information the serializer discards, and may be correct-as-designed — it wants a documented decision, like the `{% url %}` row above, not a patch. **`time` half shipped 2026-08-25.** Django's rules were enumerated by running all 38 format characters against a `datetime.time`, because they split three ways the docs do not describe: the time codes format, the TIMEZONE codes empty **in place**, and any DATE code empties the **whole** render. The tz rule is also the opposite of the naive-DATETIME rule one line away (#2209), so getting it wrong in either direction was possible — pinned both ways. Fixed lowercase `a` too (`am` → `a.m.`), found by the same differential on datetimes. The bare-`date` half stays UNCHANGED by decision: Rust cannot tell a `date` from a midnight datetime because the serializer discards the type, so it wants a fail-soft policy call like the `{% url %}` row, not a patch. Surfaced #2227 (a third instance of the same parse-shape class, in `timesince`/`timeuntil`). | v1.1.1 |
| ~~**P2**~~ | ~~`timesince`/`timeuntil` parse RFC3339 only (#2227)~~ ✅ **PR #2229** | Third instance of the parse-shape class behind #2203 and #2216: both filters call `DateTime::parse_from_rfc3339` and nothing else, while `format_date` has grown four datetime shapes and a time-only shape. A **naive** datetime — the normal shape under `USE_TZ = False` — does not parse. Each time the list was extended for the filter in front of us and the neighbouring filters with their own parse went unchecked (#1646 on the datetime-parsing axis). Cure is one shared parse helper, not a third correct copy. Not reproduced end-to-end yet: the failure may be a 500 rather than the silent echo its siblings had, which would change the severity — confirm first. **Shipped 2026-08-25.** Confirmed as the SILENT ECHO, not the 500 the issue guessed — a raw ISO timestamp rendered into the page. Cured with one shared `parse_serialized_datetime` rather than a third correct copy, so the chain (#2203 → #2216 → #2227) ends structurally. Reproducing first also caught a defect the parse fix would have shipped **underneath itself**: a naive value compared against `Utc::now()` where Django uses naive local `datetime.now()` — two hours old read as six in a UTC-4 zone. Making a broken path reachable is its own risk. Surfaced #2228 (the output shape diverges on every input, including values that always parsed). | v1.1.1 |
| ~~**P2**~~ | ~~`timesince`/`timeuntil` output shape diverges from Django (#2228)~~ ✅ **PR #2230** | Separate from #2227's parse, and wrong on **every** input including the aware values that always parsed. Three divergences: Django joins number and unit with **U+00A0** (djust uses a plain space — a test written with an ordinary space passes while shipping the wrong byte); Django shows **two adjacent units** (`3 days, 5 hours`) where djust shows one; and Django's smallest unit is the **minute** (`0 minutes` under a minute) where djust reports seconds. Django's month/year arithmetic is also **calendar-aware**, not fixed seconds, so it drifts near boundaries even once the shape is right. The unit names are `ngettext` lookups, tying full parity to the catalog work — decide whether to ship English-only first. The two filters still carry near-identical 30-line formatting blocks; collapse them in the same change (#1646). **Shipped 2026-08-25 — the chain #2203 → #2216 → #2227 → #2228 is closed.** Ported from `django/utils/timesince.py` rather than approximated, including the calendar-aware year and month arithmetic (Django's own docstring cases: 393 and 397 days are both exactly '1 year, 1 month'). Django's February-28 `MONTHS_DAYS` quirk is reproduced deliberately — parity is the point. Verified by a **1,600-case randomized differential** against `django.utils.timesince`: 0 diffs. Two of my own errors were settled by running Django rather than reasoning, and they resolved in OPPOSITE directions (once the test was wrong, once the code was). Translated unit names are still out — `TIME_STRINGS` are `ngettext` lookups, so full i18n parity needs the catalog work. | v1.1.1 |
| ~~**P3**~~ | ~~Nine Django date format codes unimplemented (#2217)~~ ✅ **PR #2231** | `S w t L b f u c r` fall through `format_date`'s catch-all and render as **their own letter**: `{{ v|date:"jS F Y" }}` gives `22S August 2026`. `S` bites hardest — `jS` is a common idiom and the output is visibly broken. Quiet because rendering an unknown character as itself is *also* correct for a literal, so an unimplemented code is indistinguishable from a literal one without a differential against Django. Mechanical (1–3 lines each); the value is pinning all 26 codes in one table so the next gap cannot hide (v1.0.0rc4 retro finding #1). **Shipped 2026-08-25 — all 38 codes now match Django** (3,000-case randomized differential, 0 diffs). A TENTH code was already implemented and already wrong: `N` is Associated Press style, so March–July are spelled out and September is `Sept.` — half the year, with an existing unit test pinning the wrong answer. The sampling lesson landed **three times inside the PR built to prevent it**: `N` plus two gate-off mutations (`W` as `ordinal/7+1`, `o` as the calendar year) all survived a table that enumerated every CODE while sampling three VALUES per code. Enumerate-every-variant applies to every axis, not the one you noticed. Localized month/day names remain open as piece 2 of #2221. | v1.1.1 |
| ~~**P2**~~ | ~~`simple_live_view` cannot render at all (#2219)~~ ✅ **PR #2233** | `get_context_data` walks `dir(self)` and getattrs each name, reaching Django's `View.as_view` — a `classonlymethod` that raises `AttributeError` on any **instance** — so every render fails before a template, and `except Exception` turns it into a generic message. Unexported, untested, and its class is named `LiveView`, so grepping `SimpleLiveView` finds nothing and it reads as unused when it is merely unfindable. Only outside reference is `pyproject.toml:330` listing it as an ADR-023 strict-typing island — type-checked, never executed. Wants a **decision** (remove it, or fix + test + export under a non-colliding name), not a one-line `try/except`. Found auditing render paths for #2209; PR #2218 wired it to the shared handoff anyway and its test asserts the `AttributeError`, so that test reddens the moment this is fixed. **Shipped 2026-08-25.** Fixed rather than removed, and the class renamed `SimpleLiveView` so it stops shadowing `djust.LiveView` — the name collision is *why* it stayed invisible for two PRs. The fix is the `AttributeError` guard, not a name exclusion: `as_view` is deliberately NOT in the plumbing set, because listing it in both places made the two mechanisms shadow each other and re-introducing the ORIGINAL bug left the suite green (#2129). Also fixed a cross-test leak **this release introduced**: a reset fixture using `translation.deactivate_all()` left `NUMBER_GROUPING=0` for every later test in the worker. | v1.1.1 |
| ~~**P1**~~ | ~~The Rust engine is locale-blind (#2221)~~ ✅ **PR #2222** (piece 1 of 3) | **Filed, and the Stage-4 decision is that it does NOT fold into #2209.** Probing widened it twice. It is **not a German-projects problem**: `USE_THOUSAND_SEPARATOR` applies regardless of language, so Django renders `1,234.50` where djust renders `1234.50` **in the default en-us config**. And it is **not confined to `floatformat`**: bare `{{ n }}` and `{{ i }}` are affected too — every rendered number in every template. It does not fold into #2209 because the fix shapes are inverses: timezone needed a self-contained DATABASE in Rust (`chrono-tz`, +136 KB) and nothing from Python but a name; locale needs **Django's own data** (`conf/locale/*/formats.py`, `.mo` catalogs), so the parameters must be resolved in Python and pushed down — reusing the per-render mechanism #2209 already built rather than inventing a second. Split into three: **(1) number separators** — the filed complaint, diverges in en-us, biggest surface, cheapest (3 strings per render); **(2) month/day names** — finite vocabulary (~40 strings), pushable per language; **(3) locale `DATE_FORMAT`** — blocked on bare datetimes rendering as raw ISO strings, its own issue. Do (1). **Piece 1 shipped 2026-08-25** — numbers now match Django across en-us/de/fr, including French's U+00A0. The fold decision recorded above held: the fix shape is the INVERSE of #2209's (Python resolves, Rust applies), because locale is Django's own data while a tz database is self-contained. Applied at the variable-OUTPUT site, not in `Display` — which is also the `{% if x in dict %}` lookup key, so a separator there would have silently missed every such lookup; pinned by a test. `USE_L10N` deliberately unread (inert since Django 5.0). **Pieces 2 (month/day names) and 3 (per-locale DATE_FORMAT) remain open** — both need translation catalogs rather than format parameters. | v1.1.1 |
| ~~**P2**~~ | ~~`live_redirect` hardcodes the DB session backend (#2210)~~ ✅ **PR #2220** | `runtime.py:3978` and `websocket.py:3313` import `sessions.backends.db.SessionStore` directly when synthesizing a request; `settings.SESSION_ENGINE` is never read anywhere in the package. A cache-backed project gets a store that reads a `django_session` row which does not exist → **empty session** on the re-auth path, plus a DB round trip it configured its way out of. `scope["session"]` is correct, so only the synthesized-request path is wrong — which is why it went unnoticed. **Shipped 2026-08-25.** The issue's own request to reproduce before fixing paid three times over. The symptom was worse than filed — a cache-only project has no reason to run the sessions migration, so the likelier shape is `OperationalError: no such table: django_session`, raised lazily wherever the view first READS the session rather than where it was built. The site count was four, not two: `testing.py` has two more, and a `LiveViewTestClient` on a different session engine than the production paths it stands in for is its own trap. And the `signed_cookies` recommendation was wrong — reads work (the "key" IS the signed payload), only writes cannot persist, so it warns once and keeps the reads rather than refusing. All four converge on one `utils.build_session_for_request`, pinned structurally. | v1.1.1 |
| **P2** | (new) | **`{% trans %}` / `{% blocktrans %}` are unsupported** — both raise `Unsupported template tag` from the Rust parser. The error is explicit and actionable (feature gap, not silent bug), but it means **no i18n app can use the Rust engine at all**, which is a large excluded population for a framework whose pitch is that the fast path is the default path. Sequence per #1077: bridge through the existing Python tag registry first to unblock, port `.mo` catalog parsing into Rust second only if measurement justifies it. | v1.1.1 |
| **P3** | (new) | **`{% url %}` fails soft to `''`** where Django raises. Consistent with djust's silent-empty policy for bad template paths, so this may be correct-as-designed — but it is currently *inherited* rather than decided, and a typo'd URL name renders a dead link instead of an error. Wants a deliberate call + a documented rule, not necessarily a code change. | v1.1.1 |
| **P2** | (new) | **Model-backed render benchmark** (`PERFORMANCE_BRAINSTORM.md` §7). No `models.Model` subclass exists anywhere under `tests/benchmarks/` — every fixture is plain dicts — so the entire Python↔Rust boundary cost is invisible to CI. Gate for all remaining perf work in that document. **The fixture requirements are the point**: a `select_related`-only fixture measures ~0 and would falsely "prove" the getattr sidecar is free; it must also carry a `@property` column, a reverse-relation call, an un-`select_related` FK, and an attribute-change event, and must instrument whether the `SetText` fast path was actually taken. | v1.1.1 |
| ~~**P1**~~ | ~~A third Python→Value converter checks `i64` before `bool` (#2212)~~ ✅ **PR #2213** | PyO3 0.29 extracts a Python `True` as `i64` `1` (its own `test_i64_bool` asserts this), so any converter trying `i64` first has a **dead `bool` arm**. Three such converters exist; #2211 fixed one, and `djust_live/src/lib.rs:2346` still checks `i64` at `:2346` before `bool` at `:2352` — a bool crossing that path comes back as Python `1`. Split out of the #2211 review to keep that PR scoped (#1079). Same #1646 shape as the rest of this bucket: one invariant, three implementations, and the compiler cannot see a divergence in any of them. **Trace the callers before scoping severity** — the issue does not, and that decides whether this is cosmetic or a live wire-format bug. **Shipped 2026-08-25.** Severity resolved as a live wire-format bug, not cosmetic: `serialize_python_value` is the JIT template-serialization path, so every `BooleanField` on a model reached Rust as `Value::Integer(1)` and rendered `1`/`0` where Django renders `True`/`False`. The count was wrong too — a structural grep found **six** such converters, not three, and a review gate-off proved **five have no behavioural test at all** (reverting #2211's fix left the suite green). Guarded structurally rather than by hand-enumeration. Surfaced #2214. | v1.1.1 |
| **P2** | `DecimalField` reaches the client as a lossy float (#2214) | `extract::<f64>()` sits ABOVE the `Decimal`/`UUID` stringify branch in the same `serialize_python_value` that #2212 fixed, and PyO3's `f64` extraction honours `Decimal.__float__` — so that branch is **dead for `Decimal`** and every `DecimalField` crosses as a binary float: `Decimal('12345678901234567890.123456789')` arrives as `1.2345678901234567e+19`. `DecimalField` is what Django projects use for money, and binary floats are precisely what it exists to avoid. The function's own doc-comment claims these convert to strings — false about the code it sits on (#1867). Second instance of the #2212 class in one function; the fix should widen the structural guard to the general rule (**no `type_name ==` special case below a permissive `extract::<T>()`**) rather than pin one more pair. **Guard shipped 2026-08-25 (PR #2224); the issue stays OPEN by design.** The one-line fix it suggests was measured to REGRESS two template behaviours — this value goes back into the template context, not only onto the wire, so `{{ p|floatformat }}` gives 19.99 instead of 20.0 and `{% if p > 10 %}` takes the false branch once it is a string. Needs a decision (a Decimal-aware `Value` variant vs an accepted precision limit), not a patch; three options are on the issue. What shipped is the half the issue itself called more valuable: the sweep generalised to *no `type_name ==` special case below an extract that swallows it*, with a **measured** capture table that caught an error in its own first draft (PyO3's i64 uses `__index__`, not `int()`). A strict xfail is the tripwire: fixing this makes the test XPASS. | v1.1.1 |
| ~~**P2**~~ | ~~The Django-template backend never pushed per-render settings (#2223)~~ ✅ **PR #2225** | The caller set #2209 and #2221 pinned was missing a **top-level** path: a plain Django template through `DjustTemplateBackend` rendered `1234567|23:30` where Django renders `1,234,567|19:30`. Survived two PRs because the thread-local persists — a worker that already served a LiveView carries a correct environment into later backend renders, so it only shows on a thread that has not. Wired at the top-level entry, not inside `_rust.render_template*`: measured at ~12µs against a ~15µs render, and most calls are nested ones that already inherit. Two of my own test claims failed their gate-off and were corrected in the test file — the fresh-thread fixture is hygiene rather than a detector, and one of three cases cannot detect the defect at all. | v1.1.1 |
| **P2** | The #1882 wire-version pollution flake is still live (#2215) | `test_time_travel_jump_recovery_version_is_current` failed in CI on PR #2213 with `arming event must be 2, got 3` — the exact counter-bump signature `python/djust/test_isolation.py:16` documents as **cured** by `reset_djust_globals`. Trigger was adding two cases to an unrelated test file: no production code on that path changed, but the re-shard was enough. New narrowing this sighting adds — the mount baseline assertion **passed** and the next one failed, so the bump happened *during* the test on an already-clean connection, pointing at a **live producer** (lingering task / watcher / tick loop) rather than buffered state. A pre-test reset cannot cure that. Did not reproduce locally (3/3 green full CI-way, 3/3 targeted); needs the runner's 4-worker sharding, so pin `-n 4`. Concrete sighting for #2187; likely duplicates it. | v1.1.1 |

**#2209 — the fix shape is the load-bearing decision, not the diagnosis.** The
naive fix is a per-value `timezone.localtime(dt)` in the serializer, which
reintroduces a GIL crossing per rendered datetime in one of the few render paths
that currently has none — a crossing per cell on a table of timestamps. Do it as
a once-per-render tz+locale handoff into Rust (`chrono-tz` for the conversion)
instead. Cost to measure before committing: `chrono-tz` bundles a compiled tzdata
table into the wheel. Note this is adjacent to code that shipped 2026-08-23 —
#2203 / PR #2208 fixed datetime *parsing* in these filters; timezone was never in
that issue's scope, so this is the next layer down rather than a regression.

**Sequencing.** The three locale rows (#2209, `floatformat`, `{% trans %}`) should
be scoped together at Stage 4 even if they ship as separate PRs, because the
per-render locale handoff is the shared foundation and building it three times is
the #1646 failure mode in advance. The i18n row is separable — it needs a catalog
lookup that tz/l10n do not — but it consumes the same locale handle.

**#2210 evidence grade.** Filed WITHOUT the `confirmed` label, deliberately:
#2209 was reproduced at runtime twice, #2210 rests on reading the two call sites
plus Django's session-engine contract. Confirm with a regression test that
overrides `SESSION_ENGINE` to the cache backend before treating the fix as
validated — and gate-off it (#1468), since a test asserting only "a session
exists" passes either way against the hardcoded DB store. One case needs a real
decision rather than a mechanical swap: `signed_cookies` sessions cannot be
written from a WebSocket at all (no response to set a cookie on) and want a
documented, logged refusal.

**What is deliberately NOT in this bucket.** `PERFORMANCE_BRAINSTORM.md` carries
fifteen ideas; only the six rows above are here. The rest — the getattr-sidecar
remainder, attribute slots in the parse/diff bypass, copy-on-write state, query
batching, context-processor memoization, the doubled `get_context_data()` on the
state-save path, custom-filter bridge batching — are **unranked pending the
benchmark row above**, and that document's own §2 records what happens when this
project ranks perf work on reasoning instead of measurement: its first draft
mis-ranked two of three top items because §1's baseline table had omitted the
machinery they proposed re-building. Promoting them to ROADMAP rows before §7
measures anything would repeat exactly that. They stay in the brainstorm until
there are numbers.

## v1.1.1-1 — post-1.1.0 process drain: merge-gate enforcement + roadmap accuracy (drain bucket → ships in 1.1.1)

Opened 2026-08-10, immediately after the 1.1.0 final cut (PR #2180). Both items
are process/CI debt surfaced BY that release prep — neither changes framework
behaviour, which is why they bucket into a patch release rather than 1.2.0.

**#2017 was deferred out of this bucket and then taken into it.** It was held
because flipping the flag changes VDOM behaviour for every `[dj-virtual]` user
and #1122 exists for exactly that. What unblocked it was not new appetite but a
working experiment: #2185 and #2194 both had to ship before the browser gate had
a control arm that was not itself broken. Still deferred: **#1561**
(bug-capture iter C, `priority:low`, multi-day Redis-store feature).

| Priority | Issue | Summary | Target |
|---|---|---|---|
| ~~**P2**~~ | ~~`main` has no required status checks (#2163)~~ ❌ **closed, not planned** | Branch protection sets `required_status_checks: null`, so the entire `test-summary` aggregate — rust, python, javascript, browser-smoke, nav-hooks-guard, security-tests, demo-checks, benchmarks — can be red and the merge button stays live. #1713 one level up: being in `needs` is not the same as gating. Blocked on a prerequisite: `test.yml` carries `paths-ignore` for `**.md`/`docs/**`/`CHANGELOG.md`, so a required `test-summary` would leave docs-only PRs permanently unmergeable. **Closed 2026-08-25 as a POLICY decision, not a blocked one.** The prerequisite this row cites is already solved — `test-summary-docs-shim.yml` was built precisely so the check can be required without stranding docs-only PRs, and it skips on mixed PRs so it can never green-wash. So nothing technical stands in the way. It stays off because `--admin` is the working convention and bypasses required checks anyway: with effectively one committer the gate would be theatre on the path actually used. The FINDING stands and is worth keeping — the aggregate is not a merge gate, and #1713's rule (being in `needs` is not gating) is the thing to check whenever a CHANGELOG says something "now gates X". Revisit if the repo gains contributors or `--admin` stops being routine. | v1.1.1 |
| **P1** | ~~ADR-026 iteration 3 — flip `virtual_keyed_ops` ON (#2017)~~ ✅ | The gate the ROADMAP set (real browser evidence) could not be met until #2185 and #2194 shipped, because until then the CONTROL arm was as broken as the test arm and every A/B compared OFF against OFF — the source of this feature's four withdrawn diagnoses. With a healthy list: an insert at server position 5 lands at pool index **60 (tail)** with the flag off and **5** with it on; a removal leaves the pool unchanged off and drops the right key on; a reverse is ignored off and exact on. | Shipped (PR #2197) |
| **P1** | ~~post-mount reinit is gated behind `requestAnimationFrame` (#2194)~~ ✅ | `03-websocket.js:628` schedules ALL post-mount work — `reinitAfterDOMUpdate()`, `_mountReady`, form recovery, `dj-auto-recover` — through rAF, which browsers do not fire in a hidden tab. Measured: `visibilityState "hidden"` → no reinit at all, so the #1610 mount morph wipes the `[dj-virtual]` shell with nothing to restore it. Hidden-at-load is ordinary (background-tab open, session restore, prerender). Open question that decides severity: does a queued rAF fire on refocus (self-heals) or not (permanent)? | Shipped (PR #2196) |
| **P2** | xdist order-dependent test flake (#2187) | A test failed on a first `-n auto` run, then passed in isolation and on re-run, with `main` clean — the signature of sharding/order pollution, not a regression. Needs the failing test id captured on the next sighting; then the #2053 playbook (pin the distribution, bisect the polluter, fix at source, gate with 3 consecutive clean runs per #182). | v1.1.1 |
| **P2** | 113 shipped ROADMAP rows are not struck through (#2181) | 134 `**Pn**` rows in completed `v1.1.0-N` buckets carry no `~~`/✅; of the 128 issues they reference, 113 are closed and only #2017/#1561 are open. Cosmetic today because each bucket carries an authoritative `COMPLETE n/n ✅` line, but `/pipeline-next` reads these rows to pick work. | v1.1.1 |
| ~~**P2**~~ | ~~RETRO.md: 121 unchecked Open Items reference already-closed issues (#2200)~~ ✅ **PR #2232** | Sibling of #2181, one file over: 121 `- [ ]` rows in RETRO.md whose referenced issues are ALL closed — **including the row proposing to automate this check**, which is the finding. RETRO.md currently carries 197 unchecked items total, so roughly 60% of the open-work signal in the project's own retro ledger is noise. Fix mechanically (resolve each row's issues, strike the settled ones) and then decide whether a pre-commit check is worth it — note #2181 and this one are the same class, so a single checker could cover both files. **Shipped 2026-08-25 — 168, not 121** (more issues closed in between, a dozen of them in this drain). Fixed by EXTENDING `scripts/check-action-tracker.py` rather than adding the sibling script the issue proposed: it already owned the batched fetch, `--fix`, the Makefile target and the tests, and RETRO.md's two structures drift identically. A numbering COLLISION nearly wrote a false citation — `Action Tracker #329 (GitHub #2142)`, and tracker numbers collide with real issue numbers, so a first pass reported #2142 as closed by #329's PR. All 117 citations were verified against GitHub individually before commit (#1197). | v1.1.1 |

**#2194 — post-mount reinit vs. hidden tabs** — Split out of #2185, whose
init-order half shipped in PR #2195. Both halves wore one symptom. rAF is the
right tool for the paint-timing reason it was chosen (FIX #619 — avoiding a
mid-paint layout recalc that flashes on pre-rendered pages) and the wrong tool
as the ONLY path to correctness-critical work. Three candidate shapes are in
the issue; the smallest is to keep rAF for the visual work and run
`reinitAfterDOMUpdate()` unconditionally, since it is idempotent
(`initVirtualLists` checks `STATE` + `structureIntact`). Confirm the flash came
from layout-reading work rather than re-init before assuming that is free.

**#2187 — xdist flake** — Deliberately NOT a code task yet: the failing test id
was not captured when it was seen. The first step is observational (record the
id on the next occurrence), which is why this sits below #2194 despite both
being open. Related scar tissue: #2053, #1159, and the 3-clean-runs gate (#182).

**#2163 — required status checks** — Verified 2026-08-10:
`gh api repos/djust-org/djust/branches/main/protection -q .required_status_checks`
returns `null`, `enforce_admins` is `false`, and the two active rulesets
contribute **0** rules to `main`, so classic branch protection is the only
mechanism in play. The prerequisite is load-bearing: a *required* check that
never reports leaves a PR at "Expected — Waiting for status to be reported"
forever, and this repo's two-commit convention (impl+tests / docs+CHANGELOG)
makes docs-only PRs a normal shape, not a rarity. Order: land an
always-reporting companion job first, confirm the context name on a green
`main` run, then add `test-summary` to required checks.

**#2181 — roadmap row accuracy** — Single-script transformation per #1312, not
incremental edits: for each `**Pn**` row whose referenced issue is CLOSED, wrap
the summary cell in `~~…~~` and append ` ✅`, leaving #2017 and #1561 alone.

## v1.1.0-14 — post-13 drain: form-validation wire contract + dj-virtual content ops + process debt (drain bucket → ships in 1.1.0)

Open-issue drain (2026-07-26) of everything except #1561 (priority:low iter C —
multi-day Redis-store feature, held). Three of the five were filed BY the
v1.1.0-13 drain's own retro; #2137 is a fresh external report against 1.1.0rc8.

Shape note on #2017: draining #2136 UNBLOCKS iteration 3, but flipping
`set_virtual_keyed_ops` changes VDOM behaviour for every `[dj-virtual]` user
and #1122 exists for exactly that. Iteration 3 is taken only if #2136's fix
plus real browser verification produces evidence worth flipping on — recorded
here so the decision is visible either way.

| Priority | Issue | Summary | Target |
|---|---|---|---|
| **P1** | ~~`FormMixin.validate_field` expects `field_name`, client sends `field` (#2137)~~ ✅ | The framework's own signature diverges from its own wire contract, and `**kwargs` swallows the mismatch instead of raising — a user overriding the documented signature gets a handler that runs on every keystroke and never receives the field. No error, no warning; the form looks live and is inert. Reported against 1.1.0rc8. | Shipped (PR #2141) |
| **P1** | ~~`[dj-virtual]` content patches for surviving rows are index-addressed (#2136)~~ ✅ | `reconcile_virtual_keyed` recurses into survivors with a child path built from the item's ABSOLUTE index, meaningless for a windowed container; the patch carries no dj-id so it resolves positionally. Measured: editing a row after a scroll silently rewrites a DIFFERENT row, `applyPatches` returns true, no warning. Blocks ADR-026 iteration 3. | Shipped (PR #2146) |
| **P2** | ~~One source of truth for the client-size figures (#2138)~~ ✅ | Three copies describing two artifacts; only the README pair is checked, and the unchecked CLAUDE.md pair had drifted >2×. Prefer generating the figures at build time over adding a second checker. | Shipped (PR #2147) |
| **P2** | ~~Detect a red `main` proactively (#2139)~~ ✅ | Three failing tests on `main` made the pre-push hook reject every branch, including ones unrelated to the failure; took three failed pushes to diagnose. Wants a scheduled main-suite check AND a hook that distinguishes pre-existing merge-base failures from branch-caused ones. | Shipped (PR #2149) |
| **P2** | ~~Backfill milestone retros for v1.1.0-12 and #2094–#2128 (#2140)~~ ✅ | `RETRO.md` jumped v1.1.0-11 → v1.1.0-13; ~32 PRs have no milestone entry and #2094–#2128 were never bucketed. Per-PR retros exist as comments, so this is synthesis, not archaeology — what was lost is the Action Tracker rows. | Shipped (PR #2141) |
| **P2** | ~~`**kwargs` turns a handler param-name mismatch into silence (#2144)~~ ✅ | The mechanism behind #2137: every djust handler with `**kwargs` absorbed a wrong parameter name instead of raising. `validate_handler_params` now warns on a **near-miss** key — measured to fire on 0 of the 110 keys that legitimately reach `**kwargs` across the suite, while catching #2137's exact shape. | Shipped (PR #2151) |
| **P2** | ~~Remove the unreachable `data-field_name` (#2145)~~ ✅ | The artifact that made #2137's false mechanism look true. Traced unreachable on every path the framework emits, then deleted; three `wizard.py` docstrings asserting the same false claim corrected. | Shipped (PR #2150) |
| **P2** | ~~Finish the client-size sweep (#2148)~~ ✅ | 24 corrections across 14 files, all ~11× wrong; plus a coverage pin that makes "guarded" mechanical rather than an act of diligence. | Shipped (PR #2152) |
| **P2** | ~~Close Action Tracker rows when their issue closes (#2143)~~ ✅ | 65 of 70 `Open` rows were already resolved — the health signal retros quote was wrong by an order of magnitude. | Shipped (PR #2153) |
| **P2** | ~~Chain-shaped drains need an estimation convention (#2142)~~ ✅ | Codified in CLAUDE.md: mark chain-suspected at Stage 4, file link N+1 immediately, count a chain as one finding and N PRs — and do not estimate one up front. | Shipped (PR #2153) |
| **P2** | ~~Detect a red `main` proactively (#2139) — flaky test surfaced by the drain (#2154)~~ ✅ | `test_time_travel_jump_recovery_version_is_current` fails ~1 in 5 under `-n auto`, passes 3/3 in isolation, and appeared on two branches touching neither the module nor its path. Order- or timing-dependent. | Shipped |

**#2137 — validate_field wire-contract mismatch** — `python/djust/forms.py:169`
takes `field_name`; `09-event-binding.js` sends `field` at three send sites
(`:527`, `:977`, `:1774`) and `20-model-binding.js` documents the same `field`
key for `dj-model`, so the CLIENT is consistent and the Python signature is the
divergent one. No remap exists between them (grepped `forms.py`,
`websocket.py`, `runtime.py`). The `**kwargs` in the signature is what turns a
`TypeError` into silence.

**#2136 — key-address the content ops** — ADR-026 Option A originally sketched
an `Update(key, …)` op for exactly this; iterations 1 and 2 delivered the
structural ops only. Two candidate fixes in the issue: key-address content
patches too, or give the emitted patches a dj-id and extend the #2113 guard.
Option 1 is the coherent one — it makes the whole `[dj-virtual]` patch surface
key-addressed rather than half.

## v1.1.0-13 — post-12 drain: dj-virtual client applier + stream identity + wire-format decision (drain bucket → ships in 1.1.0)

**COMPLETE 3/3 (2026-07-26)** ✅ — #2129 (PR #2131), #2130 (PR #2132), #2017
iteration 2 (PR #2135), plus two issues the drain itself surfaced: #2133
(PR #2134, `main` was RED — three doc-snippet tests failing on a clean
checkout, blocking every push via the pre-push hook) and #2136 (filed, blocks
ADR-026 iteration 3).

Cost is worth recording: **#2129 took five review rounds and four 🔴s**, every
one silent destructive over-deletion and every one a regression vs `main`.
Rounds 1-3 patched VALUES and each left a neighbouring value uncovered; what
closed it was changing the shape of the fix to a rule about the OPERATION
(`identity OR factory`, factory bounded to one row). Three of my own gate-off
measurements were also wrong — two reported 0 for mutations that had silently
not applied or had broken the module, one reported 16 for a syntax error. The
hardened harness (asserts each mutation applied AND changed something, counts
pytest errors as well as failures) is the reusable artifact.

#2017 does NOT close: iteration 3 (flip the flag, wire the Python config) is
soak-gated per #1122 and now additionally blocked by #2136.

Open-issue drain (2026-07-25) of everything left except #1561 (priority:low iter C —
multi-day Redis-store feature, held). Two of the three were filed BY the v1.1.0-12
drain's own PRs, scoped out under #1079 rather than widened into them.

Shape note: #2017 does NOT close here. ADR-026 sequences three iterations and
iteration 1 (the dark differ) shipped in PR #2126. This bucket takes **iteration 2**
— the client applying the keyed ops, still dark. **Iteration 3** (flipping the flag,
which changes VDOM behavior for every `[dj-virtual]` user) is soak-gated per #1122
and stays open deliberately. #2130 is a DECISION, not a fix: two of its three
options are compat events, so it may close without code.

| Priority | Issue | Summary | Target |
|---|---|---|---|
| **P1** | ~~`Stream.delete` server-side filtering bypasses a custom `dom_id=` factory (#2129)~~ ✅ | The #2121 convergence reached the three dom_id sites but not `Stream.delete`'s `_deleted_ids` resolution; an id-less item under a custom factory emits a matching dom_id yet is never removed from `items` — and id-less items are the canonical reason to have a custom factory | Shipped (PR #2131) |
| **P2** | ADR-026 iteration 2 — client applies the keyed splice ops (#2017) | Teach `12-vdom-patch.js` to apply `VirtualInsert`/`VirtualMove`/`VirtualRemove` through `29-virtual-list.js`'s item pool, reusing `_virtualInsert`/`_virtualPrune` rather than adding a second path (#1646). Emission ORDER is load-bearing — the anchors depend on it, so these must not get natural `_sortPatches` phases | v1.1.0 |
| **P2** | ~~`Patch` msgpack encoding is positional, so `render_binary_diff` output cannot be deserialized (#2130)~~ ✅ | Pre-existing across every variant; `skip_serializing_if` on the interior `d` drops a positional slot (#1541 shape). Latent because the only producer has no non-test consumer. Decide: delete the dead path, drop `skip_serializing_if` everywhere (a client-compat event), or keep documented | Shipped (PR #2132) |

**#2129 — Stream.delete's fourth identity resolution** — `dom_id_for()` routes the
item branch through the user's factory, but `Stream.delete()` still resolves
`_deleted_ids` via `resolve_id`. For an item with no id/pk under a custom factory the
two disagree: the emitted op carries the right dom_id while the item survives in
`stream_obj.items`. Filed from the PR #2127 Stage 11 review with a measured 3-row
table. Suggested cure is to filter `items` by `dom_id_for(item)` equality so both
sides share one identity by construction.

**#2017 — ADR-026 iteration 2** — Iteration 1 (PR #2126) added `VirtualInsert` /
`VirtualMove` / `VirtualRemove` behind `set_virtual_keyed_ops()`, default off, with a
gate that falls back to index diffing (warning DJE-052) for unkeyed or duplicate
keys. The client cannot apply them yet. Iteration 2 wires
`12-vdom-patch.js` → `29-virtual-list.js`'s pool. Constraints established by iteration
1's review: apply in EMITTED order (`before_key` names an anchor a prior op placed —
pinned by a Rust test asserting phase-sorting diverges), reuse the existing pool
helpers, and note the property is scoped to CHILD ops — `InsertSubtree`/`MoveSubtree`
inside a virtual parent still carry an index.

**#2130 — Patch msgpack positional encoding** — Measured: `SetText { d: None }`
encodes as `0x93` (FIXARRAY) and fails its own round-trip with *"invalid length 2,
expected 3 elements"*. `#[serde(tag = "type")]` does NOT force a map encoding under
`rmp_serde`. Pinned as a fact in `wire_protocol_snapshot.rs` with an assertion that
flips if it is ever fixed. Decision needed before any code.

## v1.1.0-12 — post-11 follow-up drain: JS test flake + Makefile PYO3_PYTHON parity (drain bucket → ships in 1.1.0)

**COMPLETE 2/2 (2026-07-18)** ✅ — #2081 (PR #2092), #2082 (PR #2093) both
merged, main CI green. Both were verbatim mirrors of an existing fix (#1077):
#2081 converted the flaky `dj_transition` "re-runs the sequence" case to the
#1839 controllable-rAF stub (ordering invariant + `flushFrame()` drive + gate-off,
10× no-flake); #2082 routed the Makefile's 6 `PYO3_PYTHON` cargo sites through
`scripts/embeddable-python.sh` (the #2080 pre-push-hook fix), with a
lazy-`=` variable proven parse-time-free by an empirical stub-resolver dry-run
test. Both landed clean on first review; no follow-ups filed.

Open-issue drain (2026-07-18) of the two scope-disciplined follow-ups filed
during the v1.1.0-11 drain. Both mirror an existing fix pattern verbatim, so
the risk is low. Deferred (not drain-sized): #2074 (needs Rust include-cache
design; low), #2063 (official adapters — own milestone), #2064 (cross-repo
surface manifest), #2017 (L-sized dj-virtual server-side reconcile), #1561
(priority:low iter C — multi-day Redis-store feature).

| Priority | Issue | Summary | Target |
|---|---|---|---|
| **P2** | ~~dj_transition 're-runs the sequence' rAF flake (#2081)~~ ✅ | The case still uses the polling `waitForClass` helper racing jsdom's ~16ms rAF (#1830 class); convert to the controllable-rAF stub PR #1839 applied to its sibling (`flushFrame()` + ordering-invariant assertion + gate-off sibling) | Shipped |
| **P2** | ~~Makefile `PYO3_PYTHON` targets share the #2072 fault (#2082)~~ ✅ | `test-rust`/`bench`/`clippy`/`test-full` export `PYO3_PYTHON=$(PYTHON)` — the same uv-python-build-standalone unembeddable fault #2080 fixed for the pre-push hook; route them through `scripts/embeddable-python.sh` too | Shipped |

**#2081 — dj_transition rAF flake** — The "re-runs the sequence when the attribute value changes" case in `tests/js/dj_transition.test.js` still polls a real rAF; convert to the `controlledRaf`/`flushFrame` stub already used by the sibling case (PR #1839), asserting an ordering invariant with a non-tautological gate-off sibling (#1468).

**#2082 — Makefile PYO3_PYTHON parity** — Mirror the #2080 pre-push-hook fix: the Makefile's cargo-invoking targets (`test-rust`/`bench`/`clippy`/`test-full`) need the embeddable-interpreter resolver too (`scripts/embeddable-python.sh`), or they hit `init_fs_encoding` on a uv-python-build-standalone venv.

## v1.1.0-11 — hygiene drain: test-infra trust + build churn + docs + replay viewer (drain bucket → ships in 1.1.0)

**COMPLETE 6/6 (2026-07-14)** ✅ — #2054 (PR #2076), #2070 (PR #2077), #2053
(PR #2078), #2055 (PR #2079), #2072 (PR #2080), and #1562 (PR #2083) all
merged, main CI green after each. Headlines: **#2053** finally retired the
recurring release-gate ghost — the `test_regroup_tag.py` xdist pollution was
NOT the briefed registry-precedence lead but two test fixtures re-registering
`regroup` (an assign-only tag) into the plain registry that `parser.rs` checks
first; the structural cure (#1646) hardens `reregister_builtins()` to actively
unregister from the wrong registry, so it heals any polluter (existing or
future). **#2072** unmasked the other proven-deterministic "flake": uv's
python-build-standalone cannot be embedded as `PYO3_PYTHON`
(`init_fs_encoding`, baked `sys.prefix='/install'`), fixed with an
`embeddable-python.sh` resolver that shares one detection heuristic with
doctor.sh (#1646). **#1562** (bug-capture iter B replay viewer + Share button)
shipped with an independent worktree-isolated adversarial security review
(#1825): all 5 XSS/gate probes pass empirically and a gate-off (#1468) proved
the Django-autoescape + empty-sandbox iframe is load-bearing, not incidental.
GitHub Actions PR check suites RECOVERED at the start of this drain (they were
dark through v1.1.0-10), so every PR was gated on CI-green-before-merge.
Scope-disciplined follow-ups filed: #2081 (dj_transition real-rAF flake, #1830
class), #2082 (Makefile targets share the same `PYO3_PYTHON` pattern).

Open-issue drain (2026-07-14) sweeping the accumulated side-findings of the
v1.1.0-10 arc plus the long-deferred bug-capture iter B. Theme: restoring
trust in local gates (the two proven-deterministic "flakes"), killing PR-diff
noise, finishing the docs modernization, and shipping the replay surface that
closes the bug-capture share→reproduce loop. Deferred with reasons: #2074
(needs Rust include-caching design; low), #2063 (adapter pilot — own
milestone), #2064 (cross-repo), #2017 (L-sized differ work), #1561
(priority:low; iter C sequences after B).

| Priority | Issue | Summary | Target |
|---|---|---|---|
| **P1** | ~~root-cause the regroup xdist pollution (#2053)~~ ✅ | 9 `test_regroup_tag.py` tests fail under some orderings on dev machines (pass isolated, CI green) — suspected global assign-handler registry clobber; bisect the polluter, isolate, 3-clean-runs gate (#182) | Shipped (PR #2078) |
| **P1** | ~~pre-push cargo hook vs uv-standalone python (#2072)~~ ✅ | `PYO3_PYTHON=<venv>` deterministically breaks embedded-PyO3 test binaries when the venv's base is uv python-build-standalone (`init_fs_encoding`); fix the hook interpreter selection + doctor remedy hint for poisoned release rlibs | Shipped (PR #2080) |
| **P2** | ~~stop committing debug-panel `.gz`/`.br` (#2054)~~ ✅ | compressed siblings churn between contributor toolchains, polluting every JS-touching PR diff; generate at build/release time instead | Shipped (PR #2076) |
| **P2** | ~~reallocate the duplicated S004 check ID (#2070)~~ ✅ | `djust.S004` names two different checks (configuration.py vs security.py) — suppressing one silently suppresses both; reallocate + a check-ID uniqueness canary (#1859) | Shipped (PR #2077) |
| **P2** | ~~modernize hooks.md to `this.values` + reserved names (#2055)~~ ✅ | the guide still teaches `JSON.parse(this.el.dataset.*)` in its flagship examples after typed values obsoleted it; also the reserved-names note + stale `djust.d.ts` header | Shipped (PR #2079) |
| **P2** | ~~bug-capture iter B — read-only replay viewer (#1562)~~ ✅ | DEBUG-gated `/__djust__/replay/<blob>` LiveView decoding iter A's blob: side-by-side state diff, patch list, strict read-only, escape-on-render + sandboxed iframe; share button in the debug panel | Shipped (PR #2083) |

## v1.1.0-10 — brainstorm shortlist drain: silent-failure hardening + DX (drain bucket → ships in 1.1.0)

**COMPLETE 6/6 (2026-07-14)** ✅ — #2057 (PR #2068), #2058 (PR #2071), #2059
(PR #2066), #2060 (PR #2069), #2061 (PR #2065), and #2062 (PRs #2073 + #2075)
all merged, main CI green after each. #2062's story is the drain's headline:
the mandated flip-time full-suite run surfaced a real pre-existing
silent-corruption bug in the loop cache (#2067 — the shared fragment map
lacked per-For-node identity; sibling loops sharing a loop-var name over
equal-content items cross-rendered), live since rc5 for opt-ins. The fix
(body-identity fold, PR #2073, independently reviewed) merged first; the
default-ON re-flip (PR #2075) followed with the full suite green under the
new default. Drain side-findings filed: #2067 (fixed), #2070 (S004 duplicate
check ID), #2072 (uv-standalone python cannot be embedded — the true identity
of the "flaky" pre-push cargo gate), #2074 (include-loop keyspace nuance).
Note: GitHub Actions stopped creating check suites for branch/PR events
mid-drain (main-push runs unaffected) — PRs merged on independent local
validation per the 1.0.7 Actions-unavailable protocol, each confirmed by the
main-push CI run post-merge. The mid-drain toolchain repair (doctor → rustup
→ poisoned-rlib purge) restored the pre-push hook, which passed organically
on the final flip push.

Open-issue drain (2026-07-14) of the top-priority items from
`docs/internal/IMPROVEMENT_BRAINSTORM-2026-07.md` (shortlist items 1–3 and
5–7), filed as #2057–#2062. Theme: converting documented silent-failure
classes into loud errors (vocab validation, script-morph detection, WS-parity
check, WCAG floor) plus two DX/perf wins (make doctor, loop-cache
graduation). Deferred and NOT in this bucket: #2063 (dj-chart adapter pilot —
own milestone), #2064 (surface manifest — cross-repo), plus the pre-existing
#2017/#1561/#1562/#2053/#2054/#2055 backlog.

| Priority | Issue | Summary | Target |
|---|---|---|---|
| **P1** | ~~validate design-system style vocabulary at registration (#2057)~~ ✅ PR #2068 | `card_hover="glow"` compiled + tested green while a silent no-op on its seam (PR #2056 review catch); enforced via `VALID_*` frozensets in `_types.py`; dogfood fixed 10 pre-existing silent-no-op values across built-ins | v1.1.0 |
| **P1** | ~~loud detection of non-executed `<script>` inserted by morph/patch (#2058)~~ ✅ PR #2071 | DEBUG-mode console.error on every insertion path (9 covered, 3 pre-existing gaps found); system-check half investigated + skipped with reasons | v1.1.0 |
| **P1** | ~~system check for HTTP-only mixin overrides on LiveViews (#2059)~~ ✅ PR #2066 | `djust.V013` MRO-walking warning with canonical fix in the hint; demo dogfood zero-warnings | v1.1.0 |
| **P2** | ~~extend the WCAG contrast gate to all built-in presets (#2060)~~ ✅ PR #2069 | all 68 presets gated; 197 documented exemptions (58/68 presets had failures; 57 pairs <3.0 = palette-fix follow-up candidates) with a stale-exemption anti-rot check | v1.1.0 |
| **P2** | ~~`make doctor` dev-environment self-diagnosis (#2061)~~ ✅ PR #2065 | 7 checks with one-line remedies; caught the live rustc/LLVM mismatch on the dev machine during its own build | v1.1.0 |
| **P2** | ~~graduate loop render+parse cache to default-ON (#2062)~~ ✅ PRs #2073 + #2075 | flip-time gate surfaced #2067 (cross-loop fragment corruption, live since rc5); body-identity fold fixed it (independently reviewed), then the flip landed with the full suite green under the new default — reorder of large keyed lists is O(changed) out of the box, flag is now the opt-out kill-switch | v1.1.0 |

## v1.1.0-9 — regroup review follow-ups: template-engine arg-resolution hardening (drain bucket → ships in 1.1.0)

Open-issue drain (2026-07-09) of the two follow-ups filed from the PR #2023
(`{% regroup %}`) code review: unify the three tag-dispatch arg-resolution paths
through one shared helper (#2042, the #1646 parallel-path cure), and the durable
fix for the assign-tag operand-shadowing footgun the regroup mitigation only
warns about (#2041). Both scoped to the Rust template engine's assign-tag arg
path (`crates/djust_templates/src/renderer.rs`); sequenced #2042 → #2041.
Deferred and NOT in this bucket: #2017 (dj-virtual server-side reconcile
enhancement), #1561/#1562 (`priority:low` bug-capture feature tracks).

| Priority | Issue | Summary | Target |
|---|---|---|---|
| **P2** | ~~route CustomTag/AssignTag/BlockCustomTag arg resolution through one shared `value_to_arg_string` (#2042)~~ ✅ | `renderer.rs` has three tag-dispatch arg-resolution branches; only CustomTag + AssignTag (post-#2023) JSON-encode list/object args, while BlockCustomTag (`~:1178-1193`) still collapses them to the opaque `[List]`/`[Object]`. Extract one shared `value_to_arg_string` and route all three through it (#1646 cure) + a BlockCustomTag list-arg test | Shipped (PR #2043) |
| **P1** | ~~pass regroup `by`/`<attr>`/`as` operands unresolved to assign-tag handlers (#2041)~~ ✅ | Rust `resolve_tag_arg` resolves *every* assign-tag arg against the context, so a context key named like the `<attr>` token shadows the per-item lookup → silently wrong grouping; #2023 only added a `logger.warning`. Durable fix: pass the keyword/name operands unresolved | Shipped (PR #2044) |

## v1.1.0-8 — custom-tag arg double-resolution + CI-gate promotion drain (drain bucket → ships in 1.1.0) ✅

**Complete (2026-07-04)** — both issues closed: #2037 (PR #2038), #2034 (PR #2039). 0 follow-ups. Retro: RETRO.md §v1.1.0-8.

Open-issue drain (2026-07-04) of what surfaced after the v1.1.0-7 drain: a
production-found **correctness bug** in the Rust↔Python custom-tag argument
bridge (#2037 — `{% djust_markdown %}` corrupts a per-`{% for %}`/`{% include
... with %}`-scoped dict-field value into a Python-tuple-repr), plus the CI-gate
promotion the v1.1.0-7 retro deferred (#2034 — promote the `python/djust/tests/`
soak step to a blocking gate now that it has run green on a `main` push-CI run,
satisfying the #1534 soak-first precondition). Deferred and NOT in this bucket:
#2017 (large dj-virtual server-side-reconcile enhancement), #1561/#1562
(`priority:low` bug-capture feature tracks).

| Priority | Issue | Summary | Target |
|---|---|---|---|
| **P1** | ~~`{% djust_markdown %}` corrupts a loop/include-scoped dict-field value (#2037)~~ ✅ | Rust resolves a bare-name custom-tag arg (`block.text`) to its **value** string and passes it to Python; `TagHandler._resolve_arg` then re-interprets that already-resolved value as a template token — any value containing `=` is tuple-split (`str((k,v))` = the observed `('...', '...')` repr), any dotted value re-resolved. Root cause reproduced deterministically (no streaming/loop-cache needed). Fix = token-guard `_resolve_arg`'s kwarg-split + dotted-lookup so a non-token (Rust-resolved) value is returned verbatim | Shipped (PR #2038) |
| **P2** | ~~promote `python/djust/tests/` CI soak → blocking gate (#2034)~~ ✅ | the v1.1.0-7 `#2032` soak step (`continue-on-error: true`) ran green on the `main` push-CI run at `72d78601`, satisfying the #1534 soak-first precondition; flip it to a gating step in `test.yml` (into the `test-summary` AND-condition per #1713) + add `python/djust/tests/` to the pre-push hook | Shipped (PR #2039) |

## v1.1.0-7 — post-rc6 live-verify drain (drain bucket → ships in 1.1.0) ✅

**Complete (2026-07-04)** — both issues closed: #2033 (PR #2036), #2032 (PR #2035). Follow-up #2034 filed (promote the CI soak to a blocking gate). Retro: RETRO.md §v1.1.0-7.

Open-issue drain (2026-07-04) of what surfaced after cutting 1.1.0rc6: a
dj-virtual client-state teardown regression found live-verifying the #1988/#1989
fix on rc6 (#2033), plus the CI-coverage gap the v1.1.0-6 drain filed (#2032 —
CI omits `python/djust/tests/`, hiding a RED CWE-915 setattr-chokepoint guard).
Deferred and NOT in this bucket: #2017 (large dj-virtual server-side-reconcile
enhancement, the architectural sibling of #2033), #1561/#1562 (`priority:low`
bug-capture feature tracks).

| Priority | Issue | Summary | Target |
|---|---|---|---|
| **P1** | ~~dj-virtual client state has no attribute-driven teardown (#2033)~~ ✅ | SPA-nav reusing a container across a view-identity change leaves stale `dj-virtual` state in the `WeakMap`; `structureIntact()` never checks the attr is still present and `absorbLooseChildren()` `push()`es cross-view content into one pool → overlapping/garbled rows. Wire `teardownVirtualList()` on attr-loss + stop cross-source accumulation | Shipped (PR #2036) |
| **P2** | ~~CI omits `python/djust/tests/` — hides a RED security-structural test (#2032)~~ ✅ | `.github/workflows/test.yml:165` runs `pytest tests/ python/tests/` (overrides `testpaths`); the `TestSetattrChokepoint` CWE-915 guard is RED on `main` (stale `_SETATTR_WHITELIST` line-pins). Deliberate whitelist update + add the dir to CI (`continue-on-error` first per #1534) | Shipped (PR #2035) |

## v1.1.0-6 — retro-tail + carryover drain (drain bucket → ships in 1.1.0) ✅

**Complete (2026-07-03)** — all 3 issues closed: #1977 (PR #2031), #2020 (PR #2030), #2028 (PR #2029); #2027 closed-without-code. Follow-up #2032 filed (CI omits `python/djust/tests/`). Retro: RETRO.md §v1.1.0-6.

Open-issue drain (2026-07-03) of what remained after the v1.1.0-5 backlog drain:
one **carryover** (#1977, the hard Rust VDOM-differ misroute that self-heals via
`html_recovery` — listed in v1.1.0-5 but not completed) plus two **retro-tail**
tech-debt items surfaced by the v1.1.0-5 and v1.1.0rc5 retros (#2020, #2028).
Deferred and NOT in this bucket: #2017 (large dj-virtual server-side-reconcile
enhancement, deferred per #1079), #1561/#1562 (`priority:low` bug-capture
feature tracks). #2027 was closed-without-code (its in-repo `make release`
pre-flight already shipped; remainder is out-of-repo skill-prompt).

| Priority | Issue | Summary | Target |
|---|---|---|---|
| **P1** | ~~VDOM stale baseline / list-shrink SetText misroute (#1977)~~ ✅ | when a `{% for %}` list shrinks to a differently-shaped subset, `diff_html` emits `SetText` patches whose paths address the wrong (sometimes `#text`) node → 2/220 fail → full recovery-morph round-trip + flicker | Shipped (PR #2031) |
| **P2** | ~~async-work dispatch transport-parity test (#2020)~~ ✅ | the #2016 `sync_to_async`/coroutine drift (async `@background` silently broken on the converged runtime path) had no parity guard; add a structural test (ideally a shared `_dispatch_async_callback` both paths call) | Shipped (PR #2030) |
| **P2** | ~~pin already-tagged CHANGELOG sections (#2028)~~ ✅ | a pre-commit/CI check that every `## [X.Y.Z]` section whose `vX.Y.Z` tag exists is byte-identical to `git show vX.Y.Z:CHANGELOG.md` — catches a re-merge silently rewriting a shipped section | Shipped (PR #2029) |

## v1.1.0-5 — post-ADR-024 open-issue drain (drain bucket → ships in 1.1.0)

Open-issue drain (2026-07-02) of the 19-issue backlog accumulated after the
ADR-024 template-auto-call arc (#1985/#1986). The two `priority:low` bug-capture
feature tracks (#1561 iter-B replay viewer, #1562 iter-C Redis/CLI/PII) are
deliberately NOT in this bucket — deferred feature work, not backlog. Three
issues (#1987, #1994, #1997) sit in the serialization / template-getattr-walk
area hardened in #1986 and are led first while that context is fresh.

Clusters: **serialization/template-walk** (#1987, #1994, #1997) ·
**VDOM/dj-virtual** (#1977, #1988, #1989, #1996) · **forms/broadcast**
(#1990, #1991) · **state** (#1992) · **config/deps** (#1993, #1995) ·
**events/DX** (#1999) · **markdown** (#1998) · **docs/demo**
(#2000, #2001, #2002, #2003, #2004).

| Priority | Issue | Summary | Target |
|---|---|---|---|
| **P1** | ~~VDOM stale baseline after state-restore (#1977)~~ ✅ | stale `last_vdom` after state-restore/reconnect → SetText patches land on `#text` (recovery path) | Shipped (PR #2031) |
| **P1** | ~~field-TYPE serialization exclusion (#1987)~~ ✅ | always-drop `BinaryField` + encrypted-field types on BOTH serialization paths (#1986 follow-up) | Shipped (PR #2007) |
| **P1** | ~~dj-virtual shell/spacer layout contract (#1988)~~ ✅ | flex crushes the spacer; the never-removed shell double-counts `scrollHeight` | Shipped (PR #2018) |
| **P1** | ~~dj-virtual vs server re-renders / stream ops (#1989)~~ ✅ | new/changed items silently leak outside the shell or revert entirely | Shipped |
| **P1** | ~~broadcast textarea-value sweep opt-out (#1991)~~ ✅ | broadcast sweep has no per-field opt-out, overwrites unrelated drafts | Shipped (PR #2019) |
| **P1** | ~~DJUST_CONFIG vs LIVEVIEW_CONFIG ignored (#1993)~~ ✅ | `max_message_size`/`rate_limit` silently ignored in `DJUST_CONFIG`; default upload chunk exceeds default frame limit by 21 bytes | Shipped (PR #2010) |
| **P1** | ~~private-attr model → dict after round-trip (#1994)~~ ✅ | a private attr holding a model comes back as a plain dict after the HTTP POST fallback round-trip | Shipped (PR #2012) |
| **P1** | ~~redis extra permits redis-py 8.x (#1995)~~ ✅ | djust's `redis` extra allows redis-py 8.x, which crashes the canonical `channels_redis` production setup | Shipped (PR #2006) |
| **P1** | ~~dj-window/document bind on later patch (#1996)~~ ✅ | `dj-window-*`/`dj-document-*` never bind on content that appears via a later patch | Shipped (PR #2015) |
| **P1** | ~~Context::resolve dict/list intermediate (#1997)~~ ✅ | the lazy getattr walk can't step into a dict/list intermediate → nested JSONField access renders silently empty | Shipped (PR #2005) |
| **P1** | ~~split_provisional code-fence misclassify (#1998)~~ ✅ | `split_provisional` misclassifies a closing code-fence line as an unterminated inline-code span | Shipped (PR #2009) |
| **P1** | ~~dj-input.debounce-N fails to bind (#1999)~~ ✅ | modifier-suffix syntax works for `dj-model` but `dj-input.debounce-N` silently fails to bind | Shipped (PR #2013) |
| **P2** | ~~force-clear focused form field (#1990)~~ ✅ | no way for a handler to force-clear a focused field — `skipValue` has no "server value changed" override | Shipped (PR #2019) |
| **P2** | ~~set_changed_keys zero-arg form (#1992)~~ ✅ | `set_changed_keys()` doesn't cover the "handler only mutated the DB, no `self.attr` changed" case — needs a zero-arg form | Shipped (PR #2008) |
| **P2** | ~~PresenceMixin docstring shape (#2000)~~ ✅ | module docstring shows a flattened presence-record shape that matches no backend | Shipped (PR #2011) |
| **P2** | ~~@background interrupt + cancel_async (#2001)~~ ✅ | sync `@background` can't be interrupted mid-run; `cancel_async` silently no-ops on a task-name mismatch (confirmed in the shipped demo) | Shipped (PR #2016) |
| **P2** | ~~streaming-markdown demo claims (#2002)~~ ✅ | demo comment claims progressive mutate-and-return streams (it doesn't); `stream_to()` without `html=` can duplicate content | Shipped (PR #2016) |
| **P2** | ~~session tenant WS-persistence docs (#2003)~~ ✅ | `session` tenant resolver's WS persistence semantics undocumented; no `set_tenant()` helper | Shipped (PR #2014) |
| **P2** | ~~djust_markdown + dj-transition-group docs (#2004)~~ ✅ | djust_markdown's TEMPLATES backend requirement + dj-transition-group's CSS-authoring requirement not documented where readers copy from | Shipped (PR #2011) |

**#1977 — VDOM stale baseline after state-restore.** After state-restore/reconnect the `last_vdom` baseline is stale, so a subsequent SetText patch is keyed against the wrong tree and lands on a `#text` node (recovery path). See memory `project_1977_list_shrink_settext`.

**#1987 — field-TYPE serialization exclusion.** Follow-up to #1986: the sidecar/eager serialization floor is name/method-based; add TYPE-based exclusion (always-drop `BinaryField`, encrypted-field types) on both the eager (`DjangoJSONEncoder`) and sidecar (`_SidecarModelProxy`) paths.

**#1988 / #1989 — dj-virtual.** The virtual-scroll shell/spacer has no layout contract (flex crushes the spacer; the shell, never taken out of flow, double-counts `scrollHeight`), and has no integration path with normal server-driven re-renders or its own stream ops (items leak outside the shell or revert).

**#1990 / #1991 — forms/broadcast.** No handler-side force-clear of a focused field (`skipValue` lacks a "server changed" override), and the broadcast textarea-value sweep overwrites unrelated in-progress drafts with no per-field opt-out.

**#1992 — set_changed_keys zero-arg.** Follow-up to #1981/#1982: cover the "handler mutated only the DB, no `self.attr` changed" case with a zero-arg form.

**#1993 — config namespace + upload chunk.** `max_message_size`/`rate_limit`/etc. are silently ignored when set in `DJUST_CONFIG` instead of `LIVEVIEW_CONFIG`, and the default upload chunk exceeds the default frame limit by exactly 21 bytes.

**#1994 — model → dict after round-trip.** A private attr holding a Django model instance comes back as a plain dict after a state round-trip on the HTTP POST fallback path.

**#1995 — redis-py 8.x.** djust's own `redis` extra permits redis-py 8.x, which crashes the canonical `channels_redis` production setup; pin the compatible range.

**#1996 — dj-window/document late bind.** `dj-window-*`/`dj-document-*` handlers never bind on content that appears via a later patch (only initial-render content).

**#1997 — Context::resolve dict/list intermediate.** The lazy getattr walk (`crates/djust_core/src/context.rs`) is getattr-only and can't step into a dict/list intermediate, so nested JSONField access (`{{ obj.data.key }}`) renders silently empty. Directly adjacent to the #1986 sidecar-walk work.

**#1998 — split_provisional code-fence.** `split_provisional` misclassifies a closing code-fence line as an unterminated inline-code span (streaming-markdown).

**#1999 — dj-input.debounce-N.** The modifier-suffix syntax binds for `dj-model` but `dj-input.debounce-N` silently fails to bind.

**#2000–#2004 — docs/demo.** PresenceMixin docstring shape mismatch (#2000); `@background` interrupt + `cancel_async` mismatch, confirmed in the shipped demo (#2001); streaming-markdown demo comment claims vs behavior (#2002); `session` tenant WS-persistence docs + `set_tenant()` helper (#2003); djust_markdown TEMPLATES backend + dj-transition-group CSS-authoring doc gaps (#2004).

## v1.1.0-4 — post-rc2 bug + tech-debt drain (drain bucket → ships in 1.1.0)

Open-issue drain (2026-06-25) of the follow-ups surfaced during the ADR-022
convergence + ADR-023 type-enforcement arcs. The two priority:low bug-capture
feature tracks (#1561 iter-B replay viewer, #1562 iter-C Redis/CLI/PII) are
deliberately NOT in this bucket — they are deferred feature work, not backlog.

| Priority | Issue | Summary | Target |
|---|---|---|---|
| **P1** | ~~ComponentMixin.update_component AttributeError (#1947)~~ ✅ | calls `.update()` on a `LiveComponent` (no such method) → AttributeError on that path; route to the right method or guard | Shipped (PR #1964) |
| **P1** | ~~TutorialMixin setter mis-init (#1952)~~ ✅ | `tutorial_total_steps` setter initializes `_tutorial_active_*`/`_skip_signal`/`_cancel_signal` that belong in `__init__` → AttributeError if read before the setter runs | Shipped (PR #1962) |
| **P1** | ~~`_run_async_work` stale captured view (#1940)~~ ✅ | a detached `ensure_future` task captures `view = self.view_instance` then awaits; disconnect/re-mount can reassign it mid-await → stale-view write (#245/#1198 class); cancel-on-teardown or re-validate after await | Shipped (PR #1963) |
| **P2** | ~~browser-smoke cold-cache flake (#1943)~~ ✅ | the blocking browser-smoke gate's fixed 30s `page.goto` times out when the Rust `djust_components` crate compiles cold → demo server not ready; replace with a server-readiness poll | Shipped (PR #1961) |
| **P2** | ~~worktree pre-push core.bare leak (#1938)~~ ✅ | the worktree pre-push hook (full suite) leaks `core.bare=true` into the SHARED `.git/config`, corrupting the main checkout; find the leaking test/build + scope or guard it | Shipped (PR #1965) |

**#1947 — ComponentMixin.update_component AttributeError.** Surfaced by the ADR-023 M4c mixins typing (mypy `[attr-defined]`). `update_component` does `component.update(**props)` after `isinstance(component, LiveComponent)`, but `LiveComponent` has no `update()` at runtime.

**#1952 — TutorialMixin setter mis-init.** Surfaced by ADR-023 M4d. Four `_tutorial_active_*` attrs are initialized in the `tutorial_total_steps` setter rather than `__init__`, so a view that never invokes the setter (or reads them first) hits AttributeError / stale state.

**#1940 — `_run_async_work` capture race.** Surfaced by the ADR-022 M3 review. Same TOCTOU class as #245/#1198, but pre-existing (both the old live-read and the new capture are buggy under the untested disconnect-mid-async-work race).

**#1943 — browser-smoke cold-cache flake.** A `--no-verify`-class CI reliability bug: the blocking gate (#1869) intermittently red-bars unrelated PRs on a cold Rust cache.

**#1938 — worktree pre-push core.bare leak.** Recurred during the type-ratchet (recovered ~6×); mitigated by `--no-verify` worktree pushes, but the leak source (a test/build setting `git config core.bare` from a worktree) is unpinned and dangerous (corrupts the primary working tree).

## v1.0.0 — Release Readiness (rc1 cut 2026-05-17)

> Scoped 2026-05-17 by a `/pipeline-strategy` deep session — see `docs/strategy-sessions/2026-05-17-v1.0.0-readiness.md`.

*Goal:* Promote djust from the v0.9.x bake (7 stable releases of audit-driven hardening since the v0.9.0 "feature wave before 1.0 testing") to a 1.0 SemVer stability commitment. The strategy session compared three paths and chose **Path 3 — Accessibility-in, Dead-View-out**: ship the correctness/stability gate plus framework-wide Accessibility; defer Dead View / Progressive Enhancement to post-1.0 as an additive capability that does not break the 1.0 API contract.

**Scope** (~3 weeks, 6 work units):

| # | Work unit | Theme | Priority | Effort |
|---|---|---|---|---|
| 1 | Fix Rust template `is None` / `is not None` operator bug (#1483) | Correctness gate | P0 | S |
| 2 | 1.0 API-stability + deprecation policy | Stability gate | P0 | M |
| 3 | Pre-1.0 security sweep (`djust_audit` + CodeQL + dependency ceilings) | Stability gate | P1 | S–M |
| 4 | Framework-wide Accessibility (ARIA/WCAG) — finish the PARTIAL theming-only state | 1.0 feature | P1 | L |
| 5 | ADR status reconciliation (008/013/014/016/017 → Accepted; AI arc → post-1.0) | Polish | P2 | S |
| 6 | 1.0 documentation pass (Getting Started, upgrade guide, CHANGELOG release narrative) | Polish | P1 | M |

**Sequencing:** #1483 first (pre-req correctness bug, smallest, design-novel). API-stability policy second — it is foundational and gates what the docs pass (unit 6) documents. Security sweep (3) and Accessibility (4) run in parallel after. ADR reconciliation (5) + docs (6) ship last, once the API-stability policy is settled.

**Deferred to post-1.0** (recorded so future strategy sessions don't re-litigate):
- **Dead View / Progressive Enhancement** — additive; does not break the 1.0 API contract. Re-scoped from `v1.0.0` to `post-1.0` in the Priority Matrix.
- **Free-threaded-safe declaration (#1432)**, **sticky-child WS-reconnect persistence (#1471)** — borderline; revisit for v1.0.x / v1.1.
- **AI / server-driven arc** (ADR-002 phases 4–5, ADR-003/004/005/006) — already roadmap-committed post-1.0.

**Acceptance for v1.0.0:**
- [ ] #1483 fixed with a regression test (Rust + Python template-engine parity).
- [ ] API-stability + deprecation policy published; public surface audited for experimental/provisional markers.
- [ ] Pre-1.0 security sweep clean.
- [ ] Accessibility: framework-wide ARIA/WCAG markup pass + system check(s); theming color-contrast validation already shipped.
- [ ] ADRs 008/013/014/016/017 marked Accepted; AI arc explicitly marked post-1.0.
- [ ] 1.0 docs complete (Getting Started, upgrade guide, CHANGELOG release narrative).
- [ ] Then: cut `v1.0.0rc1` via `/djust-release`.

**Pipeline runner notes:**
- `/pipeline-run --milestone v1.0.0` picks the next unit by priority + dependency order.
- Drain buckets toward this release use the `v1.0.0-N` naming (see convention above).
- First task: **#1483** — bugfix pipeline.

**Status (2026-05-17):** All 6 units shipped (PRs #1486, #1488, #1490, #1491, #1492, #1494); milestone retro written (RETRO.md §v1.0.0); `v1.0.0rc1` cut via `/djust-release`. Post-rc1 cleanup is the `v1.0.0rc2` milestone below.

## Shipped: v1.0.0rc2 — Post-rc1 retro drain (rc2 cut 2026-05-18)

> Created 2026-05-17 by `/pipeline-drain` — drains the v1.0.0 retrospective
> action items (#1498–#1502, Action Tracker #257–#261) plus the four
> Action-#1079 follow-up issues filed during the milestone (#1493, #1495,
> #1496, #1497) into a post-rc1 cleanup bucket. Completion → `/djust-release`
> cuts `v1.0.0rc2`.

*Goal:* Clear the v1.0.0 retro Action Tracker and the deferred long-tail so
v1.0.0 final ships with the process canon tightened. All items are P2
tech-debt; none are release-blocking for rc2, but landing them before final
keeps the 1.0 docs/canon honest.

| Priority | Issue | Summary |
|---|---|---|
| **P1** | #1802 | fix: embedded sticky-child (`{% live_render sticky=True %}`) events return `noop` — handler runs but no patch is sent, so sticky widgets are render-only/non-interactive |
| **P2** | #1803 | DX/check: a sticky-child template with its OWN `dj-view` creates a nested/duplicate view binding (events silently don't bind) — add a system check, only warned in an example comment today |
| **P2** | #1805 | tech-debt: `get_template_dirs` uses `.exists()` while `DjustTemplateBackend._get_template_dirs` uses `.is_dir()` for the app templates dir |
| **P1** | #1801 | fix: `{% extends %}` pages render WITHOUT the base `<head>` on initial HTTP GET — served as dj-root fragment only (silent-catch sets `_full_template=None`) |
| **P1** | #1785 | fix(websocket): WS recovery forces full page reload — DJE-053 `html_update` path omits `_arm_recovery` (VERIFIED; breaks djust.org /insights/ on 1.0.4) |
| **P1** | #1784 | fix: embedded `{% live_render %}` 500s on initial HTTP render — sticky-view pages cannot be served |
| **P1** | #1787 | fix: `djust new` scaffold does not boot (asgi misuses `live_session`; scaffold trips its own system checks) |
| **P2** | #1786 | fix(serialization): context-processor outputs + request leak into persisted LiveView state |
| **P2** | #1788 | fix(websocket): consumer-owned monotonic VDOM send-version (follow-up to #1785) |
| **P2** | #1493 | docs(adr): update stale `Target version` lines in the 10 reconciled ADRs |
| **P2** | #1495 | Fix 2 low-severity CodeQL note alerts (`TARBALL_EXCLUDES` unused, `py/empty-except`) |
| **P2** | #1496 | Accessibility long-tail — P2/P3 component ARIA, keyboard JS, Y003+ checks |
| **P2** | #1497 | README / `docs/roadmap.md` doc-rot reconciliation |
| **P2** | #1498 | Release procedure must refresh + verify lockfile self-entries (closes #1487) |
| **P2** | #1499 | Left-shift deprecation-migration stacklevel test to Stage 5 implementer |
| **P2** | #1500 | Doc-snippet smoke test + mechanically-derivable doc-claim assertions |
| **P2** | #1501 | Close the ADR-status drift loop — flip `Status` to Accepted when a feature ships |
| **P2** | #1502 | Stage 4 plan-template — describe ARIA/dependency intent, not specific values |

**Detail:**

**#1493 — docs(adr): stale Target version lines.** PR #1492 reconciled the
`Status:` line of 10 ADRs against shipped reality; the `Target version:`
lines remain stale (e.g. ADR-008 reads "v0.7.0 candidate" but shipped in
v0.5.1). Update or remove the `Target version:` line so header metadata
matches the reconciled `Status:`. Kept out of #1492 per Action #1079.

**#1495 — 2 low-severity CodeQL note alerts.** Deferred from the unit-3
security sweep (PR #1490) as code-quality, not vulnerabilities. CodeQL #2330
(`py/unused-global-variable`): `TARBALL_EXCLUDES` in `deploy_cli.py:46` is
orphaned while `_create_tarball` hardcodes two drifted inline lists — wire it
in + add a regression test. CodeQL #2334 (`py/empty-except`): `checks.py:3057`
is cosmetic — add an explanatory comment.

**#1496 — accessibility long-tail.** Deferred from unit 4 (PR #1491) per
Action #1079. The unit shipped the `Y` check foundation (Y001/Y002) + ARIA
for 8 P0/P1 components. Long tail: P2/P3 component ARIA, keyboard-interaction
client JS (focus trap, Esc-to-close, roving tabindex), Y003+ checks,
decorative-icon `aria-hidden` sweep, and `djust_audit` a11y reporting.

**#1497 — README/roadmap doc-rot reconciliation.** Deferred from unit 6
(PR #1494) per Action #1079 — the docs pass fixed the P0 (`as_live_view()`)
+ critical stale claims. Remaining: full `README.md` Roadmap-section checklist
reconciliation and a `docs/roadmap.md` currency sweep (distinct from the
audited `ROADMAP.md`). Lower-priority; not release-blocking.

**#1498 — release procedure lockfile verification.** Two lockfiles showed the
same staleness class during v1.0.0: `Cargo.lock` workspace versions stale vs
`Cargo.toml` (#1487) and `uv.lock`'s `djust` self-entry stale vs
`pyproject.toml`. A release cut bumps the manifest but not the lockfile
self-entry. Fix: `djust-release` / `RELEASING.md` must refresh + verify all
lockfile self-entries on version bump. Closes #1487.

**#1499 — left-shift deprecation-stacklevel test.** PR #1488 Stage 7 caught 2
real `stacklevel` bugs the 14 implementer tests missed — they asserted the
warning's message + category but never *where it points*. The Stage 5
implementer prompt (out-of-repo) and `docs/PULL_REQUEST_CHECKLIST.md`
(in-repo) should require, for every `warn_deprecated`/`warnings.warn` site
touched, a probe-verified test that the emitted warning's `filename` resolves
to the caller's module.

**#1500 — doc-snippet smoke test.** PR #1494 caught a P0 README bug
(`CounterView.as_live_view()` never existed) plus stale claims. Fix: a
doc-snippet smoke test that extracts fenced Python blocks from
`README.md`/`QUICKSTART.md` and import/AST-checks them; make
mechanically-derivable claims self-checking (min-Django-version vs
`pyproject.toml`, JS-size vs measured bundle); lint doc examples against
djust's own security/style rules.

**#1501 — close the ADR-status drift loop.** PR #1492 reconciled 10 ADRs
stale at `Status: Proposed` because nothing in the feature pipeline flips an
ADR's status when its feature ships. Fix: add an ADR-status prompt to the
Documentation stage / `djust-release`, plus a `djust_check`-style audit
cross-referencing `docs/adr/*.md` `Status:`/`Target version:` against git
history + ROADMAP, runnable in CI.

**#1502 — Stage 4 plan-template intent-not-values.** Two v1.0.0 units hit
Stage-4 plan over-specification: PR #1491's plan pinned `role="button"` on a
sortable `<th>` (impl correctly diverged); PR #1490's plan mislabeled
constrained deps as "transitive, unpinned". Fix the `.pipeline-templates/`
plan-template rules: describe ARIA *intent* not specific `role` values, and
record constrained-vs-unpinned per target by grepping constraint tables.

**Deferred (not drained into rc2):**
- **#1489** — re-export `optimistic`/`cache`/`client_state`/`background` from
  top-level `djust.__all__` — explicitly tagged **v1.1** in the issue;
  additive API surface, revisit post-1.0.
- **#1487** — Cargo.lock staleness — currently resolved (all crates at
  `1.0.0-rc.1` after the rc1 cut); recurrence prevention tracked by #1498.

**Pipeline runner notes:**
- `/pipeline-run --milestone v1.0.0rc2 --all --group` processes the bucket;
  items cluster as ADR-hygiene (#1493+#1501), docs (#1497+#1500), process
  canon (#1498+#1499+#1502), and code fixes (#1495, #1496 solo — L-effort).

**Status (2026-05-18):** All 9 issues drained across 5 PRs (#1504, #1506, #1508, #1510, #1512); milestone retro written (RETRO.md §v1.0.0rc2, Action Tracker rows #257–#270); `v1.0.0rc2` cut via `/djust-release`. Post-rc2 backlog is the `v1.0.0rc3` milestone below.

## Shipped: v1.0.0rc3 — rc2-retro backlog drain (rc3 cut 2026-05-18)

> Created 2026-05-18 by `/pipeline-drain` — drains the in-repo backlog
> remaining after the v1.0.0rc2 retro: the 6 follow-up issues filed during
> the rc2 drain + rc2 retro that are genuinely fixable in this repo.
> Completion → `/djust-release` cuts `v1.0.0rc3`.

*Goal:* Clear the in-repo rc2-retro backlog before v1.0.0 final — finish the
audit-tooling family (#1509, #1515), close the regex-hardening cluster
(#1514, #1517), and land the remaining code/a11y follow-ups (#1505, #1513).
All P2 tech-debt; none release-blocking for rc3.

| Priority | Issue | Summary |
|---|---|---|
| **P2** | #1505 | `_create_tarball` exclude matching over-excludes legitimate paths (substring containment) |
| **P2** | #1509 | Doc-example security/style lint — part (c) of #1500 |
| **P2** | #1513 | Accessibility long-tail remainder — P2/P3 component ARIA, keyboard JS, `djust_audit` a11y |
| **P2** | #1514 | `_IMG_HAS_ALT_RE` (Y002) false-matches `data-alt` — apply the `(?<![\w-])` anchor |
| **P2** | #1515 | Codify the `scripts/check-*.py` audit-shape as a scaffold/template |
| **P2** | #1517 | Meta-check for `\b` word-boundary anchors in attribute-matching regexes |

**Detail:**

**#1505 — `_create_tarball` substring over-match.** PR #1504 wired
`TARBALL_EXCLUDES` into `_create_tarball` (`python/djust/deploy_cli.py`);
both the dir and file filters match exclude patterns via substring
containment (`pattern in path`). Substring matching over-excludes — `venv`
matches `venvironment.py`, `dist` matches `distance.py`, etc. Pre-existing,
not worsened by #1504. Fix: basename/path-segment-anchored or `fnmatch`-based
matching + regression tests.

**#1509 — doc-example security/style lint (part c of #1500).** PR #1508
shipped parts (a)+(b) of the doc-snippet smoke test. Part (c) — a custom AST
walker that re-encodes djust's auto-reject triggers (`print(f"...")`,
`mark_safe(f"...")`, bare `except: pass`, f-string logging) and applies them
to fenced doc snippets — was deferred (ruff does not flag these by default).
Needs an allowlist mechanism for deliberately-shown anti-pattern snippets.

**#1513 — accessibility long-tail remainder.** PR #1512 shipped slice 1 of
#1496 (Y003/Y004 checks). The remaining 3 sub-areas: P2/P3 component ARIA +
decorative-icon `aria-hidden` sweep; keyboard-interaction client JS (focus
trap, Esc-to-close, roving tabindex); `djust_audit` a11y reporting. Plus 3
genuine Y003 defects in demo templates. **L-effort — Planning must scope a
single-PR slice (as #1496/PR #1512 did) and file follow-ups for the rest.**

**#1514 — `_IMG_HAS_ALT_RE` data-alt false-match.** The Y002 regex
(`_IMG_HAS_ALT_RE`, from PR #1491) uses a `\b` anchor that false-matches
`data-alt` — the same weakness PR #1512 fixed for Y003/Y004's regexes.
Apply the `(?<![\w-])` anchor + a regression test. Tiny, contained.

**#1515 — audit-shape scaffold.** The v1.0.0rc2 drain added 3 sibling
`scripts/check-*.py` audits with a now-stable shape (pure stdlib, no network,
`make`+CI+pre-commit wiring, a `tests/test_check_*.py` with gate-off + dogfood
tests). Codify the shape as a documented mini-template or a `make new-audit`
scaffold so the next audit is fill-in-the-blank.

**#1517 — `\b`-anchor meta-check.** The `\b`/`data-*` regex false-match has
appeared 3× in `checks.py` (Y002 latent, Y003, Y004). Add a meta-check (a
test or lint) that greps check modules for `\b` anchors adjacent to attribute
names and flags them — `(?<![\w-])` is the correct anchor.

**Excluded from this drain (not in-repo-processable now):**
- **OUT-OF-REPO skill work** — #1375, #1384, #1387, #1507, #1511, #1516 —
  changes to the `pipeline-run` / `djust-release` skill prompts (`.claude/`
  is gitignored repo-wide; `~/.claude/skills/` is the user's private dir).
  Tracked in RETRO.md Action Tracker; not drainable by an in-repo pipeline.
- **Deferred / blocked** — #1432 (free-threaded-safe declaration — revisit
  v1.0.x/v1.1), #1434 (native async ORM — blocked on psycopg3 landing),
  #1471 (sticky-child WS persistence — v0.10.0+), #1489 (top-level
  re-exports — explicitly v1.1).
- **Skill-coupled** — #1376 (pipeline-template stage-name reconciliation)
  depends on the out-of-repo skill canon being settled first.

**Pipeline runner notes:**
- `/pipeline-run --milestone v1.0.0rc3 --all --group` — items cluster as
  regex-hardening (#1514 + #1517), audit-tooling (#1509 + #1515), and
  code/a11y fixes (#1505 solo small; #1513 solo L-effort — scope at Planning).

**Status (2026-05-18):** All 6 issues drained across 4 PRs (#1518, #1519,
#1520, #1521); milestone retro written (RETRO.md §v1.0.0rc3, Action Tracker
rows #271–#274); `v1.0.0rc3` cut via `/djust-release`. The 7 OUT-OF-REPO
skill items (#1375, #1376, #1384, #1387, #1507, #1511, #1516, #1524) were
resolved upstream in `pipeline-skills` and their Action Tracker rows closed.
Post-rc3 work is the `v1.0.0rc4` milestone below.

## Next: v1.0.0rc4 — Sticky-child state persistence + final pre-1.0 cleanup

> Created 2026-05-18, scope-extended 2026-05-18. **Phase 1** pulled #1471
> (sticky-child `LiveView` WS-reconnect state persistence) into the 1.0 line —
> a correctness property the 1.0 stability commitment should include, design
> locked by [ADR-018](docs/adr/018-sticky-child-state-persistence.md).
> **Phase 2** folds the remaining tracked post-rc3 issues (#1432, #1489,
> #1522, #1523) into rc4 rather than deferring them to v1.1.0, so v1.0.0 final
> ships with the post-1.0 follow-up backlog drained. #1434 (native async ORM)
> is the sole exception — hard-blocked on psycopg3 and kept in v1.1.0.
> Completion → `/djust-release` cuts `v1.0.0rc4`.

*Goal:* Close the #1471 gap — sticky children embedded with `{% live_render %}`
do not persist their event-driven state across a WS reconnect (or on the HTTP
path). Implement ADR-018's three iterations, then cut rc4 as the soak vehicle
before v1.0.0 final.

### Phase 1 — sticky-child state persistence (ADR-018) — ✅ SHIPPED

| Priority | Item | Summary |
|---|---|---|
| ~~**P1**~~ | ~~#1471 — ADR-018 iter 18a~~ ✅ PR #1526 | SAVE side + stable-`sticky_id` key scheme; generalize the WS save-block gate + HTTP save; sticky-id GC index |
| ~~**P1**~~ | ~~#1471 — ADR-018 iter 18b~~ ✅ PR #1527 | LOAD side — tag-driven restore at `{% live_render %}` render time, in lieu of the child's `mount()` state-init |
| ~~**P1**~~ | ~~#1471 — ADR-018 iter 18c~~ ✅ PR #1528 | Opt-in enforcement (child + parent `enable_state_snapshot`), `djust check`, guide docs |

**Detail:** see [ADR-018](docs/adr/018-sticky-child-state-persistence.md) —
persist keyed on the stable `sticky_id` (not the volatile `_view_id`); restore
tag-driven (mirroring ADR-014's precedent); the sticky-id index is a GC ledger,
not the restore driver; child persistence requires both child and parent
`enable_state_snapshot`.

**Sequencing:** 18a → 18b → 18c as ordered PRs. 18a is the foundation — 18b's
restore must not start until 18a is merged and its regression suite is green
(split-foundation, Action #1122). The inter-release soak collapses into the
rc4 cycle; rc4 itself soaks before v1.0.0 final.

**Pipeline runner notes:**
- `/pipeline-drain --milestone v1.0.0rc4` — process the 3 iterations as
  ordered PRs, NOT `--group` (the foundation gate forbids 18a + 18b in one PR).

**Status (2026-05-18):** All 3 ADR-018 iterations drained as ordered PRs —
#1526 (18a SAVE, `88cb3a98`), #1527 (18b LOAD, `b644717c`), #1528 (18c
enforcement + guide, `4bee6a58`) — all merged, all 14 pipeline stages + all
CI green, 0 🔴 across the milestone. #1471 closed by #1528. Pending:
`/pipeline-retro --milestone v1.0.0rc4` (milestone retrospective) and
`/djust-release 1.0.0rc4` (which also flips ADR-018 `Proposed → Accepted`).

### Phase 2 — VDOM diff fix + final pre-1.0 cleanup (#1529, #1531, #1538, #1432, #1489, #1522, #1523, #1533, #1534)

> Added 2026-05-18; #1529 added 2026-05-19. The four remaining tracked
> post-rc3 issues plus #1529 (a VDOM diff correctness bug found post-rc3),
> pulled into rc4 so v1.0.0 final ships with the post-1.0 backlog drained and
> no known core-diff bug. #1434 (native async ORM) is **not** included — it is
> hard-blocked on psycopg3 landing async support and cannot be closed until
> that dependency ships; it stays in the `v1.1.0` milestone below.

*Goal:* Drain every closeable post-rc3 follow-up into rc4 — including the
#1529 diff bug — so v1.0.0 final ships with no known correctness regression
and its only remaining open issue is the one genuinely blocked upstream.

| Priority | Issue | Summary |
|---|---|---|
| ~~**P0**~~ | ~~#1529~~ ✅ PR #1530 | bug — VDOM incremental diff mis-paths `SetText` patches when 2+ `{{ }}` text values change in one update |
| ~~**P2**~~ | ~~#1522~~ ✅ PR #1532 | a11y phase 2 — keyboard-interaction client JS (focus trap, Esc-to-close, roving tabindex) |
| ~~**P2**~~ | ~~#1523~~ ✅ PR #1532 | a11y phase 2 — surface accessibility findings in `djust_audit` |
| ~~**P2**~~ | ~~#1432~~ ✅ PR #1535 | Declare `djust._rust` free-threaded-safe so 3.13t/3.14t users keep no-GIL |
| ~~**P3**~~ | ~~#1489~~ ✅ PR #1536 | Re-export optimistic/cache/client_state/background from top-level `djust.__all__` |
| ~~**P1**~~ | ~~#1531~~ ✅ PR #1537 | bug — `ThemeMixin._setup_theme_context()` renders `theme_head.html` with incomplete context (drops `components.css` link, emits invalid anti-FOUC JS) |
| ~~**P2**~~ | ~~#1533~~ ✅ PR #1539 | tech-debt — dropdown nested inside a `role="dialog"` gets no arrow/Esc keyboard routing (follow-up to #1522) |
| ~~**P2**~~ | ~~#1534~~ ✅ PR #1540 | tech-debt — free-threaded hardening: dead-code removal, `frozen` pyclasses, `RwLock` registries, `python3.14t` CI leg (follow-up to #1432) |
| ~~**P1**~~ | ~~#1538~~ ✅ PR #1542 | bug — `VNode` msgpack round-trip fails when `djust_id` is `None` (`skip_serializing_if` without `serde(default)`); breaks `InMemoryStateBackend` reconnect continuity |

**Detail:**

**#1529 — VDOM diff mis-paths `SetText` patches.** When 2+ dynamic `{{ }}`
text values change in a single update, `render_with_diff()` emits `SetText`
patches that all carry the *first* changed node's path — so a page updates
only its first dynamic value and later ones are mis-pathed onto it. The full
`render()` path is correct; the defect is in the incremental diff. Confirmed
on 1.0.0rc3 / current `main` with a self-contained reproducer, and observed
live over a real WebSocket. Release-blocking correctness bug — drains first
as a bugfix pipeline ahead of the four cleanup issues.

**Accessibility phase 2 (#1522 + #1523).** PR #1521 shipped slice 1 of the
#1513 a11y long-tail (P2/P3 component ARIA + decorative-icon sweep) and
deferred the two highest-complexity sub-areas. #1522 is a CSP-strict
client-JS module (focus trap, Esc-to-close, roving tabindex) — it carries
JSDOM-test + client-size-budget constraints and deserves a coherent design
slice. #1523 adds accessibility findings to the `djust_audit` management
command. Cluster both into one drain group.

**#1432 — free-threaded-safe `djust._rust`.** Importing `djust._rust` into a
free-threaded CPython (`python3.13t`/`3.14t`) currently auto-re-enables the
GIL with a `RuntimeWarning`, silently downgrading no-GIL users. Declare the
PyO3 module free-threaded-safe (`gil_used = false` or equivalent) once the
Rust code is confirmed thread-safe. Small, contained Rust-side change.

**#1489 — top-level re-exports.** Re-export `optimistic` / `cache` /
`client_state` / `background` from the top-level `djust.__all__` for import
ergonomics (~15-line change). Lands in rc4 so the 1.0 public-API surface is
final at GA rather than growing in the first minor.

**Pipeline runner notes:**
- `/pipeline-drain --milestone v1.0.0rc4 --group` — Phase 1's three ADR-018
  iterations are already merged; the drain picks up the five Phase-2 issues.
  #1529 is a standalone bugfix pipeline and drains first (P0). #1522 + #1523
  cluster as the a11y-phase-2 group; #1432 and #1489 are solo small PRs.

**Status (2026-05-19):** **v1.0.0rc4 drain COMPLETE.** Phase 1 — 3 ADR-018
iterations (#1526/#1527/#1528). Phase 2 — 8 PRs merged closing 9 issues:
#1530 (#1529 VDOM diff fix), #1532 (#1522 + #1523 a11y phase 2), #1535 (#1432
free-threaded-safe), #1536 (#1489 top-level re-exports), #1537 (#1531
`ThemeMixin` theme-head context bug), #1539 (#1533 dropdown-in-dialog keyboard
routing), #1540 (#1534 free-threaded hardening), #1542 (#1538 `VNode` msgpack
round-trip). All 14 pipeline stages + all CI green per PR. Three correctness
bugs (#1529, #1531, #1538) surfaced mid-drain from real downstream usage and
were folded in. Follow-ups filed during the drain: #1541 (sibling serde
asymmetry in `actors/messages.rs`). The only remaining open issue is #1434
(native async ORM), correctly parked in v1.1.0 behind the psycopg3
free-threaded-ecosystem gate. Next: `/pipeline-retro --milestone v1.0.0rc4`
and `/djust-release 1.0.0rc4` (which also flips ADR-018 `Proposed → Accepted`).

## Next: v1.0.0rc5 — #1434 native-async-ORM audit

> Created 2026-05-19. #1434 (native async ORM) was the last open issue parked
> in v1.1.0. Its stated blocker — #1433, the psycopg2-without-psycopg3 system
> check — is now closed, and djust requires `psycopg[binary]>=3.1,<4`, so the
> work is unblocked. Rather than commit to a multi-PR migration on the issue's
> ~150-site estimate, rc5 runs the audit + benchmark the issue itself calls
> for, to decide whether the migration is worth doing.

*Goal:* Classify every `sync_to_async` call site in framework code, measure
the per-crossing overhead, and answer #1434's own <5% acceptance gate.

| Priority | Issue | Summary |
|---|---|---|
| **P2** | #1434 | Audit + benchmark the `sync_to_async` → native-async-ORM migration surface |

**Detail:** see [docs/audits/async-orm-2026-05.md](docs/audits/async-orm-2026-05.md).
The audit found #1434's premise does not hold: of **126** `sync_to_async`
call sites (not the ~150 the issue's `rg` line-count suggested), **zero** wrap
a literal `Model.objects.X` expression and only **3** are ORM-category at all
— all indirect auth/tenant helpers that fire once per connection at mount,
never per event. The benchmark (`scripts/bench_sync_to_async_overhead.py`)
measures ~60 µs per crossing; the ORM/cache-migratable fraction of per-event
latency is **0%**, well below #1434's 5% deprioritize gate. Recommendation:
close or radically de-scope #1434.

**Status (2026-05-19):** audit + benchmark shipped via PR #1544 (merged,
`70ff4a25`); #1434 closed as `not planned` (audit found no migration
surface). The `v1.0.0rc5` release tag is not yet cut — run
`/djust-release 1.0.0rc5` when ready.

## Next: v1.0.0rc6 — open-issue drain (3 tech-debt follow-ups)

> Created 2026-05-19 by `/pipeline-drain`. Three issues accumulated open
> after the v1.0.0rc4/rc5 work — two filed during the rc4 Phase-2 drain as
> Action-#1079 scope-discipline follow-ups (#1541, #1543) and one filed
> post-rc4 from downstream on-device usage (#1545). All P2 tech-debt; none
> release-blocking, but draining them before v1.0.0 final keeps the post-1.0
> backlog empty.
> Completion → `/djust-release` cuts `v1.0.0rc6`.

*Goal:* Clear the post-rc4/rc5 open-issue backlog — a serde-msgpack sibling
audit, a Rust test-infrastructure gate, and a noisy snapshot-warning fix —
so v1.0.0 final ships with zero open tracked issues.

| Priority | Issue | Summary |
|---|---|---|
| **P2** | #1541 | Audit `actors/messages.rs` for `skip_serializing_if`-without-`default` msgpack asymmetry |
| **P2** | #1543 | Gate `djust_live` `extension-module` feature behind a Cargo flag so the crate is `cargo test`-able |
| **P2** | #1545 | `LiveView.request` triggers a non-serializable-snapshot warning on every mount/event |

**Detail:**

**#1541 — actors/messages.rs serde msgpack asymmetry.** Follow-up from #1538
(`VNode.djust_id` msgpack round-trip fix). `PatchResponse.patches` and
`PatchResponse.html` in `crates/djust_live/src/actors/messages.rs` carry
`#[serde(skip_serializing_if = "Option::is_none")]` without `#[serde(default)]`
— the same positional-array short-read failure class #1538 hit. Determine
whether `PatchResponse` is round-tripped through `rmp_serde`, add
`#[serde(default)]` as cheap insurance regardless, and consider extending the
#1448 wire-protocol snapshot suite with `rmp_serde` coverage for all plain
wire structs.

**#1543 — djust_live cannot be cargo-tested.** `crates/djust_live` carries
the PyO3 `extension-module` feature unconditionally, so `cargo test` fails to
link libpython and `make test` works around it with `--exclude djust_live`.
Gate `extension-module` behind a default-on Cargo feature so
`cargo test -p djust_live --no-default-features` links and runs; verify
`make build` (maturin) is unaffected and update the `make test` Rust path.
Surfaced twice in the rc4 Phase-2 drain (PRs #1530, #1535).

**#1545 — LiveView.request non-serializable snapshot warning.** `self.request`
is assigned as a public attribute after `__init__`, so the state-snapshot
machinery treats the `ASGIRequest` as user state and logs a non-serializable
warning on every mount/event for every LiveView. Fix: assign
`self.request = None` in `LiveView.__init__` before the `_framework_attrs`
snapshot line (`live_view.py:526`) so `request` is captured as framework
state and excluded from the user-state snapshot — matching the
`_framework_attrs` snapshot-order invariant (#1393).

**Pipeline runner notes:**
- `/pipeline-run --milestone v1.0.0rc6 --all` — three independent subsystems
  (Rust serde, Rust test-infra, Python serialization); processed as separate
  PRs, not grouped.
- Completion → `/pipeline-retro --milestone v1.0.0rc6` then
  `/djust-release 1.0.0rc6`.

**Status (2026-05-19):** **v1.0.0rc6 drain COMPLETE.** All 3 issues drained
through their own PRs and merged:
- #1541 → PR #1546 (`fix(actors): remove skip_serializing_if on PatchResponse`)
- #1543 → PR #1547 (`fix(build): gate djust_live extension-module behind a Cargo feature`)
- #1545 → PR #1548 (`fix(live_view): assign request=None in __init__`)

Zero open tracked issues remain. Next: `/pipeline-retro --milestone v1.0.0rc6`
and `/djust-release 1.0.0rc6`.

## Next: v1.1.0 — Code-quality / single-path convergence (HEADLINE) + launch-soak cleanup (parallel)

> **HEADLINE re-scoped 2026-06-23 by `/pipeline-strategy --deep`** (see
> [`docs/strategy-sessions/2026-06-23-v1.1-code-quality.md`](docs/strategy-sessions/2026-06-23-v1.1-code-quality.md)
> + **[ADR-022](docs/adr/022-v1.1-code-quality-single-path-convergence.md)**, Proposed).
> The launch soak (v1.0.0 → v1.0.8) is complete; its data named the headline the
> 2026-05-19 session deferred: **#1646 parallel-path-drift** was the #1 recurring
> failure of the whole v1.0.x arc (21× in RETRO). v1.1's headline is a
> **code-quality / DRY / single-path convergence** arc, executed **quality-first
> (Path B)** — nets + DRY + hygiene + pattern-canon first (low-risk, build the
> safety net), THEN the ViewRuntime dispatch convergence that retires #1646
> structurally. Directional change vs the prior Path-E "defer"; ADR-022 records it.
>
> **Path-B sub-milestones (drained in order):**
> - **v1.1.0-1 — Quality groundwork**: parity-net expansion to all controls; JS DRY
>   (#1360 dedupe `_parseTimeMs`/`_computeTransitionTiming`, #1279 single
>   `isSignificantChild`); sync-async + log-sanitization parity (#1648, #1368);
>   state-backend/serialization footguns (#1356); test/CI hygiene (#1875, #1869,
>   #1152, #1153, #1356).
> - **v1.1.0-2 — Pattern canon + binding inventory**: #1307 (opt-in pattern canon),
>   #1308 (Audit C ph2 bidirectional-binding inventory).
> - **v1.1.0-3 — ViewRuntime convergence (headline)**: migrate WS `handle_mount` +
>   `_handle_event_inner` + SSE onto one `ViewRuntime.dispatch` spine (split-foundation
>   iterations per #1122; mount first, then event); module-organization refactor
>   (`websocket.py`/`live_tags.py`) rides alongside. Gated behind the v1.1.0-1 nets.
>
> **Parallel tracks (unchanged):** the launch-soak cleanup/pre-reqs below (H5 docs
> versioning, etc.) and the LiveView Native track (ADR-019) continue — LVN Iter-I's
> renderer/`ViewRuntime` plumbing *aligns with* the convergence spine.

> _Superseded (direction only)_: Scoped 2026-05-19 by `/pipeline-strategy --deep` (see
> [`docs/strategy-sessions/2026-05-19-v1.1-readiness.md`](docs/strategy-sessions/2026-05-19-v1.1-readiness.md)).
> That session recommended **Path E — Defer to launch soak**: refuse to commit a
> headline 1.1 direction (AI / DX / Platform / Debug) before the 1.0.0 GA launch
> produced real adoption data. The soak is now complete and ADR-022 commits the
> headline; the cleanup/pre-req items it scoped remain valid as the parallel track.

*Goal:* Cut 1.0.0 GA. Run pre-reqs + cleanup PRs in parallel during a ~1-2
week launch soak. Gather launch feedback (r/django + r/python comment
threads, PyPI download patterns, GH issue inflow, downstream consumer
reports). Then re-run `/pipeline-strategy --deep` with real data to pick the
v1.1.x headline direction.

**Post-rc6 bug reports (added 2026-05-20 — downstream consumer surfaced 3 issues against 1.0.0rc4; all FIXED 2026-05-20):**

| Priority | Issue | Summary |
|---|---|---|
| ~~**P0**~~ | ~~#1552~~ | ~~**VDOM diff DOUBLES subtree on `{% if %}/{% elif %}` + `{% include %}` swap**~~ — ✅ **fixed in PR #1555** (dj-id counter collision; root cause: thread-local counter divergence after thread handoff / msgpack roundtrip, unmasked by #1538). PR #1553 pinned the diff-layer invariants and disconfirmed the original diff-layer hypothesis. |
| ~~**P1**~~ | ~~#1550~~ | ~~**VDOM diff fails to insert subtree on `{% if %}` flip**~~ — ✅ **fixed in PR #1555** (same dj-id counter collision as #1552; one fix closes both). |
| ~~**P1**~~ | ~~#1551~~ | ~~**Multi-line `{# ... #}` comment handling — Rust engine vs Django classical disagree**~~ — ✅ **fixed in PR #1554** (new `djust.template.loaders.FilesystemLoader` + `AppDirectoriesLoader` preprocess `{# ... #}` blocks out before Django classical's tokenizer sees them). |

**Cleanup + pre-reqs (ships during soak — any 1.1 path needs these):**

| Priority | Issue | Summary |
|---|---|---|
| **P1** | (new) | **H5** — Docs site versioning (`docs.djust.org/v1.0/`, `docs.djust.org/v1.1/` selectors); load-bearing now that 1.0 GA is cut |
| **P2** | #1456 | **H1** — Extend wire-protocol snapshot suite to remaining ~22 frame shapes (filed during rc6 retro) |
| **P2** | (new) | **D8** — `djust audit` as GitHub Action — run existing audits on PRs, post findings as comments |
| **P2** | (new) | **D10** — Inline benchmarks in dev mode — surface per-render timing in the debug panel (cheap; surfaces existing data) |
| **P2** | (new) | **E1** — First-class DRF / django-ninja interop — pages with both reactive UI and JSON API in one app; mostly docs + integration tests |
| **P3** | (new) | **H2** — `#1545` integration-test follow-up — `RequestFactory`-driven snapshot path (reviewer's deferred Stage 11 question) |
| **P3** | (new) | **H3** — Free-threaded ecosystem follow-up — track psycopg2/orjson/etc readiness; flip `continue-on-error: true` off the `py3.14t` CI leg when their wheels ship |
| **P3** | (new) | **H4** — Archive 14 stale `.pipeline-state/*.json` leftovers (process hygiene; not user-visible) |

**Detail — post-rc6 bug reports:**

**#1552 — VDOM diff DOUBLES subtree on `{% if %}/{% elif %}` + `{% include %}` swap (REGRESSION).** Confirmed regression from 0.9.6rc2 → 1.0.0rc4. When a `{% if/elif %}` block inside a parent container swaps which `{% include %}` is emitted between renders, djust 1.0.0rc4 patches the NEW include's children into the parent but does NOT remove the previous include's children — the old subtree and new subtree coexist. Concrete observation: wizard step-1 → step-2 transition shows 4 headings (was 3) and 31 inputs (was 25 — all step-1 inputs survive + step-2 inputs appended). Step indicator + `.wizard-step.active` class update correctly, so the framework knows the step changed, but the diff fails to clear the previous include's subtree. Source: `flexion/flexion-nyc-claims`, `templates/intake/vehicular_pd_wizard_base.html`. Reporter rolled back to 0.9.6rc2 in production. **Strategy:** bisect 0.9.6rc2 → 1.0.0rc4 commits touching VDOM diff / include-related paths; the regression window is small (rc1 → rc4) so the bisect surface is bounded. Likely related to #1550's root cause but with `{% include %}` as the additional axis.

**#1550 — VDOM diff fails to insert subtree on `{% if %}` flip.** When a Django template's `{% if %} ... {% else %} ... {% endif %}` block flips truthiness due to a server-driven re-render (event handler updating model state, then the template re-evaluating), djust's VDOM diff does not insert the new subtree. The page continues to show the old branch until a hard refresh. Workaround documented at the reporter's project level: replace `{% if %}/{% else %}` with two sibling divs that toggle `d-none` based on the condition. The project has worked around this since at least 2026-03 but it keeps biting new template additions. The workaround leaves both branches in the DOM (bandwidth, accessibility tree size, event-listener cost). Source: NYC Comptroller Claims project, supervisor-approval section on the investigation workflow page. **Strategy:** likely shares a code path with #1552's diff bug; process AFTER #1552 lands so fix-shape learnings inform whether this is the same bug or distinct. May or may not need a separate PR.

**#1551 — Multi-line `{# ... #}` comment handling disagrees between Rust + Django classical.** Follow-up to #1423 (which fixed the Rust side but didn't normalize behavior with classical Django). A template containing a multi-line `{# ... #}` comment whose body includes template-tag-like syntax (e.g., `{% if foo %}` as prose) renders cleanly through the Rust engine (`djust._rust.render_template_with_dirs` — LiveView WS responses, prod page renders) but crashes through Django's classical renderer (`client.get()` in pytest, Django's debug error page renderer, any view using `render()` directly) with `TemplateSyntaxError: Unexpected end of expression in if tag`. Silent footgun — projects ship templates that work on the dev server (Rust path) and break in CI or on error paths (classical path). Same reporter, same project, hit this trap TWICE in 90 minutes after explicitly documenting the gotcha. **Suggested fix** (per issue body): (1) normalize comment handling at template-load time in djust's Django integration — preprocess `{# ... #}` blocks before classical parsing; (2) OR reject multi-line `{# ... #}` containing `{% ... %}` in the Rust engine so the failure mode is identical between paths; (3) OR document the asymmetry loudly. Independent subsystem from #1550/#1552; process as a separate PR.

**Parallel work track — LiveView Native (ADR-019, 2026-05-23):** ALL TRACKING ISSUES CLOSED.

Filter: [`liveview-native` label](https://github.com/djust-org/djust/issues?q=is%3Aissue+label%3Aliveview-native).

| Priority | Issue | Summary | Status |
|---|---|---|---|
| **P1** | ~~#1577~~ | ~~**LVN-I** — Renderer abstraction in djust core.~~ | ✅ 3/3 PRs shipped (#1583 protocol, #1584 runtime, #1585 handshake) |
| **P2** | ~~#1578~~ | ~~**LVN-II** — Widget vocabulary + `NativeRenderer` + resolver.~~ | ✅ 4/4 structural PRs (#1586 vocab, #1587 scaffold, #1588 resolver, #1589 wiring). Pending: Rust widget VDOM walker. |
| **P2** | ~~#1579~~ | ~~**LVN-III** — `djust-native-ios` Swift Package.~~ | ✅ 7/7 PRs in [`djust-native-ios`](https://github.com/djust-org/djust-native-ios) (scaffold + Patch types + applicator + renderers + events + wiring + PILOT.md). Pending: msgpack decoder body + per-op SwiftUI binding extensions. |
| **P2** | ~~#1580~~ | ~~**LVN-IV** — `djust-native-android` Kotlin library.~~ | ✅ 7/7 PRs in [`djust-native-android`](https://github.com/djust-org/djust-native-android) (mirror of iOS). Pending: msgpack decoder body + per-op Compose binding extensions. |
| **P3** | ~~#1581~~ | ~~**LVN-V** — Author guide + migration guide + v1.0 lock.~~ | ✅ Initial author guide shipped (#1590); full migration guide + v1.0 SemVer lock as follow-up when native client msgpack decoders + applicator bindings ship. |

**Structurally complete across djust + 2 native repos** (24 PRs landed in one `/pipeline-run` session: 10 in djust, 7 each in djust-native-ios and djust-native-android). The remaining engineering — msgpack decoder bodies in both native clients, per-op view-tree binding extensions, the Rust widget VDOM walker — is documented in each closed issue's final comment and in the respective repos' `PILOT.md` files. Each gap is a focused follow-up that benefits from a dedicated session with the right platform tooling.

> Sub-milestone, not the v1.1 headline. Path E (defer to launch soak) stays
> the chosen headline direction per the 2026-05-19 strategy session; LiveView
> Native is a parallel work track that can land during the launch-soak
> window without competing for the headline-direction decision. The ADR's
> renderer abstraction is intentionally additive (HTML stays default) so
> LVN-I can land without forcing a launch-soak re-strategize. If LVN-III/IV
> happen to land in the same release window, the post-soak re-strategize
> picks whether to *promote* LiveView Native to the v1.1 headline (vs the
> A/B/C/D menu) — the ADR doesn't pre-decide that.

**Deferred until post-launch-soak re-strategize:** A (AI-Ready), B (DX),
C (Hybrid), D (Debug & Time-Travel) — see strategy session doc for the
full menu. The decision between them is gated on launch-feedback data.

**Pipeline runner notes:**

- `/pipeline-drain --milestone v1.1.0` after 1.0 GA cuts — picks up the
  cleanup + pre-reqs above.
- Soak window: ~1-2 weeks post-launch. Enforce by re-running
  `/pipeline-strategy --deep --slug v1.1-post-soak` once feedback has
  accumulated.
- If soak feedback strongly favors a headline path (e.g., "people are
  begging for autocomplete on `dj-click`" → Path B), the re-strategize is
  a 1-stage decision. If ambiguous, the brainstorm's default
  (Path A — AI-Ready) becomes the headline.

**Acceptance for v1.1.0 final:**

- [x] ~~Post-rc6 bugs above (#1550, #1551, #1552) fixed and merged.~~ ✅
      **All three closed 2026-05-20** via PRs #1553 (test pin + disconfirmation),
      #1554 (#1551 fix), #1555 (#1550 + #1552 combined fix). Release-line decision
      pending — see acceptance row below.
- [ ] **Release-line decision for post-rc6 fixes:** cut **v1.0.0rc7** (most
      likely, given #1552 is a P0 regression that downstream (NYC Claims) has
      downgraded production for — rc7 lets the reporter re-upgrade and dogfood
      before GA), OR direct to **v1.0.0 GA** with these fixes included, OR
      hold the fixes for **v1.0.1** fast-follow. Current commits on `main`
      since rc6: PR #1553 (test pin) + PR #1554 (#1551 fix) + PR #1555
      (#1550+#1552 fix). Recommend rc7 for one more soak cycle.
- [ ] 1.0.0 GA tag cut and PyPI publish verified.
- [ ] Launch package shipped (blog post + r/django + r/python).
- [ ] Cleanup + pre-reqs PRs above merged.
- [ ] `/pipeline-strategy --deep --slug v1.1-post-soak` run with launch
      data; headline path chosen.
- [ ] Headline path executed; v1.1.0 cut via `/djust-release 1.1.0`.

**Background — the menu the post-soak re-strategize will choose from:**
The full 40-candidate brainstorm is at
[`docs/strategy-sessions/2026-05-19-v1.1-brainstorm.md`](docs/strategy-sessions/2026-05-19-v1.1-brainstorm.md);
the 4 commit-now paths it produced (A AI / B DX / C Hybrid / D Debug) and
the rationale for each are in
[`docs/strategy-sessions/2026-05-19-v1.1-readiness.md`](docs/strategy-sessions/2026-05-19-v1.1-readiness.md).
None of these are committed — they're the menu the re-strategize chooses
from once launch data weights the decision.

## Released: v0.9.1 (2026-04-30)

Release `v0.9.1` packaged 8 drain buckets shipped between `v0.9.0` GA (2026-04-29) and 2026-04-30. The first 5 buckets shipped under the old naming scheme (`v0.9.1` through `v0.9.5`) and are equivalent to drain buckets `v0.9.1-1` through `v0.9.1-5` under the new convention. Buckets `v0.9.1-6` through `v0.9.1-8` shipped under the new naming.

### Drain buckets shipped, all rolling into release v0.9.1

| Bucket (old name) | Theme | PRs | Retro |
|---|---|---|---|
| v0.9.1 | v0.9.0 follow-up drain | #1159, #1161, #1163, #1164, #1166, #1168, #1170 | RETRO.md §v0.9.1 |
| v0.9.2 | retro follow-up drain + process canon | #1176, #1178, #1179, #1181, #1182, #1183, #1184 + skill #1172 | RETRO.md §v0.9.2 |
| v0.9.3 | test-infra cleanup | (release-unblocker for v0.9.0rc3) | — |
| v0.9.4 | Debug Panel UI + post-rc3 polish | #1190, #1191, #1192, #1193, #1194 | RETRO.md §v0.9.4 |
| v0.9.5 | process polish wave (post-v0.9.0 GA) | #1206, #1216, #1217, #1218, #1219, #1220, plus #1201, #1203, #1204 | RETRO.md §v0.9.5 |

### Headline themes that will land with v0.9.1

- **Real-bug fixes**: `list[Model]` VDOM degradation (#1206), broadcast `_recovery_html` (#1203), Rust template `register.filter` parity (#1161), `{% live_render %}` `lazy=True` Rust parity (#1166), websocket interleaving (#1098).
- **Debug Panel UI**: per-component scrubber + forward-replay UI on top of the v0.9.0 time-travel primitives (#1194).
- **DX wins**: hot-reload auto-enable in DEBUG mode (#1190), RichSelect variants (#1204), data_table row-level navigation (#1119), theming cookie namespace fix (#1168).
- **Framework correctness**: `_sync_state_to_rust` defensive normalize pass for `list[Model]` change-detection (#1206), `_lazy_serialize_context` dead-code removal (#1206).
- **Process / tooling**: 19 code-scanning alerts closed (#1201), reproducer-first plan-template discipline (#1218), reviewer-prompt budget guidelines (#1219), Bug-report triage section in CLAUDE.md (#1216), pre-push dead-private-method check (#1220), idempotency test zero-patch assertion + new public test API (#1217).

### Drain bucket: v0.9.1-6 — release-prep polish (✅ shipped 2026-04-30)

**Status:** ✅ all 5 work units shipped (PRs #1222, #1223, #1224, #1225 + #1080 local skill fix). 10 issues closed (#1080, #1207, #1214, #1215, #1195, #1196, #1197, #1198, #1199, #1200). Wall-clock from `/pipeline-drain --milestone v0.9.1-6` to final merge: ~30 minutes for 5 PRs end-to-end with full CI on each. Release-cut runbook (#1221) is now the natural next step.

The v0.9.1 release window stays open until the git tag is cut. Work that surfaces between the v0.9.5 bucket close and the release-cut goes into v0.9.1-6 (and potentially -7, -8 if more accumulates). This bucket targets release-prep items: things that should ship BEFORE v0.9.1 is tagged, plus a batch of small canon items that round out the release.

**Scope** (5 work units, closes 10 issues):

| # | Issue(s) | Theme | Sized | Why before v0.9.1 |
|---|---|---|---|---|
| 1 | #1080 | djust-release skill Cargo.lock gap | ~30 min | **Release-critical**: fixing this BEFORE the v0.9.1 cut prevents a malformed release. Already cited in #1221's checklist. |
| 2 | #1215 | `.pxd` line-ending cleanup | ~15 min | Small chore; clears pre-commit-hook friction class. |
| 3 | #1207 | `list[Model]` heterogeneous + nested shapes in change-detection normalize pass | ~1-2 hrs | Closes the post-PR #1206 framework-correctness gap surfaced during code review. Ships clean alongside the v0.9.1 fix it follows up on. |
| 4 | #1214 | CodeQL `sanitize_for_log` sanitizer model | ~1-2 hrs | Security FP elimination; compounds across every future security sweep. |
| 5 | #1195, #1196, #1197, #1198, #1199, #1200 (batch) | v0.9.4 retro process canon — `docs(process): canonicalize 6 v0.9.4 retro patterns` | ~45 min | 6 small CLAUDE.md / PR-checklist / pipeline-template additions. Single PR. Pattern carryover from #1192 (v0.9.4 canon PR shape). |

**Deferred to v0.9.2-1** (after v0.9.1 release tag is cut):

- #1212 — pipeline-bypass audit + retro-gate hardening. Larger effort; the audit window is small while retros are still fresh, but the CI-check piece warrants its own design pass. Scope-fits cleanly in the next release window.
- All older tech-debt issues from earlier milestones (#1053, #1055-#1085, #1124-#1180) — to be triaged in a separate cleanup pass. Some may be obsolete (canon items addressed in later PRs); needs an audit before scheduling.

**Sequencing strategy** (when this bucket runs):

1. **#1080 first** — release-prep tooling fix. Unblocks the actual v0.9.1 cut. Should land before any other v0.9.1-6 work so the cut isn't blocked on it.
2. **#1215 + #1207 + #1214 in parallel** — three independent surface areas (chore / framework / security). Can ship as 3 separate PRs in any order.
3. **Process canon batch last** — single PR closing 6 issues, low risk. Lands after the framework / security work to keep the v0.9.4 retro patterns close to their evidence.

**Acceptance for v0.9.1-6**:

- [x] All 5 work units shipped as merged PRs (#1222, #1223, #1224, #1225 + local #1080 fix).
- [x] djust-release skill (#1080) updated to bump 4 files + Cargo.lock; closure noted in #1080 comment with the diff applied.
- [x] All 10 referenced issues closed (#1080, #1195-#1200, #1207, #1214, #1215).
- [x] CHANGELOG `[Unreleased]` block accurate (entries from #1217 and #1223 for the user-visible API additions; other PRs were chore: / docs: / security: prefixes that don't require CHANGELOG).
- [ ] Once bucket complete, proceed to release-cut runbook (#1221).

**Pipeline runner notes**:

- `/pipeline-drain --milestone v0.9.1-6 --label tech-debt` to triage. Will pick up the 5 work units listed above.
- Convention recap: this is the 6th drain bucket toward release v0.9.1 (5 already shipped under old naming). After release tag, next bucket is v0.9.2-1.

### Drain bucket: v0.9.1-7 — backlog cleanup before release (✅ shipped 2026-04-30)

**Status:** ✅ shipped. PR #1226 (canon batch — 14 v0.6.x–v0.8.x retro patterns into CLAUDE.md + 2 PR-checklist bullets) plus 13 mechanical issue closures (6 already-addressed, 7 obsolete).

**Why this bucket:** the user explicitly requested a backlog audit + cleanup before cutting release v0.9.1, on the principle that we'd been releasing too often and accumulating stale tech-debt. The audit categorized 32 open issues into A (already-addressed), B (small canon batch), C (complex defer), D (obsolete). 28 were closed (A+B+D); 4 remain (3 deferred to v0.9.2-1 + #1221 release-cut).

**Backlog arithmetic:**

| State | Count |
|---|---|
| Before tonight (start of v0.9.5 retro) | ~30 |
| After v0.9.5 milestone retro filings | ~37 |
| After v0.9.5 drain (5 PRs) + v0.9.1-6 drain (5 work units) | 32 |
| After v0.9.1-7 cleanup (13 mechanical closures + PR #1226 closing 15) | **4** |

**4 remaining open issues** (going into v0.9.1 release):

- #1177 — programmatic post-stage hook enforcement for pipeline-template gates (deferred to v0.9.2-1; complex pipeline-skill flow control)
- #1180 — PR #1179 follow-ups: filter polish accuracy + test strength (deferred to v0.9.2-1; real Rust test work + autoescape mock plumbing)
- #1212 — audit pipeline-bypass merges + harden retro-gate (deferred to v0.9.2-1; one-time audit script + CI check + FP tuning)
- #1221 — release: cut v0.9.1 from current main (the actual release-cut runbook below)

Plus a new follow-up filed during the cleanup itself:

- #1227 — pre-commit/CI lint for bare comma-list `Closes #X, #Y` auto-close failure (the comma-list bit PR #1225 + PR #1226 both — file for v0.9.2-1; not blocking v0.9.1).

### Drain bucket: v0.9.1-8 — final cleanup (✅ shipped 2026-04-30)

**Status:** ✅ all 4 work units shipped. Backlog now at ZERO open tech-debt issues; only #1221 (release-cut runbook) remains. v0.9.1 release window is genuinely empty.

Per user directive: ship every remaining issue in v0.9.1 (no carryover to v0.9.2-1) so the release window closes cleanly. Re-scoping the 3 v0.9.1-7-deferred items + #1227 filed during cleanup confirmed all 4 are bounded and fit in a single drain bucket (~3-4 hours autonomous).

**Scope** (4 work units, closes 4 issues):

| # | Issue | Theme | Sized |
|---|---|---|---|
| 1 | #1177 | Programmatic post-stage hook enforcement (skill-level: ~30 LoC bash; local fix per #1080 pattern, no PR) | ~30 min |
| 2 | #1227 | Pre-commit/CI lint for bare comma-list `Closes #X, #Y` auto-close failure (pre-commit hook + PR-checklist update) | ~1 hr |
| 3 | #1180 | PR #1179 follow-ups: ~10 LoC Rust tests + ~5 LoC doc/CHANGELOG corrections | ~1-2 hr |
| 4 | #1212 | Audit pipeline-bypass merges (audit script + run + manual triage; ongoing CI check deferred to v0.9.2-1 if it bloats scope) | ~1 hr |

**Sequencing strategy**:

1. **#1177 first** — local skill edit, no CI cycle. Fast.
2. **#1227 second** — pre-commit lint catches the comma-list bite that's been recurring; lands the prevention before any further drain bucket commits.
3. **#1212 third** — audit any pre-v0.9.1 pipeline-bypass merges. If audit surfaces missed retros, backfill them as part of this PR.
4. **#1180 last** — Rust test work; bounded but the slowest of the four because of cargo-test cycle.

**Acceptance for v0.9.1-8**:

- [x] All 4 work units shipped: PR #1228 (#1227), PR #1229 (#1212), PR #1230 (#1180), and #1177 local skill fix.
- [x] Backlog count went from 4 → 1 (just #1221 release-cut remaining).
- [x] 17 historical PR retros backfilled while running #1212's audit script (8 v0.9.2-era + 5 v0.9.4-era + 2 v0.9.5 known + #1226 + #1187/#1201).
- [ ] Once bucket complete, proceed to release-cut runbook (next step).



- [ ] Bump `__version__` and Cargo crate versions: `0.9.0` → `0.9.1` (Python `pyproject.toml`, `python/djust/__init__.py`, 4 Cargo crates, `Cargo.lock`).
- [ ] Promote `[Unreleased]` block in `CHANGELOG.md` to `## [0.9.1] - <date>` block.
- [ ] Tag: `git tag v0.9.1 && git push origin v0.9.1`.
- [ ] Cut GitHub release with the CHANGELOG block as release notes.
- [ ] After release, optionally bump version on dev branches to `0.9.2-1` (next drain bucket marker; can defer until first v0.9.2-1 PR lands).

### Known follow-ups deferred from drain buckets (will not block v0.9.1)

- #1207 — heterogeneous + nested `list[Model]` shapes in change-detection normalize pass (PR #1206 review).
- #1208 — ✅ shipped in PR #1217.
- #1209 — ✅ shipped in PR #1220.
- #1210 — ✅ shipped in PR #1218.
- #1211 — ✅ shipped in PR #1219.
- #1212 — audit pipeline-bypass merges + harden retro-gate (v0.9.5 retro Action Tracker #193).
- #1213 — ✅ shipped in PR #1216.
- #1214 — CodeQL `sanitize_for_log` sanitizer model.
- #1215 — `.pxd` line-ending cleanup.

(15 other older tech-debt issues from earlier milestones remain open and out of scope for v0.9.1.)

---

## Released: v0.9.2 — 2026-05-02

All 7 drain buckets shipped. 11 of 12 audit-original bugs closed; #1281 deferred to v0.9.3.

## Shipped: v0.9.3 drain — rolled into the v0.9.4 release (no standalone v0.9.3 tag) — Post-stable drain (split-foundation #1281 + follow-ups)

Drain buckets accumulating toward release `v0.9.3`. First bucket `v0.9.3-1` collects all v0.9.2-6 deferred items.

## Released: v0.9.4 — Keyed VDOM diff for conditional subtrees (#1358 / #256 Option A)

Single focused minor cycle: the structural fix for `{% if %}` blocks that has been deferred since 2026-02 (#256 closed with Options B + C; Option A — keyed VDOM diffing — was never shipped). Re-opened as #1358 after a downstream consumer hit a 2/24-patches-failed → page-reload regression on tab switching.

### Milestone: v0.9.4-3 — Hotfix v0.9.4rc1 hooks TDZ regression (#1370) ✅ shipped

**Status:** ✅ shipped 2026-05-05. PR #1371 (commit 5dd9d531) merged. Stage 11 APPROVED with 0 🔴/🟡 (structural audit clean — no other late-module TDZ candidates). Empirical proof: regression test FAILS on pre-fix bundle, PASSES on fix. Bundle-init-order structural lint follow-up filed as #1372. **P0 hotfix.** v0.9.4rc1 throws `Uncaught ReferenceError: Cannot access 'G' before initialization` on every page load + every WS patch. `G` is `_activeHooks` (declared `let _activeHooks;` in `python/djust/static/djust/src/19-hooks.js:54`). Module 19 is concatenated AFTER the bootstrap call at bundle line ~7842, so the `let` declaration is in TDZ when `djustInit → mountHooks → _ensureHooksInit` reads `_activeHooks`. Hooks are entirely broken on rc1.

*Goal:* Cut v0.9.4rc2 with the fix. Single-iter, fast turnaround.

#### Tasks

- [x] ~~**#1370 — TDZ regression on hooks init.**~~ ✅ — Closed via PR #1371 (commit 5dd9d531). `let` → `var` for `_activeHooks` and `_hookIdCounter` in `19-hooks.js:54-56`; `var` is hoisted (no TDZ), so the lazy-init `if (!_activeHooks)` check works regardless of concat order. Bundle rebuilt cleanly. New regression test in `tests/js/bundle-init-no-tdz.test.js` loads the bundled `client.js` in JSDOM with explicit `addEventListener('load')` setup (forces `readyState === 'complete'` to reproduce the production failure mode); empirically FAILS on pre-fix bundle, PASSES on fix. Structural-lint follow-up filed as #1372. Fix: `let _activeHooks; let _hookIdCounter;` → `var _activeHooks; var _hookIdCounter;` in `19-hooks.js:54-55`. `var` is hoisted to script-top, so the `if (!_activeHooks)` check works regardless of concat order. Plus add a regression test that loads the BUNDLED `client.js` in a fresh JSDOM/browser context and verifies no `ReferenceError` on init.

  Files: `python/djust/static/djust/src/19-hooks.js` (the fix); `tests/js/bundle-init-no-tdz.test.js` (new regression).

  **Why this slipped through PR #1359 (eslint cleanup)**: vitest tests import source modules in dependency order, NOT in bundle-concat order. The 4 cross-module vars caught by 97 vitest failures (`liveViewWS`, `clientVdomVersion`, `_eventRefCounter`, `_isBroadcastUpdate`) all happen to be USED from modules concatenated AFTER their declarations. `_activeHooks` is the inverse — declared LATE, used EARLY in the concat order. The vitest-import-order test pattern doesn't catch this class.

  **Process canon to add (Action Tracker)**: bundle-init-order class is distinct from cross-module-reassignment class. Need a separate test / lint that enumerates module-scope `let`/`const` across `src/*.js` and verifies each is declared in a module that comes EARLIER in the bundle than any use site.

#### Acceptance

- v0.9.4rc1's TDZ error no longer reproduces on a fresh deploy.
- Bundle rebuild ships with the fix.
- Regression test catches future TDZ regressions in bundle concat order.
- Then: `/djust-release 0.9.4rc2` (the actual hotfix).


### Milestone: v0.9.4-2 — Template-hash-keyed Redis cache + deployment docs (#1362) ✅ shipped

**Status:** ✅ shipped 2026-05-05. Closes #1362. Iter 1 (PR #1367 → commit a23d1db2): template-hash-keyed Redis cache for automatic deploy-time state invalidation. Iter 2 (PR #1369 → commit 37330905): deployment guide additions (recovery-HTML semantics + Daphne→Uvicorn benchmark + production checklist). Both iters passed Stage 11 mandatory review; Iter 1 had 3 🟡 findings addressed via Stage 12 (tautology test rewrite + perf regression fix via class-level memoization).

*Goal:* Eliminate the operator-burden of remembering to set `REDIS_KEY_PREFIX` to a build identifier. After shipping, deployments get auto-invalidation of stale `RustLiveView` cache when ANY template's rendered shape changes — no env var, no setting, no doc to read. Plus document two production-relevant behaviors (recovery one-shot + Uvicorn perf delta).

#### Iters (sequential — pipeline-run --all)

- [x] ~~**Iter 1 — Template-hash-keyed Redis cache** (code; closes #1362 section 1).~~ ✅ — Closed via PR #1367 (commit a23d1db2). Reuses Iter 1 of v0.9.4-1's 8-hex template-source hash as part of the Redis cache key (`djust:state:<session>:<view_path>:_t<8hex>`). When ANY template's source changes, hash changes → cache miss → fresh state. Zero operator config. Multi-template caveat (Option A): primary template's hash drives invalidation; sub-template-only changes need `djust clear --all`. 13 new tests (10 Python + 3 Rust). Stage 11 found 3 🟡 (tautology test, perf regression on cache HIT, pre-existing log-injection asymmetry); Stage 12 fixed #1 + #2 (class-level memoization eliminates `get_template()` calls on cache HIT after warmup); #3 deferred as #1368.
  Reuse the 8-hex template-source hash from Iter 1 of v0.9.4-1 (`parse_with_source` in `crates/djust_templates/src/parser.rs`). Plumb the hash through to `RedisStateBackend.set()` / `.get()` so the cache key becomes `djust:state:<session>:<view_path>:<template_8hex>` instead of today's `djust:state:<session>:<view_path>`. When any template's source changes (whitespace, attribute, structure), the per-template hash changes → cache miss → fresh state. **Zero operator config.**
  Files: `python/djust/state_backends/redis.py` (cache key construction); `python/djust/mixins/rust_bridge.py` (where the cache key is built — pass through the template hash); `crates/djust_live/src/lib.rs` (expose template hash to Python if not already).
  Tests: cache miss when template changes; cache hit when template unchanged; in-memory backend not affected (PR #1355's clone-on-get already handles its different concern); WS reconnect post-deploy lands on a fresh mount instead of a corrupt diff baseline.
  Backwards compat: existing cached entries become unreachable on the deploy that ships this — bounded by TTL (1 hour default); equivalent to one cache flush, by design.

- [x] ~~**Iter 2 — Deployment docs additions** (pure docs; closes #1362 sections 2 + 3 + optional production checklist).~~ ✅ — Closed via PR #1369 (commit 37330905). 4 sections added to `docs/website/guides/deployment.md`: "Deploy-time state invalidation" (post-PR-#1367 auto-derivation + multi-template caveat), "Recovery HTML semantics" (per-consumer one-shot + multi-task amplification + cross-ref to PR #1365 escape hatch), "Quantified Daphne → Uvicorn benchmark" (6.4× rps / 8.3× p99 from #1362 body), "Production checklist (one-page recipe)" (8 lines with anchor links to relevant subsections). Stage 11 verified all factual claims against source code (`websocket.py:4226-4236` for recovery, `rust_bridge.py:280-296` for cache key format + caveat, `cli.py:839` for `djust clear --all`). 0 🔴 / 0 🟡.
  Edit `docs/website/guides/deployment.md` to add:
  - **Section 2**: "Recovery HTML semantics" subsection — recovery is per-consumer and one-shot; fresh consumers (rolling deploy / WS reconnect) start with no recovery state; multi-task deployments amplify the user-visible impact. Cross-reference v0.9.4-1's keyed conditional fix as the architectural escape hatch.
  - **Section 3**: "Uvicorn vs Daphne benchmark" table from #1362 body (1 vCPU / 2 GB Fargate, 6.4× rps, 8.3× p99). Add disclaimer that numbers are app-specific.
  - **Production checklist**: 8-line deployable recipe (ASGI server, channel layer, state backend, key prefix, sticky sessions, CONN_MAX_AGE, autoscaling, Celery I/O pool). Note that with Iter 1 shipping, the "key prefix" line becomes "no action needed; auto-derived from template hash."

#### Acceptance

- Iter 1: deployment of a code-changed template invalidates affected per-view cache entries automatically; no `REDIS_KEY_PREFIX` env var required.
- Iter 2: deployment guide has the 3 new sections; production checklist landing snippet present.
- The reproducer from #1362 section 1 (PR converts `{% if %}` to `d-none`, deploys, sees patch failures on existing sessions) no longer reproduces.
- Then: `/djust-release 0.9.4` headlines #1358 (the bug fix from v0.9.4-1) + #1362 (the production hardening from v0.9.4-2) as the v0.9.4 release narrative.

#### References

- #1362 (the production deployment gaps; this milestone closes it)
- #1358 (sibling fix from v0.9.4-1; reduces but doesn't eliminate the recovery-HTML failure mode that #1362 section 2 documents)
- PR #1363 (Iter 1 of v0.9.4-1; introduced `parse_with_source` 8-hex template hash this milestone reuses)
- PR #1355 (closed #1353 + #1354; established msgpack clone for InMemoryStateBackend; Redis-backend's clone behavior unchanged in this milestone — only adds the hash to the key)


### Milestone: v0.9.4-1 — Keyed VDOM diff for conditional subtrees (3-iter split-foundation, single milestone) ✅ shipped

**Status:** ✅ shipped 2026-05-05. **Closes the 3-month-old `{% if %}`-breaks-VDOM-patching bug class (#1358 / #256 Option A).** 3 PRs across one milestone, no multi-release soak. Per Action #1055 (smallest design-novel iter first), sequenced as Foundation 1 → Foundation 2 → Capability. Each iter passed Stage 11 mandatory review; Iter 1 + Iter 3 had Stage 11 must-fix findings that Stage 12 + Stage 13 caught and fixed before merge.

*Goal:* Eliminate the `{% if %}`-breaks-VDOM-patching class entirely. Apps stop needing the `d-none` workaround that's accumulated as canonical advice in CLAUDE.md and downstream repos. Patches no longer fail when conditionals flip; no more recovery-HTML / page-reload fallback.

**Outcome**: ✅ Goal achieved. Reproducer from #1358 (downstream-consumer tab-switch with `{% if active_tab == "overview" %}` branching, 17.5% 500-rate at concurrency 2) no longer reproduces. Backwards-compatible: existing `d-none` workaround examples in CLAUDE.md / downstream repos remain valid but no longer mandatory.

#### Iters (sequential — pipeline-run --all)

- [x] ~~**Iter 1 — Foundation 1: template parser emits boundary markers around `{% if %}` blocks.**~~ ✅ — Closed via PR #1363 (commit 149c2aa1). Option B chosen (pair-per-`Node::If`, nested for if/elif/else via `false_nodes`). ID format `if-<8hex>-N` where the prefix is a deterministic hash of the template source (disambiguates inheritance + include + macro composition; addresses Stage 11 must-fix #1). `Node::CsrfToken` reclassified as element-bearing (addresses Stage 11 must-fix #2). Client `getNodeByPath` filter mirrors server predicate via new `isDjIfComment(text)` helper. 90 new tests across `crates/djust_templates/tests/test_if_markers.rs` (26), `crates/djust_templates/src/parser.rs::tests` (8), `crates/djust_vdom/src/parser.rs::tests` (11), `python/tests/test_template_if_markers.py` (25), `tests/js/dj_if_comment_predicate.test.js` (20). Stage 13 APPROVED. Pre-existing —
  Compile-time: each `{% if %}` block containing element nodes (not pure-text conditionals) gets wrapped in `<!--dj-if id="if-N" cond="..."-->...<!--/dj-if-->` HTML comments. Browsers ignore HTML comments → ZERO runtime behavior change. Tests verify markers are emitted correctly + IDs are stable across re-renders + nested `{% if %}` works + `{% elif %}` / `{% else %}` get matching markers.
  Files: `crates/djust_templates/src/` (parser) + `python/djust/templatetags/` (Django integration). Tests: `crates/djust_templates/src/tests/` + `python/djust/tests/test_template_if_markers.py`.
  Verdict: design contract locks in here. Foundation 2 + Capability depend on the marker shape this iter establishes.

- [x] ~~**Iter 2 — Foundation 2: client patch applier learns `RemoveSubtree` + `InsertSubtree` patch types.**~~ ✅ — Closed via PR #1364 (commit da92e637). Shape A chosen: server emits full marker pair (`<!--dj-if id=...-->...<!--/dj-if-->`) inside `InsertSubtree.html`; client inserts the whole fragment at `parent[index]`. `RemoveSubtree(id)` walks via TreeWalker (reusing Iter 1's `isDjIfComment` helper), depth-counts nested markers, removes the bracketed range. Inert HTML parsing via `<template>.innerHTML` (script tags don't execute). 25 new tests in `tests/js/dj_if_subtree_patches.test.js`. Stage 11 APPROVED with 0 🔴 / 0 🟡 (2 non-blocking observations parked for Iter 3: same-parent invariant guard, rootEl-scope optimization).

- [x] ~~**Iter 3 — Capability: Rust VDOM differ recognizes `dj-if` boundaries; emits subtree-level patches.**~~ ✅ — Closed via PR #1365 (commit d55cda5f). Algorithm: `dj_if_pre_pass_inner` runs at `diff_children` entry. Scans both sibling lists for `dj-if` open + close pairs (depth-counter for nested). For id-only-in-old → `RemoveSubtree(id)`; id-only-in-new → `InsertSubtree(id, target_path, html)`; id-in-both → **recursive call** to `dj_if_pre_pass_inner` on the body slice (handles arbitrary nesting cleanly — including the if/elif/else cascade where Iter 1's parser desugars elif into nested `If` in `false_nodes`). Stage 11 caught a critical algorithm bug (original element-by-element body pairing produced overlapping `Replace` + `InsertSubtree` patches → corrupt DOM); Stage 12 fixed via the recursive pre-pass approach. Stage 13 wrote 9 independent reproducer tests, 4 of which fail on the original commit and pass on the fix — empirical proof of correctness. 19 regression tests in `crates/djust_vdom/tests/test_dj_if_keyed_diff_1358.rs` (5 new elif-cascade scenarios). Backwards-compatible: legacy bare `<!--dj-if-->` placeholder + `data-djust-replace` paths preserved. Known limitation (filed as #1366): dj-key elements reordering across boundaries can produce suboptimal patches; defer to v0.10 polish.

#### Why no multi-release soak (Action #1122 deviation)

Per Action #1122, foundations should "soak through one or more releases before the capability rides on top." This milestone deviates because:

1. **Foundation 1 emits HTML comments**. Browsers ignore comments. Zero observable behavior. The "what could go wrong post-Foundation-1?" surface is template-render correctness, which is unit-testable end-to-end.
2. **Foundation 2 adds dispatcher entries for unused patch types**. Until Capability ships, the new types are never emitted. Same zero-observable-behavior reasoning.
3. **The user's urgency is the bigger risk now.** #256 was deferred in 2026-02; #1358 re-opened 2026-05 after the deferral caused real production pain. Per Action #1079 ("fix EXACTLY what the issue cites"), shipping the fix faster is the stronger move when the soak rationale doesn't apply.

Any iter that surfaces unexpected runtime issues during Stage 11 will trigger Stage 12 (Address Findings) before the next iter starts. The pipeline canon's review gates remain mandatory.

#### Acceptance

- All 3 iters merged.
- Reproducer from #1358 (downstream-consumer detail view tab-switch with `{% if active_tab == "overview" %}...{% endif %}` branching) no longer triggers patch failure → recovery HTML → page reload.
- Existing `d-none` workaround examples in CLAUDE.md / downstream repos remain valid (backwards-compatible) but are no longer mandatory.
- `npx eslint client.js` still 0 warnings (carryover from #1351).
- `make test` exits clean.
- Then: `/djust-release 0.9.4` (or rc1 first if pre-flight requires).

#### References

- #1358 (re-open of #256 Option A; this milestone closes it)
- #256 (original 2026-02 closure with Options B + C; #1358 documents what Option A would have shipped)
- Phoenix LiveView keyed conditional pattern (cited in #1358)
- Vue `v-if` pattern (cited in #1358)
- Action #1055 (smallest design-novel iter first)
- Action #1122 (split-foundation; this milestone deviates with rationale)
- Action #1079 (fix exactly what's cited; ship the fix faster when soak doesn't apply)
- Action #181 (two-commit shape per iter)

## Released: v0.9.5 — Object-level authorization lifecycle

Surfaced 2026-05-06 during a downstream-consumer code review (per-tab data gating in a detail view). Diagnostic walked the auth surface and found a structural IDOR class that affects any djust app where the LiveView is bound to a single object via URL kwarg (`document_id`, `user_id`, `<resource>_id`, etc.) — i.e. most detail-view apps. Tracking issue: #1373. Design pinned in [ADR-017](docs/adr/017-object-permission-lifecycle.md).

**Split-foundation rollout** (per Action #1122 — high blast radius + permanent public API):

- **v0.9.5-1a** — Foundation: `get_object()` + `has_object_permission()` + mount-time enforcement + `_invalidate_object_cache()`. **Soaks through one release before -1b lands.** ✅ shipped as part of v0.9.5rc1
- **v0.9.5-1b** — Per-event re-execution in `handle_event` + state-restore cache invalidation. ✅ shipped as part of v0.9.5rc1
- **v0.9.5-1c** — Tooling: `djust check` IDOR-shape heuristic + `authorization.md` guide + `djust-dev` skill principle entry. ✅ shipped as part of v0.9.5rc1
- **v0.9.5-2** — Post-rc1 drain: 14 retro-filed items (X008 audit follow-ups, sticky-child auth gap, inheritance round-trip parser test, canon batch). ✅ shipped as v0.9.5rc2.
- **v0.9.5-3** — Pre-stable cleanup drain: 8 in-repo items (carryovers + post-rc2 follow-ups). Lands before v0.9.5 stable cut.

### Milestone: v0.9.5-1a — Foundation: `get_object()` + `has_object_permission()` (#1373, ADR-017)

*Goal:* Ship the lifecycle hooks with mount-time enforcement only. Establish the API surface; soak through one release before stacking per-event work on top.

**The problem (concrete reproduction):**

A representative detail view has `permission_required = "documents.access"` (role-level) and a hand-rolled `can_access_document(user, doc)` (object-level) call inside `get_context_data`. The role check runs at WS connect via `check_view_auth`. The object check runs during render. **By the time the object check fails, `mount()` has already run and `self.document_id` is set on the WS session.** djust does not catch the resulting `PermissionDenied` in the WS event-handler path (`websocket.py` only catches it in the connect path at line 1948), so a user who navigates to `/documents/99/` (a document they can't access) gets a render error but a **fully mounted session** scoped to `document_id=99`. They can then fire write event handlers over the WS — every write handler reads `self.document_id` and calls `Document.objects.get(pk=self.document_id)` with no per-event access check.

The bug class is: *the only object-level auth surface djust offers (`check_permissions` hook) runs once before mount, when the URL kwarg has not yet been bound to `self`.* Developers default to putting object-level checks in `get_context_data` (where `self.document_id` exists) and the framework doesn't push back. This is the same shape Django REST Framework solved with the `get_object()` + `has_object_permission()` split — the framework owns the call site.

**Tasks:**

- [ ] **`get_object()` and `has_object_permission()` methods on `LiveView`.** Default implementations return `None` and `True` respectively (no-op for non-overriding subclasses). Cached as `self._object`; `self._invalidate_object_cache()` API for handlers that mutate ownership-determining state. See ADR-017 Decisions 1–3 for signatures and cache semantics.

- [ ] **Extend `check_view_auth`.** Adds a 4th step after `check_permissions`: if `get_object` is overridden, fetch the object and call `has_object_permission`. Mirrors `_has_custom_check_permissions` pattern (`auth/core.py:114`) via new `_has_custom_get_object()` helper. Order: login → role → custom check_permissions → object. See ADR-017 Decisions 5 + 7.

- [ ] **Mount-time enforcement only in this iteration.** The `handle_event` per-event check is deferred to v0.9.5-1b — landing the foundation on its own lets us soak the API surface before stacking per-event work.

- [ ] **Regression suite Part 1** (`tests/integration/test_object_permission_mount.py`): mount denial closes WS with code 4403, mount allow proceeds, `self._object` populated after mount, `_invalidate_object_cache()` resets the cache, no-override views see zero behavior change.

- [ ] **Existing-suite regression check.** Run the demo project test suite + djust.org test suite unchanged. Verify zero failures (the no-override path is the empirical proof of backwards compat).

**Acceptance for v0.9.5-1a:**

- [ ] `LiveView.get_object()` + `has_object_permission()` exported from `djust.live_view`, documented in docstrings.
- [ ] `check_view_auth` calls `has_object_permission` after `check_permissions` when `get_object` is overridden.
- [ ] `_invalidate_object_cache()` works as documented in ADR-017 Decision 3.
- [ ] Regression suite Part 1 green; existing demo + djust.org suites unchanged.
- [ ] CHANGELOG entry references ADR-017.
- [ ] PR description includes the ADR-017 reproducer and notes that mount-time enforcement is sufficient to break the reproducer (per-event hardening lands in -1b).

### Milestone: v0.9.5-1b — Per-event re-execution + state-restore cache invalidation (#1373, ADR-017)

*Goal:* Stack per-event enforcement on the v0.9.5-1a foundation. Closes the IDOR class fully — handlers cannot bypass the check by reading `self.<x>_id` directly.

*Lands AFTER v0.9.5-1a has soaked through one release.* Do not start before -1a is shipped + observed.

**Tasks:**

- [ ] **`handle_event` pre-dispatch object check** (`websocket.py:2606`). When `_has_custom_get_object()` is true, fetch the object, call `has_object_permission`, send permission-error frame on denial without closing the WS. See ADR-017 Decisions 4 + 7.

- [ ] **Permission-error frame protocol.** `{"type": "error", "code": "permission_denied", "message": "..."}`. Client logs it; optimistic UI updates revert; session stays open. See ADR-017 Decision 4.

- [ ] **State-restore path invalidates `self._object`.** The post-reconnect path skips serializing `_object` (it's a Django model instance, not msgpack-friendly anyway) and re-runs `get_object()` after restore. See ADR-017 "Risks" section.

- [ ] **Regression suite Part 2** (`tests/integration/test_object_permission_event.py`): per-event denial returns error frame and skips handler body, session stays open, cached check is reused (no extra query), `_invalidate_object_cache()` from a handler causes next event to re-fetch, state-restore re-runs `get_object()`.

- [ ] **Reproducer test** (`tests/integration/test_idor_1373.py`): the ADR-017 "What's vulnerable today" reproducer must FAIL on the post-foundation main and PASS after this iteration. This is the empirical proof that the bug class is closed.

**Acceptance for v0.9.5-1b:**

- [ ] `handle_event` per-event enforcement active for views with `get_object` overridden.
- [ ] Permission-error frame documented and reaches the client.
- [ ] State-restore re-runs `get_object()`.
- [ ] Regression suite Part 2 green; reproducer test FAILS on parent of this PR, PASSES on merge.
- [ ] Performance check: benchmark a view with `get_object` overridden; per-event overhead <2ms p99 on a warm cache.
- [ ] CHANGELOG references ADR-017 + this iteration's PR.

### Milestone: v0.9.5-1c — Tooling + docs (#1373, ADR-017)

*Goal:* Documentation-grade work that rides on the now-stable lifecycle. Catches existing apps that haven't migrated and teaches new app authors the canonical pattern.

*Lands AFTER v0.9.5-1b is shipped.*

**Tasks:**

- [ ] **`djust check` IDOR-shape heuristic** in `audit_ast.py`. Flags views matching: (a) `permission_required` set, (b) `mount()` assigns from URL kwarg (`self.<x>_id = <x>_id`), (c) has `@event_handler` methods reading `self.<x>_id`, (d) does NOT override `has_object_permission` or `check_permissions`. Category `S` (security) warning with link to the new guide. See ADR-017 Decision 8.

- [ ] **New guide** `docs/website/guides/authorization.md`. Walks through role vs object permissions, four-layer onion (login → role → custom → object), `get_object()` + `_invalidate_object_cache()` patterns, manager-level `for_user()` defense-in-depth, generic detail-view migration as worked example. See ADR-017 "Migration plan" section.

- [ ] **`djust-dev` skill principle catalog entry.** New audit-cataloged bug-class entry: "Object-level auth must be enforced per-event, not per-mount." Canonical pattern + reproducer + ADR-017 link.

- [ ] **CHANGELOG note** that the lifecycle is now complete (foundation + per-event + tooling) and apps with the IDOR shape should run `djust check` and migrate per the guide.

**Acceptance for v0.9.5-1c:**

- [ ] `djust check` warns on the IDOR shape with link to `docs/website/guides/authorization.md`.
- [ ] `authorization.md` published with worked migration example.
- [ ] `djust-dev` skill catalog updated.
- [ ] At least one downstream-consumer detail view migrated to `get_object()` as an empirical case study (filed as a downstream PR after this iteration ships).

### Milestone: v0.9.7-3 — Process canon follow-ups + WS-event child-view save

*Goal:* Drain 3 P2 follow-ups filed during v0.9.7-1 and v0.9.7-2 milestones. Two are process-canon fixes that pay back per-PR friction caught empirically across this session; one is a substantive feature gap. Targets v0.9.7 stable.

**Status (planning):** 0 of 3 PRs shipped.

#### Priority breakdown

| # | Issue | Theme | Type | Sized |
|---|---|---|---|---|
| 1 | #1468 | Implementer-subagent prompt must mandate gate-the-change-off tautology self-test before reporting tests passing. One-bullet PR-checklist addition + CLAUDE.md case study from PR #1466 (4/7 first-pass tautology rate caught by Stage 11). Lowest-risk, highest-leverage of the three | P2 docs/canon | ~30-45 min |
| 2 | #1464 | Pre-commit ruff auto-restage IMPLEMENTATION (#1458 investigation closed with 3 options). Empirical case: 5 ruff-bounces caught by Action #122 across PRs #1454/#1457/#1462/#1463/#1466 this session. Recommend Option A (wrapper script `scripts/git-commit-with-precommit.sh`) as lowest-risk first step | P2 tooling | ~1-1.5 hr |
| 3 | ~~#1467~~ | ~~WS-event save for child LiveComponent views.~~ **Closed Option C (out-of-scope)** — investigation revealed LiveComponent embedded children already persist via parent's `_save_components_to_session` (no gap). Sticky-child `LiveView` persistence is a separate architectural problem (LOAD-time discovery) tracked at #1471 for v0.10.0+ | P2 → closed | investigation-only |

#### Sequencing strategy

1. **#1468 first** — small PR-checklist + CLAUDE.md edit. Lands the implementer-subagent gate-off self-test canon so subsequent PRs in this bucket benefit from the tighter Stage 5 verification.
2. **#1464** — pre-commit ruff wrapper. Eliminates the Action #122 friction class going forward. Wrapper-script approach (Option A from the #1458 investigation) is the recommended first step; reversible if a different option proves better.
3. **#1467** — substantive child-view feat work. Largest single task; pick one of the 3 design options (likely option (a): propagate `_djust_mount_request` to children at construction). Empirical proof: extend the `test_ws_event_save_block_writes_through_to_session` integration test pattern from PR #1466 to cover a child-component view.

#### Acceptance for v0.9.7-3

- [ ] All 3 work units shipped.
- [ ] All 3 referenced issues closed.
- [ ] `make check` clean on each PR.
- [ ] CHANGELOG `[Unreleased]` entries: #1468 + #1464 are internal canon/tooling (no user-visible change); #1467 IS user-visible (child-view session persistence) and needs a CHANGELOG entry.
- [ ] After bucket complete, consider v0.9.7 stable cut (v0.9.7rc2 already includes the v0.9.7-2 feature).

#### Stage 4 plan additions

- **#1467**: trace the HTTP-path child-view save semantics (or confirm there is no HTTP-path child save — in which case this is genuinely new surface). Use Action #1079 (broader-sweep → follow-up issue scope-discipline) — if the chosen approach surfaces a deeper gap (e.g., child views never had session persistence on either path), defer the deeper gap to a fresh issue rather than expanding scope.
- **#1464**: per the #1458 investigation comment, Option A (wrapper script) is recommended. Stage 4 plan should verify: does Django's `pre-commit` hook framework version (4.2.0 in this repo) document a "stage modified files" option? If yes, that's Option D — even simpler than the wrapper script.

#### Pipeline runner notes

- `/pipeline-run --milestone v0.9.7-3 --all` to process autonomously (no `--group` — each item is independent).
- Sequencing matters: ship #1468 first so subsequent implementer subagents in #1464 and #1467 benefit from the gate-off self-test canon.

#### Deferred (carried forward)

- **#1432, #1434** — to v0.10.0 (research / psycopg3-dependency-blocked).
- **OUT-OF-REPO**: #1375, #1376, #1384, #1387 (all pipeline-run skill repo); also the `~/.claude/skills/pipeline-run/SKILL.md` Stage 11 empirical-canary prompt addendum (carried from v0.9.7-1).

---

### Milestone: v0.9.7-2 — WS-reconnect state continuity (redo of stale PR #1429)

*Goal:* Clean re-do of stale PR #1429 (29 commits behind main, conflicting, no tests). Three companion changes that let LiveView state survive a WebSocket reconnect when the view opts in via `enable_state_snapshot`. Targets v0.9.7 stable.

**Status (planning):** 0 of 1 PR shipped.

#### Priority breakdown

| # | Issue | Theme | Type | Sized |
|---|---|---|---|---|
| 1 | #1465 (redo of #1429) | WS-reconnect state save + load-gate widening + skip-html on resume. ~108 LOC across 3 sites in `python/djust/websocket.py` + 3 new tests (1 unit for the load gate, 1 unit for skip-html-on-resume, 1 integration via `WebsocketCommunicator`) | P1 feature | ~2-3 hr |

#### Why P1

Closes a real bug: `enable_state_snapshot` is effectively HTTP-only without this change. Any WS-event-driven mutation (`dj-click`, `dj-input`, `dj-submit`) is lost on reconnect even with the opt-in flag set. Unblocks djustlive's "scale-to-zero with sub-50ms wake" platform story.

#### Sequencing

Solo task. `--group` doesn't apply. After it ships, close stale PR #1429 with a "superseded by PR #14XX" comment.

#### Stage 4 plan additions (per the issue body)

- **Engine path declaration** (Action #131): the change touches `handle_event` and `handle_mount` — verify Python-engine-only; no Rust-side equivalent of session restore exists yet.
- **External-crate doc.rs read** (Action #128): `aset`/`aget` are Django's async session API; verify the contract docs at https://docs.djangoproject.com/en/stable/topics/http/sessions/#using-sessions-out-of-views vs what `python/djust/mixins/request.py:603-609` uses on the HTTP path.
- **Empirical canary** (Action #252 / #1459): not a tooling PR, but the wire-shape change to `mount` (conditionally omitting `html` on resume) should be canary-tested — assert that the existing `test_mount_envelope_minimal` snapshot still passes (it pins the minimal shape, which IS the resume shape) AND add a new `test_mount_envelope_resume_path_omits_html` to pin the resume-specific path.

#### Acceptance for v0.9.7-2

- [ ] PR #14XX (TBD) shipped, closing #1465.
- [ ] Stale PR #1429 closed-without-merge with "superseded" comment + cross-ref.
- [ ] All 3 acceptance-criteria tests in the issue body land in-PR (not deferred).
- [ ] `make check` clean.
- [ ] CHANGELOG `[Unreleased]` Fixed/Changed entry added.
- [ ] Wire-protocol snapshot test for the resume-path `mount` shape.

#### Pipeline runner notes

- `/pipeline-run --milestone v0.9.7-2` to process autonomously (solo task; no `--group`).
- After merge, consider whether to roll into v0.9.7 stable cut or hold for additional drain.

---

### Milestone: v0.9.7-1 — v0.9.6-2 retro follow-ups + wire-protocol pinning continuation

*Goal:* Clear 3 P2 tech-debt items filed during v0.9.6-2 (retro + wire-protocol starter). Each is independent; can ship in any order. Targets v0.9.7 (no rc cycle pre-planned yet — likely a maintenance-only cut).

**Status (planning):** 0 of 3 PRs shipped.

#### Priority breakdown

| # | Issue | Theme | Type | Sized |
|---|---|---|---|---|
| 1 | #1459 | Codify empirical Stage 11 canary pattern for tooling/lint PRs (PR-checklist + skill template edit). Small canon-doc edit | P2 docs/canon | ~30-45 min |
| 2 | #1458 | Pre-commit ruff hook should auto-restage reformatted files (eliminates the Action #122 trip class) | P2 tooling | ~1-1.5 hr |
| 3 | #1456 | Wire-protocol JSON pinning for remaining ~22 frame shapes (#1448 follow-up); 2-3 grouped batches | P2 test | ~3-4 hr (batches) |

#### Sequencing strategy

1. **#1459 first** — small canon-doc edit. Lands the Stage 11 canary canon so subsequent tooling PRs in this bucket can apply it.
2. **#1458** — pre-commit hook fix. Eliminates the Action #122 ruff-reformat-bounce friction. Eliminates a recurring per-commit cost going forward.
3. **#1456** — three grouped batches per the issue body:
   - **Batch 1**: lifecycle frames (`mount_batch`, `child_update`, `sticky_update`, `sticky_hold`, `embedded_update`)
   - **Batch 2**: optional features (`i18n`, `accessibility`, `focus`, `html_update`, `connect`)
   - **Batch 3**: uploads + reload + control plane + presence + streaming + `error.message` variant + conditional `patch`/`mount` keys

   Each batch ~30-90 min wall-clock following the PR #1457 pattern.

#### Acceptance for v0.9.7-1

- [ ] All 3 work units shipped (or split as 5 if #1456 breaks into its 3 batches).
- [ ] All 3 referenced issues closed (or #1456 closed when its final batch lands).
- [ ] `make check` clean on each PR.
- [ ] CHANGELOG `[Unreleased]` updated for any user-visible changes (most of this bucket is internal canon + tests; no user-visible changes expected).
- [ ] Once bucket complete, consider v0.9.7 cut OR roll into v0.10.0 planning.

#### Deferred to v0.10.0

- **#1434** — Replace `sync_to_async(Model.objects.X)` with native async ORM after psycopg3 lands. Stays deferred — blocked on psycopg3 driver migration upstream.
- **#1432** — Declare `djust._rust` free-threaded-safe so 3.13t/3.14t users keep no-GIL. Research task; stays deferred.

#### OUT-OF-REPO (pipeline-run skill repo, not this repo)

- **#1375** — code-writing subagents should explicitly checkout branch as first action (#1144 re-trigger)
- **#1376** — pipeline template stage-name reconciliation with pipeline-run skill canon
- **#1384** — pipeline-run skill — codify documentation-iteration shortcut for Stages 6/7/8
- **#1387** — pipeline-run skill — branch-checkout discipline canon (re-trigger of #1375)

These need to be moved to the pipeline-run skill repository; tracked here for visibility only.

#### Pipeline runner notes

- `/pipeline-run --milestone v0.9.7-1 --all` to process autonomously (no `--group` — each item is independent and #1456 is internally batched).
- Convention: first drain bucket toward release v0.9.7 (v0.9.6 stable just cut on 2026-05-12).

---

### Milestone: v0.9.6-2 — v0.9.6-1 retro follow-ups + VDOM cluster carryovers

*Goal:* Clear the v0.9.6-1 retro follow-ups (5 canon items #1445–#1449 + 1 stale-base canon #1450) and the VDOM-test cluster carryovers (5 issues, single grouped PR + 1 standalone). Targets v0.9.6 stable.

**Status (planning):** 0 of ~7 PRs shipped.

#### Priority breakdown

| # | Issue(s) | Theme | Type | Sized |
|---|---|---|---|---|
| 1 | #1445 + #1446 + #1447 + #1450 | Process canon batch — TOCTOU lock-window rule, zero-cost-when-unused middleware pattern, cache-by-struct discipline, Stage 11 stale-base check. All four are CLAUDE.md / pipeline-template edits — group as a single PR | P2 docs/canon | ~2-3 hr (grouped) |
| 2 | #1448 | Wire-protocol JSON pinning — generalize PR #1444's shape to the JIT serialization, time-travel payloads, presence frames, streaming frames, push-event envelope. Probably 5 small snapshot files | P2 test | ~3-4 hr |
| 3 | #1449 | Deferral-pattern-aware depth-N call-graph walker for bundle-init-order lint (#1406 redo) — model `addEventListener` / `setTimeout` / `Promise.then` as exclusion sites | P2 tooling | ~3-4 hr |
| 4 | #1413 | Proptest-randomized multi-cycle sync_ids round-trip (follow-up to #1412) | P3 test | ~2 hr |
| 5 | #1416 | Full HTML round-trip torture (parse → diff → serialize → re-parse stability) | P3 test | ~3 hr |
| 6 | #1417 | dj-update="ignore" × dj-if boundaries × sync_ids interaction | P3 test | ~2-3 hr |
| 7 | #1418 + #1420 | Deep-cascade dj-if torture (10+ levels) + patch-batch ordering torture (intra-batch handle invalidation) — both extend `tests/common/mod.rs`; group as one PR if scope stays small | P3 test | ~3 hr |

#### Sequencing strategy

1. **#1445 + #1446 + #1447 + #1450 grouped first** — pure canon-doc batch, no code dependencies. Lands the Stage 11 mandatory checklist updates that benefit every subsequent PR in this bucket.
2. **#1448** — wire-protocol pinning. Independent; can ship in parallel sequencing with #1449 since they touch different file trees.
3. **#1449** — depth-N walker redo. Independent of the rest.
4. **VDOM cluster carryovers (#1413, #1416, #1417, #1418, #1420)** — 4-5 individual PRs (or grouped where harness sharing makes sense per #1421's harness extraction). Each P3; these are quality-tier hardeners, not user-visible.

#### Acceptance for v0.9.6-2

- [ ] All ~7 work units shipped.
- [ ] All 11 referenced issues closed.
- [ ] `make check` clean on each PR.
- [ ] CHANGELOG `[Unreleased]` updated for any user-visible changes (most of this bucket is internal canon + tests; no user-visible changes expected).
- [ ] Once bucket complete, proceed to v0.9.6 stable cut.

#### Deferred to v0.9.7 / v0.10.0

- **#1432** — Declare `djust._rust` free-threaded-safe so 3.13t/3.14t users keep no-GIL. Research task: audit every `unsafe` block + global state for thread-safety under no-GIL semantics. Stays deferred per v0.9.6-1 plan.
- **#1434** — Replace `sync_to_async(Model.objects.X)` with native async ORM after psycopg3 lands. Needs psycopg3 driver migration to ship first. Stays deferred per v0.9.6-1 plan.

#### Pipeline runner notes

- `/pipeline-run --milestone v0.9.6-2 --all --group` to process autonomously.
- Convention: second drain bucket toward release v0.9.6 (rc2 just cut).
- Once #1450 lands, the Stage 11 stale-base check applies to every subsequent PR — that's the one item that benefits THIS milestone's own remaining PRs.

---

### Milestone: v0.9.6-1 — Post-v0.9.6rc1 drain (security + DX cleanup)

*Goal:* Drain the open-issue backlog filed during the v0.9.5 stable cycle into a coherent v0.9.6 RC. One P0 state-backend issue (silent shared-ref race), one P1 template-parser bug, three DX/perf items in the theme/tenant subsystem, two small tooling chores, and a 6-issue VDOM-test cluster shipped as a single grouped PR (extends `crates/djust_vdom/tests/common/mod.rs` from #1421). The other P0 (#1430 Redis ZstdDecompressor segfault) is already in flight as PR #1431. Two heavier items deferred to v0.9.6-2 (async-ORM rewrite needs psycopg3, free-threaded-safe declaration needs research).

**Status (planning):** 0 of ~8 PRs shipped (one already in flight: PR #1431 closes #1430). Bucket targets v0.9.6 stable.

#### Priority breakdown

| # | Issue(s) | Theme | Type | Sized | Status |
|---|---|---|---|---|---|
| 1 | #1430 | RedisStateBackend ZstdDecompressor race → segfault under concurrent load | P0 bugfix | ~1-2 hr | **🚧 PR #1431** |
| 2 | #1410 | InMemoryStateBackend silently returns shared-ref on msgpack deserialize failure | P0 hardening | ~30-45 min | open |
| 3 | #1423 | Django template parser rejects `{# … {% if %} … #}` comments | P1 bugfix (template engine) | ~1 hr | open |
| 4 | #1406 | Extend bundle-init-order lint to depth-N call-graph (#1372 follow-up) | P2 tooling | ~1-2 hr | open |
| 5 | #1433 | System check for psycopg2-without-psycopg3 misconfiguration | P2 system check | ~30 min | open |
| 6 | #1437 | Cache `theme_context` output by `(preset, pack, mode, locale)` tuple | P2 perf | ~1 hr | open |
| 7 | #1436 | TenantMiddleware short-circuit when no resolver configured | P2 perf | ~30 min | open |
| 8 | #1435 | Pre-render `theme_panel`/`theme_mode_toggle`/`theme_preset_selector` as context strings | P2 perf | ~1-2 hr | open |
| 9 | #1413 + #1416 + #1417 + #1418 + #1419 + #1420 | VDOM test cluster (6 issues) — proptest-randomized round-trip, full HTML round-trip, dj-update=ignore × dj-if × sync_ids, deep-cascade dj-if, wire-protocol JSON snapshots, intra-batch handle invalidation | P3 test (grouped PR) | ~3-4 hr | open |

#### Sequencing strategy

1. **PR #1431 lands first** — already in flight; segfault-class P0.
2. **#1410** — small P0, no dependencies. Lands the deserialize-failure hardening.
3. **#1423** — template parser bug. Self-contained.
4. **#1433** — system check. Self-contained.
5. **#1406** — bundle-init-order depth-N. Builds on #1372.
6. **#1437 + #1436 + #1435** — theme/tenant perf trio; can ship in parallel or batched.
7. **VDOM test cluster** (#1413, #1416-#1420) — single grouped PR via `--group`. All extend `tests/common/mod.rs` from #1421; coherent unit.

#### Acceptance for v0.9.6-1

- [ ] All 9 work units shipped (PR #1431 + 7 individual + 1 grouped).
- [ ] All 11 referenced issues closed.
- [ ] `make check` clean on each PR.
- [ ] CHANGELOG `[Unreleased]` block updated for user-visible changes (#1410, #1423, #1430, #1433, #1435-#1437 are user-visible; #1406 is internal; the VDOM test cluster is test-only).
- [ ] Once bucket complete, proceed to v0.9.6 stable cut (or v0.9.6-2 if more drain accumulates).

#### Deferred to v0.9.6-2

- **#1434** — Replace `sync_to_async(Model.objects.X)` with native async ORM after psycopg3 lands. Needs psycopg3 driver migration to ship first.
- **#1432** — Declare `djust._rust` free-threaded-safe so 3.13t/3.14t users keep no-GIL. Research task: audit every `unsafe` block + global state for thread-safety under no-GIL semantics.

#### Pipeline runner notes

- `/pipeline-run --milestone v0.9.6-1 --all --group` to process autonomously (skip #1430 — already PR'd).
- Convention: first drain bucket toward release v0.9.6 (rc1 just cut).
- v0.9.5 retro lessons apply: reproducer-first (especially for the P0 segfault), reviewer-prompt budget, two-commit shape per Action #181.

---

### Milestone: v0.9.5-3 — Pre-stable cleanup drain (carryovers + post-rc2 follow-ups)

*Goal:* Clear in-repo open tech-debt before cutting v0.9.5 stable. 6 carryover items from prior milestones + 2 newly-filed items from the v0.9.5-2 drain. 4 OUT-OF-REPO items (#1375, #1376, #1384, #1387) excluded — blocked on upstream `pipeline-run` skill repo.

**Scope** (7 work units, closes 8 issues):

| # | Issue(s) | Theme | Type | Sized |
|---|---|---|---|---|
| 1 | #1396 | `Node::Include` round-trip double-quote (uncovered by #1388) | bugfix (Rust template emitter) | ~1 hr |
| 2 | #1368 | HTTP path log-injection — `cache_key` not `sanitize_for_log`'d in rust_bridge.py | security | ~30-45 min |
| 3 | #1356 | `InMemoryStateBackend.get_and_update()` returns shared reference (dead code, but a footgun) | code | ~30 min |
| 4 | #1360 + #1361 | JS micro-cleanup: dedupe `_parseTimeMs`/`_computeTransitionTiming` between dj-transition + dj-remove; tighten `routeMap[pathname]` with `hasOwnProperty.call` | JS refactor | ~45 min |
| 5 | #1372 | bundle-init-order structural lint — enumerate module-scope `let`/`const`, verify declared-before-use across bundle concat order | tooling | ~1-2 hrs |
| 6 | #1400 | extend filter-migration grep canon (#1391) to cover symbol removals during refactor | docs/canon | ~15 min |
| 7 | #1366 | dj-if + dj-key boundary-reorder limitation — extend pre-pass to delegate non-boundary children to `diff_keyed_children` when ANY carry `dj-key` | VDOM refactor | ~2-3 hrs |

**Sequencing strategy**:

1. **#1368 first** — security-class fix on `rust_bridge.py`. Lands sanitize_for_log gap before others touch the same area.
2. **#1396** — Rust template round-trip; un-ignores the test from PR #1397.
3. **#1356** — small Python state-backend fix.
4. **#1360 + #1361 grouped** — both JS micro-cleanups.
5. **#1372** — JS tooling lint.
6. **#1400** — small canon-doc PR.
7. **#1366 last** — largest VDOM polish; the issue body explicitly suggests deferring to v0.10 unless a real-world regression is reported, so consider close-without-code if Stage 4 investigation confirms no regression evidence yet.

**Acceptance for v0.9.5-3**:

- [ ] All 7 work units shipped (or #1366 close-without-code if deferred per its own ask).
- [ ] All 8 referenced issues closed.
- [ ] `make check` clean on each PR.
- [ ] CHANGELOG `[Unreleased]` block updated for user-visible changes (#1356, #1366, #1396 are user-visible; #1368 + #1372 are internal; #1360, #1361, #1400 are docs/refactor).
- [ ] Once bucket complete, proceed to v0.9.5 stable cut.

**Pre-existing closures**:
- #1339 (CLOSED 2026-05-06) — already shipped via PR #1341 + extended in PR #1398.
- #1370 (CLOSED 2026-05-06) — TDZ regression resolved via 13 fix commits in main.

**Pipeline runner notes**:
- `/pipeline-run --milestone v0.9.5-3 --group --all` to process autonomously.
- Convention: third drain bucket toward release v0.9.5 (rc1 + v0.9.5-2 already shipped; rc2 cut).



### Milestone: v0.9.5-2 — Post-v0.9.5rc1 drain (audit follow-ups + retro canon) ✅ shipped 2026-05-06

**Status:** ✅ all 5 PRs merged (#1394, #1395, #1397, #1398, #1399). Released as `v0.9.5rc2` (2026-05-06). 14 in-repo issues closed; 4 OUT-OF-REPO items remain tracked (#1375, #1376, #1384, #1387). Retro: RETRO.md §v0.9.5-2.

*Goal:* Land 14 in-repo retro-filed items into v0.9.5 stable before cutting the release tag. Items are split between two narrow code-change follow-ups on the v0.9.5-1 audit surface (X008 expansion, sticky-child object-permission gap), an inheritance round-trip parser test, and a canon batch sweeping nine retro-filed process items into `djust-dev`/CLAUDE.md/PR-checklist.

Filed during the v0.9.5-1 retro arc + reconcile sweep. 4 cross-repo items (#1375, #1376, #1384, #1387) are tracked as OUT-OF-REPO in RETRO.md (blocked on the upstream `pipeline-run` skill repo) and excluded from this drain.

**Scope** (7 work units, closes 14 issues):

| # | Issue(s) | Theme | Type | Sized |
|---|---|---|---|---|
| 1 | #1382, #1383 | X008 audit improvements — walk MRO + broaden `_mount_assigns_url_kwarg_id` pattern matching | code | ~1-2 hr |
| 2 | #1380 | Sticky-child views may bypass per-event object-permission check (no request stamped) | code | ~1-2 hr |
| 3 | #1388 | Inheritance round-trip identity tests drive from parser output, not direct AST construction | code/test | ~30-45 min |
| 4 | #1342 | Refresh stale `(file new)` placeholders in audit docs to reference closed follow-up issues | docs | ~30 min |
| 5 | #1346 | Extend `check-test-coverage` to verify Makefile vs `pyproject.toml` `testpaths` bidirectionally | tooling | ~45 min |
| 6 | #1345 | Stage 4 plan template — verify cited cause against fresh evidence for retro-filed issues | process canon | ~30 min |
| 7 | #1377, #1385, #1386, #1389, #1391, #1392, #1393 | Canon batch — 7 retro patterns into `djust-dev` skill / CLAUDE.md / PR-checklist | process canon | ~1 hr |

**Sequencing strategy**:

1. **#1380 first** — code-change on the still-fresh v0.9.5-1 surface. Lands the structural fix while the lifecycle code is most familiar.
2. **#1382 + #1383 grouped** — both extend X008 (`audit_ast.py`) and ship cleanly as one PR.
3. **#1388** — narrow parser test refactor; independent.
4. **#1346 + #1342** — small tooling/docs items; independent.
5. **#1345 + canon batch (#1377, #1385, #1386, #1389, #1391, #1392, #1393)** — process/docs only, low-risk; ship last so the underlying patterns have stable evidence to cite.

**Acceptance for v0.9.5-2**:

- [ ] All 7 work units shipped as merged PRs.
- [ ] All 14 referenced issues closed.
- [ ] `make check` clean on each PR.
- [ ] CHANGELOG `[Unreleased]` block updated for user-visible changes (#1380 has WS-protocol implications; X008 expansion is dev-tool-visible).
- [ ] No regression in `tests/integration/test_object_permission_*.py` from #1380's request-stamping fix.
- [ ] Once bucket complete, proceed to v0.9.5 stable cut.

**Deferred (OUT-OF-REPO) — not part of this drain**:

- #1375, #1387 — `pipeline-run` skill: code-writing subagent branch-checkout discipline.
- #1376 — pipeline template stage-name reconciliation with `pipeline-run` skill canon.
- #1384 — `pipeline-run` skill: documentation-iteration shortcut for Stages 6/7/8.

These are upstream-skill canon items (not this repo's code/docs); tracked in `RETRO.md` Action Tracker and unblock when the skill repo accepts them.

**Pipeline runner notes**:

- `/pipeline-run --milestone v0.9.5-2 --group --all` to process autonomously.
- Convention recap: this is the 2nd drain bucket toward release v0.9.5 (after v0.9.5-1a/-1b/-1c which already shipped as v0.9.5rc1).



### Milestone: v0.9.3-1 — v0.9.2 deferred items (initial drain) ✅ shipped

**Status:** ✅ shipped 2026-05-02. All 7 issues closed via 5 PRs (#1318, #1319, #1320, #1321, #1322).

*Goal:* Close the smaller deferred items first (#1295-#1299, #1307, #1308) to clear the deck before tackling the split-foundation #1281 work.

#### Tasks

- [x] **#1299** ✅ PR #1318 merged (doc+test: `@background` + `@action` contract).
- [x] **#1295** ✅ PR #1319 merged (bug: mount-batch push events).
- [x] **#1296** ✅ PR #1320 merged (bug: Component emit-name default).
- [x] **#1297** ✅ PR #1320 merged (test: stale fixture defaults).
- [x] **#1298** ✅ PR #1320 merged (test: WS dispatch smoke test).
- [x] **#1307** ✅ PR #1321 merged (docs: opt-in extensions canon).
- [x] **#1308** ✅ PR #1322 merged (audit: bidirectional binding inventory).

### Milestone: v0.9.3-2 — #1281 private-state re-render (split-foundation)

**Status:** ✅ shipped 2026-05-02. All 4 issues closed via 4 PRs (#1323, #1324, #1326, #1327).

*Goal:* Fix the private-state re-render gap: handlers that mutate only
`self._*` private state get `noop` from the Rust diff because the
change-tracker only compares public (non-underscore) attributes.
Suggested fix direction: remove the "no public change → skip render"
short-circuit so `render_with_diff()` always runs when
`get_context_data()` would produce different output.

#### Tasks

- [x] **#1281 — Private state changes don't trigger Rust diff re-render** (🔴 split-foundation). Fixed in PR #1323: `_snapshot_assigns()` now uses `_framework_attrs` membership instead of `k.startswith("_")`. 9 regression cases.

#### Related audit items (deferred)

- [x] #1284 — `_action_state` persistence across reconnects (PR #1324 merged)
- [x] #1285 — snapshot truncation warning (PR #1326 merged)
- [x] #1286 — change-detection unification (Python vs Rust) (PR #1327 merged)

#### Acceptance

- [x] #1281 fixed with regression test (PR #1323 merged).
- [x] Audit A Phase 2 (#1284, #1285, #1286) all addressed — #1286 in PR #1327.
- Then: commission v0.9.3-3 or cut v0.9.3 release.

### Milestone: v0.9.3-3 — audit B decorator contracts (#1287-#1290)

**Status:** ✅ shipped 2026-05-02. All 4 audit B issues closed via 3 merged PRs (#1328 `@reactive` + `@background`, #1329 `@computed` thread-safety, #1330 handler-contracts linter).

*Goal:* Close all 4 audit B findings: `@reactive` silent no-op, `@background` return-value docs, `@computed` thread-safety, handler-contracts linter.

#### Tasks

- [x] **#1287 — `@reactive` silent no-op when subclass missing `update()`** (🟡). Replace `hasattr` guard with `__set_name__` assertion. ✅
- [x] **#1288 — `@background` return value contract is undocumented** (🟡). Doc-only: update docstring. ✅
- [x] **#1289 — `@computed` cache-dict mutation not thread-safe** (🟡). Per-instance `threading.Lock` protects cache mutation check-then-act block. ✅
- [x] **#1290 — `scripts/check-handler-contracts.py` linter** (🟡). AST-based static checker cross-references tag-emit defaults against mixin handler names. 44 emit defaults (26 framework, 18 app-level) validated clean. ✅

#### Acceptance

- All 4 audit B issues closed.
- Then: commission v0.9.3-4 drain.

### Milestone: v0.9.3-4 — audit & process drain (pre-stable soak)

**Status:** ✅ shipped 2026-05-02. All 10 items closed (7 PRs + 2 skill commits + 1 test move).

*Goal:* Keep v0.9.3rc1 in field longer for soak while closing out remaining audit/process items. Fix 2 decorator bugs + 5 process canon tech-debt + 2 pipeline-skill carryovers + test cleanup. No new features — drain bucket only.

#### Tasks

**Bugs (P1):**

- [x] **#1315 — `dj-form-pending` flips on then immediately off on WebSocket path** (🟡). UX bug: form-pending class appears briefly but never visibly renders, so user never sees pending indicator on WS form submits.
- [x] **#1316 — `@server_function` hard-codes auth, should defer to `login_required` + `@permission_required`** (🟡). Design bug: auth override in `@server_function` prevents composability with Django's standard auth decorators.

**Tech-debt — process canon (P2):**

- [x] **#1309 — Audit findings should include "review-when" trigger annotation**
- [x] **#1310 — Introduce "OUT-OF-REPO" Action Tracker status for cross-repo items**
- [x] **#1311 — Elevate Action #1200 tautology check to Stage 7 self-review**
- [x] **#1312 — Elevate single-script-transformation pattern to canon for bulk renames**
- [x] **#1313 — Behavior-change CHANGELOG migration block as Stage 9 checklist item**

**Tech-debt — pipeline skills (P2):**

- [x] **#1259 — Document audit-as-pre-staged-work-graph recipe in pipeline-drain skill**
- [x] **#1264 — pipeline-drain skill should emit `Audit-bypass-reason:` trailer**

**Test cleanup:**

- [x] **#1325 — Move `test_skip_render_private_state.py` to `python/tests/` for CI coverage**

#### Acceptance

- All 10 items closed.
- Then: commission v0.9.3-5 drain (retro-filed process items).

### Milestone: v0.9.3-5 — retro-filed process items (pre-stable soak)

**Status:** 🚀 commissioned 2026-05-02. 2 items from v0.9.3-4 retro.

*Goal:* Close out the two actionable findings from the v0.9.3-4 milestone retro. Both are process improvements — one CI coverage guard, one CodeQL infra investigation. Smallest possible drain: 2 items, 1 or 2 PRs.

#### Tasks

**Tech-debt — process (P2):**

- [x] ~~**#1339 — Add `make check-test-coverage` target** to verify all test files are collected by CI.~~ ✅ — Closed via PR #1341 (commit b989b0ae). `make check-test-coverage` greps test files and verifies CI collection; pre-push hook gates on it.
- [x] ~~**#1340 — Investigate workaround for stale CodeQL check-run blocking PR merges.** 7+ PRs in the v0.9.3 series required `--admin` merge because stale CodeQL check-runs weren't cleaned up after re-run. Investigate whether auto-cleanup is possible, whether branch protection can be configured to only look at the latest check-run, or whether this is a GitHub bug to report.~~ ✅ — Investigation surfaced misdiagnosis: branch protection has zero `required_status_checks`; the actual `--admin` driver is the 1-approving-review rule on a solo-maintainer repo. The "CodeQL fail" check-runs were real GitHub Advanced Security alerts, not stale leftovers. Closed via PR adding `concurrency:` to codeql.yml (reduces run-list noise) + RETRO/ROADMAP misdiagnosis correction; real-alerts triage filed as #1343.

#### Acceptance

- Both items closed.
- Then: evaluate whether v0.9.3 is ready to cut stable, or commission v0.9.3-6.


### Milestone: v0.9.3-6 — pre-stable hygiene drain (CodeQL + dependabot + djust deploy CLI) ✅ shipped

**Status:** ✅ shipped 2026-05-04. 7 PRs merged, 7 CodeQL alerts triaged (6 dismissed false positives + 2 real findings fixed across 2 PRs). Final pre-stable drain before v0.9.3 stable cut.

*Goal:* Clear the open-PR queue + the open CodeQL alerts surfaced by #1340's misdiagnosis correction (filed as #1343). After this drain, v0.9.3 stable is cuttable with a clean working tree, no open dependabot PRs, and zero unhandled CodeQL alerts.

#### Tasks

**Dependabot routine bumps (mechanical, all CI green):**

- [x] ~~**#1268** — bump `actions/setup-python` from 5 to 6~~ ✅ — merged commit c7f9f934
- [x] ~~**#1269** — bump `actions/checkout` from 4 to 6~~ ✅ — merged commit f9d58fc2
- [x] ~~**#1270** — bump `pulldown-cmark` from 0.12.2 to 0.13.3~~ ✅ — merged commit ff2b30bd
- [x] ~~**#1271** — bump `jsdom` from 29.0.2 to 29.1.1~~ ✅ — merged commit fa011b9f
- [x] ~~**#1272** — update `redis` requirement from `<7,>=5.0.0` to `>=5.0.0,<8`~~ ✅ — merged commit f9701586

**Feature PR (small, ready):**

- [x] ~~**#1347** — `feat(cli): promote 'djust deploy' to a first-class subcommand` (+99/-7 across 3 files; all CI green)~~ ✅ — merged commit 2370b69d

**CodeQL triage (#1343):**

- [x] ~~**Bulk-dismiss 6 false positives** via `gh api repos/djust-org/djust/code-scanning/alerts/<n> -X PATCH`~~ ✅ — all 6 dismissed with `dismissed_reason="false positive"` and explanatory comments:
  - Alert **2302** — `client.js:1132` `js/unvalidated-dynamic-method-call`. Framework-managed Promise resolver retrieved from `_pendingEventResolvers`, not a user-controlled method dispatch.
  - Alerts **2288, 2289, 2290, 2291, 2292** — `runtime.py:81-90` `py/ineffectual-statement`. Protocol member stubs (`def x(self) -> str: ...`); the `...` IS the body.

- [x] ~~**Fix 2 real findings**~~ ✅ — closed via PR #1349 (commit 3106dfc7):
  - Alert **2298** — `deploy_cli.py:423` `py/empty-except`. Replaced bare `except: pass` with `logger.debug("status poll failed; retrying", exc_info=True)` + explanatory comment.
  - Alert **2301** — `websocket.py:2469` `py/mixed-tuple-returns`. `_mount_one` exception path now returns 5-tuple `(False, payload, err, None, [])` matching every other return path. Regression test in `test_sw_advanced.py::TestMountBatch::test_mount_one_returns_5_tuple_on_unhandled_exception`.

- [x] ~~**Follow-up: cli.py:939 empty-except**~~ ✅ — alert **2304** surfaced after #1347 merged; closed via PR #1350 (commit 64478dd3) by adding an explanatory comment to the `except ImportError: pass` graceful-degradation path.

#### Acceptance

- ✅ All 6 PRs merged (5 dependabot + #1347).
- ✅ 6 CodeQL false positives dismissed with explanatory comments.
- ✅ 3 CodeQL real findings fixed (2 in PR #1349, 1 in PR #1350).
- ✅ `gh api 'repos/djust-org/djust/code-scanning/alerts?state=open&tool_name=CodeQL'` returns 0 open alerts after CodeQL re-scan completes for the merged fixes.
- Next: `/djust-release 0.9.3` — RC2 first if pre-flight requires it; stable otherwise.


### Milestone: v0.9.3-8 — eslint warnings cleanup (#1351) ✅ shipped

**Status:** ✅ shipped 2026-05-05. PR #1359 merged. Implementer over-delivered: 425 → 0 warnings (393 on client.js + 32 on debug-panel.js). Stage 11 APPROVE with 0 must-fix; 2 should-fix deferred as follow-ups (#1360 dj-transition/dj-remove duplicate helpers, #1361 routeMap tightening).

*Goal:* Bring `npx eslint client.js` to 0 warnings while keeping `--max-warnings 0` enforcement. Fixes go on the SOURCE modules (`python/djust/static/djust/src/*.js`); bundle is auto-regenerated from source.

#### Tasks

- [x] ~~**#1351 — Fix 392 pre-existing ESLint warnings in bundled client.js.**~~ ✅ — Closed via PR #1359. 425 → 0 warnings: 222 auto-fixed (`prefer-const`, `no-var`), 141 disabled with rationale (`security/detect-object-injection`: 116 client + 25 debug-panel; all spot-checked credible by Stage 11), 17 refactored (16 `no-unused-vars` via `_`-prefix or dead-code removal; 1 `security/detect-non-literal-regexp` documented ReDoS-safe), 4 cross-module guard reverts (`liveViewWS`, `clientVdomVersion`, `_eventRefCounter`, `_isBroadcastUpdate` need `let` for cross-file reassignment). Implementer also fixed a real ESLint v9 flat-config bug: `**/*.min.js` ignores were scoped to a single config block via shared `files:`/`ignores:` semantics; promoted to standalone-ignores block. Added `--max-warnings 0 --no-warn-ignored` to the pre-commit hook (was running plain `npx eslint` despite the issue body's claim). 1514/1514 npm tests pass. Stage 11 deferred-finding follow-ups: #1360 (dj-transition/dj-remove duplicate helpers — surfaced by bundle rebuild from PR #1357), #1361 (routeMap[pathname] tightening). Approach (per issue body):
  1. `npx eslint --fix python/djust/static/djust/src/*.js` for the 222 auto-fixable warnings (mostly `prefer-const`, `no-var`).
  2. Audit `security/detect-object-injection` warnings; add targeted `// eslint-disable-next-line` where bracket access is provably safe (typed indices, controlled keys), or refactor to `Object.hasOwn(obj, key)` patterns.
  3. Fix or `_`-prefix remaining `no-unused-vars`.
  4. Audit `security/detect-non-literal-regexp` (a few cases of `new RegExp(dynamic)`).
  5. Rebuild bundle (`make build-js`); verify `npx eslint client.js` returns 0 warnings.
  6. Re-enable `--max-warnings 0` enforcement (already configured; this just becomes meaningful again).

  Files: `python/djust/static/djust/src/*.js` (~52 source modules), `python/djust/static/djust/client.js` (auto-built).

#### Acceptance

- ✅ `npx eslint python/djust/static/djust/client.js` returns 0 warnings (was 393).
- ✅ Source modules (`src/*.js`) eslint-clean.
- ✅ Pre-commit hook passes without `SKIP=build-js,eslint` (and now actually enforces `--max-warnings 0`).
- ✅ Bundle rebuilt + committed; dj-transition fix from PR #1357 reaches end-users via #1359's bundle.
- ⏳ Next: `/djust-release 0.9.3rc3` — 4 substantive drains shipped since rc2 (state-backend safety pair, dj-transition + db.notifications combined, eslint cleanup) warrant another RC soak before stable.


### Milestone: v0.9.3-7 — state-backend safety pair (#1353 + #1354) ✅ shipped

**Status:** ✅ shipped 2026-05-05. PR #1355 (4 commits, 2 must-fix Stage 11 findings address-fixed via Stage 12 redesign). Two coupled production bugs from a downstream consumer (filed against v0.9.2rc1, still affect v0.9.3rc2). Processed as a single batch — they're the two halves of one downstream-consumer pain point.

*Goal:* Land both before v0.9.3 stable cut. The combination is "configured Redis but silently downgraded to in-memory" (#1354) → "in-memory backend panics under per-session HTTP concurrency" (#1353). Either fix alone leaves the production failure mode intact; both together close the class.

#### Tasks (single batch — one PR or grouped)

- [x] ~~**#1354 — State backend silently falls back to in-memory when configured via top-level Django settings.**~~ ✅ — Closed via PR #1355. `BackendRegistry` now reads top-level `DJUST_STATE_BACKEND` / `DJUST_REDIS_URL` when `DJUST_CONFIG` keys are absent; URL-shaped values (`redis://`, `rediss://`, `redis+sentinel://`) auto-translate to `backend_type="redis"` + `REDIS_URL=<url>`. Production warning fires when `DEBUG=False` and backend defaults to memory. `BackendRegistry` reads only `DJUST_CONFIG["STATE_BACKEND"]`; top-level `DJUST_STATE_BACKEND` / `DJUST_REDIS_URL` settings are ignored, with no warning. Recommended fix (in preference order):
  1. Read both forms (top-level + `DJUST_CONFIG`). URL-shaped values (`redis://...`) → backend_type="redis". Backwards-compatible.
  2. `logger.warning("Falling back to in-memory state backend in production — multi-process deployments will lose state across replicas")` when DEBUG=False and backend defaults to memory.
  3. Update docstring + scaffold template to use one consistent form.

  Files: `python/djust/state_backends/registry.py`, `python/djust/utils.py:90-103` (`BackendRegistry.get`), `docs/website/guides/multi-tenant.md` (or wherever STATE_BACKEND is documented).

- [x] ~~**#1353 — Concurrent same-session HTTP renders collide on shared `RustLiveView` (`RuntimeError: Already borrowed`).**~~ ✅ — Closed via PR #1355. Initial Stage 5 implementation chose Option 1 (per-view `threading.Lock`) but Stage 11 reviewer identified the lock window was too narrow (left `render()`, `render_with_diff()`, `update_template()`, `set_template_dirs()` unprotected). Stage 12 switched to **Option 2 (clone on cache hit)** — `InMemoryStateBackend.get()` now does `serialize_msgpack` → `deserialize_msgpack` round-trip, mirroring the Redis backend's contract. Eliminates the race class entirely (no shared mutable state). Removed `_RUST_VIEW_LOCKS` + `_get_rust_view_lock` + `threading` import. ~~Recommended fix (issue lists 3 options; pick by judgment during Plan stage):
  1. Per-`RustLiveView` `threading.Lock` around `_sync_state_to_rust` (cheapest, least invasive).
  2. Clone the cached object on cache hit (mirror Redis backend's serialize/deserialize round-trip).
  3. Bypass cache for HTTP `GET`s entirely (most aggressive; eliminates contention class).

  Files: `python/djust/mixins/rust_bridge.py:236-345` (`_initialize_rust_view`), `python/djust/mixins/rust_bridge.py:553` (`_sync_state_to_rust`), `python/djust/state_backends/memory.py:74` (`InMemoryStateBackend.get`).~~

  **Implemented files** (post-Stage-12 redesign): `python/djust/state_backends/memory.py:107-131` (`get()` clone), `python/djust/utils.py` (top-level alias reading + production warning + `_REDIS_URL_PREFIXES`), `python/djust/state_backends/registry.py` (alias wiring). 9 new test cases across `python/tests/test_state_backend_config.py` + `python/tests/test_rust_bridge_concurrent.py`. Stage 13 Re-Review APPROVED with 3 non-blocking notes; one (`get_and_update()` shared-ref dead code) filed as **#1356**.

#### Sequencing

Per Action #1055 (multi-PR milestone iter sequencing): smallest design-novel iter first. **#1354 first** — clearer fix shape (read both forms + warn), small. **#1353 second** — more design-novel (concurrency lock placement choice). Or batch both into one PR if scope allows.

#### Acceptance

- ✅ Both issues closed via PR #1355 (4 commits).
- ✅ Regression test for #1354: 9 cases in `test_state_backend_config.py` (top-level URL, top-level pair, DJUST_CONFIG wins, production warning, DEBUG=True suppression, `redis+sentinel://`, etc.).
- ✅ Regression test for #1353: 6 cases in `test_rust_bridge_concurrent.py`. The 3 contract tests (`TestInMemoryGetReturnsIsolatedView`) FAIL deterministically against fresh main; render-panic test fires ~5%/run via GIL-yield sidecar. Verified non-tautological per Action #1196.
- ✅ Stage 13 Re-Review APPROVED (review id 4230204302).
- ⏳ Next: re-evaluate the 2026-05-06 verification cron's recommendation in light of this fix landing (cron will see #1355 as "tagged before stable cut" and likely recommend cutting v0.9.3rc3 to soak both fixes before stable).


### Milestone: v0.9.2-7 — broken-anchor cleanup (pre-stable trivial drain) ✅ shipped

**Status:** ✅ shipped 2026-05-02. 1 issue closed via 1 PR. Smallest pre-stable drain bucket: a 1-line broken-anchor fix that's been carried since the deployment guide was written. Pre-existing on main (flagged as 🟡 in PR #1265 Stage 11 review and filed as #1266 rather than scope-creeping the deployment-guide PR — three consecutive milestones now use the canon "🟡 plan-fidelity findings get a separate small PR").

*Goal:* Tidy up the one trivial known issue before tagging v0.9.2 stable. After this drain, v0.9.2 stable is cuttable with zero outstanding 🟡 docs issues from prior milestones.

#### Tasks (one PR)

- [x] **#1266 — `docs(deployment): fix broken anchor #production-checklist`** ✅ — `docs/website/guides/deployment.md:208` referenced `[deployment runbook](#production-checklist)` but the actual heading was `## Deployment Checklist` (auto-anchor `#deployment-checklist`). Closed by PR #TBD via 1-line replacement.

#### Out of scope (deferred)

All other open issues defer to v0.9.3 (post-stable):
- Audit A Phase 2 (#1281, #1284, #1285, #1286)
- Audit B Phase 2/3 (#1287-#1290)
- v0.9.2-5 Stage 11 follow-ups (#1295-#1299)
- Retro tracker rows from this session (#1307-#1313)
- Cross-repo carryovers (#1259, #1264 — OUT-OF-REPO)

#### Acceptance for v0.9.2-7

- #1266 closed via merged PR.
- Anchor resolves correctly in GitHub Markdown preview.
- No new broken anchors introduced (other anchor refs verified intact).
- Then: `/djust-release 0.9.2` to cut stable.

---

### Milestone: v0.9.2-6 — Audits C/D/E/F/G originals (pre-stable, MEDIUM scope) ✅ shipped

**Status:** ✅ shipped 2026-05-01. Five issues closed via 5 merged PRs (#1301 dj-transition, #1302 AsyncResult, #1303 form submit debounce, #1304 dj-dialog reverse-sync, #1305 SSE cookies). After this drain, v0.9.2 stable is cuttable — only #1281 remains as a documented known issue (split-foundation work targeted for v0.9.3).

*Goal:* Close the user-visible bugs from audits C/D/E/F/G before tagging v0.9.2 stable. v0.9.2-5 closed the audit-A/B Phase 1 issues; this drain closed their cross-audit siblings.

#### Tasks (one PR per issue; no bundling — disjoint files)

- [x] **#1273 — `dj-transition-group` short-form silently rejected by `_parseSpec`** ✅ — Closed by PR #1301. `_parseSpec` extended to accept 1-token form (`{ single: <class> }`); `_runTransition` handles single by applying class on next frame and waiting for transitionend. Audit D § Weakness.
- [x] **#1274 — `AsyncResult` not in serializer whitelist** ✅ — Closed by PR #1302. New `AsyncResult.to_dict()` + register in both `normalize_django_value` and `DjangoJSONEncoder._default_impl`; recursion handles non-primitive `result` payloads. Audit F § Weakness.
- [x] **#1278 — Form submit races with debounced `dj-input` events** ✅ — Closed by PR #1303. `debounce()` now exposes `.flush()`; `_handleDjSubmit` calls `_flushPendingDebouncesInForm(form)` before dispatching. Audit G § Weakness.
- [x] **#1267 — `dj-dialog` client-close doesn't sync back to server** ✅ — Closed by PR #1304. New `dj-dialog-close-event="..."` attribute opts into a native `close` listener that dispatches via `handleEvent`. Audit C § Weakness.
- [x] **#1277 — SSE: Django session cookie not passed to EventSource GET** ✅ — Closed by PR #1305. EventSource opens with `{withCredentials: true}`; `sendMessage` POST sets `credentials: 'include'`. Audit E § Weakness.

#### Out of scope (deferred to v0.9.3)

- **#1281 — Private state changes don't trigger Rust diff re-render** — Audit A § Weakness #2 (🔴 but split-foundation effort; multi-PR per Action #163). Targeted for v0.9.3. v0.9.2 stable will ship with this as a documented known issue in release notes.
- **Audit A Phase 2 carryovers (#1284, #1285, #1286)** — `_action_state` reconnect, snapshot-truncation warning, change-detection unification.
- **Audit B Phase 2/3 (#1287, #1288, #1289, #1290)** — decorator-contract spec tests + linter.
- **v0.9.2-5 follow-ups (#1295, #1296, #1297, #1298, #1299)** — `_mount_one` collector gap, standalone `DataTable` Component, stale fixtures, WS smoke test, `@background+@action` combo docs.
- **Cross-repo / general tech-debt (#1259, #1264, #1266)** — pipeline-skill repo work + minor anchor fix.

#### Sequencing

5 issues → 5 PRs. All touch disjoint file regions; no bundling. Per single-implementer-per-checkout rule (Action #180), execute sequentially. Suggested order (smallest to largest): #1273 → #1274 → #1278 → #1267 → #1277.

`/pipeline-run --milestone v0.9.2-6 --all` should pick each task solo via pipeline-next (no `--group` since file overlap is zero).

#### Acceptance for v0.9.2-6

- All 5 issues closed via merged PRs.
- New regression test per issue.
- Retro: `/pipeline-retro --milestone v0.9.2-6` after merge.
- Then: `/djust-release 0.9.2` (with #1281 documented in release notes as known issue).

---

### Milestone: v0.9.2-5 — Lifecycle + Decorator/Tag audit Phase 1 (pre-stable blockers) ✅ shipped

**Status:** ✅ shipped 2026-05-01. Six issues closed via 4 merged PRs (#1282 audit docs, #1292 mount drains, #1293 data_table fixes, #1294 @action contract). Stage 11 reviews delivered: 0 🔴 / 5 🟡 follow-ups (filed as #1295-#1299 for v0.9.3).

*Goal:* Close the audit-A and audit-B Phase 1 weaknesses before tagging v0.9.2 stable. Shipping 0.9.2 with #1280 (silent `mount()`-time async failure) or #1275/#1291/#1276/#1279 (entire data_table integration broken over WS) would re-burn the same downstream consumers who reported the bugs.

#### Group 1 — Lifecycle mount drains (PR #1292; #1280 🔴 + #1283 🟡)

- [x] **#1280 — `assign_async()` called from `mount()` never resolves over WebSocket** ✅ — `handle_mount` at `websocket.py:2352` now drains `_async_tasks` after the mount frame. Closed by PR #1292.
- [x] **#1283 — `mount()` doesn't flush `_pending_push_events` queue** ✅ — same site; symmetric drain added. Closed by PR #1292.

#### Group 2 — data_table tag-name + handler completion (PR #1293; #1275 🔴 + #1291 🔴 + #1279 🔴)

- [x] **#1275 — `data_table` tag emits 23 event names that don't match any handler** ✅ — Bulk rename across 4 files (92 lines): tag-emit defaults `table_*` → `on_table_*` matching the DataTableMixin convention. Closed by PR #1293.
- [x] **#1291 — `data_table` pagination handlers entirely missing** ✅ — Added `on_table_prev` / `on_table_next` to DataTableMixin (clamped to `[1, table_total_pages]`). Closed by PR #1293.
- [x] **#1279 — DataTableMixin handlers don't call `refresh_table()`** ✅ — Added `refresh_table()` to sort/search/filter/page/prev/next handlers; `on_table_select` deliberately exempt (UI state). Closed by PR #1293.

#### Group 3 — `@action` re-raise contract (PR #1294; #1276 🔴)

- [x] **#1276 — `@action` re-raises after recording state, breaking documented contract** ✅ — Catches `Exception` (not `BaseException`), records state, logs via `logger.exception`, returns None. `BaseException` subclasses still propagate. Closed by PR #1294.

#### Sequencing

3 groups → 3 PRs. Each touches disjoint files; can ship in parallel via worktrees OR sequential. Per the single-implementer-per-checkout rule (Action #180), recommend sequential execution.

`/pipeline-run --milestone v0.9.2-5 --group --all` should produce this shape: pipeline-next groups by file overlap (Group 1: `websocket.py` only; Group 2: `mixins/data_table.py` + `templatetags/djust_components.py` + `table.html`; Group 3: `decorators.py` only).

#### Acceptance for v0.9.2-5

- All 6 issues closed via merged PR(s).
- New regression tests for each group (mount-time async/push delivery, data_table WS round-trip, @action exception → re-render with error visible).
- Full Python test suite green; no Rust changes expected so `make test-rust` should be no-op clean.
- Retro: `/pipeline-retro --milestone v0.9.2-5` after merge.
- Then: `/djust-release 0.9.2` to cut stable.

#### Out of scope (deferred to v0.9.3)

- **Audit A Phase 2 (#1281, #1284, #1285, #1286, #1274)**: private-state re-render gate (split-foundation), `_action_state` persistence, snapshot truncation warning, change-detection unification, AsyncResult envelope.
- **Audit B Phase 2 (#1290)**: `scripts/check-handler-contracts.py` linter foundation + capability.
- **Audit B Phase 3 (#1287, #1288, #1289)**: decorator-contract spec tests; `@reactive` / `@background` / `@computed` polish.
- **Audits C–G**: bidirectional binding (#1267), grammar (#1273), transport contract (#1277), serializer allowlist (#1274 sibling), event ordering (#1278). Commission in v0.9.3 milestone planning.

---

### Milestone: v0.9.2-4 — pre-stable blocker + tooling carryovers

**Status:** 🚧 open — drained 2026-05-01 immediately after the v0.9.2rc1 cut. Combines the #1260 fuzz-discovered VDOM bug (real correctness, blocks v0.9.2 stable) with 5 carryover canon/tooling items from v0.9.2-2 retro (tracker rows #206–#209) and v0.9.2-3 retro (#210).

*Goal:* Close the one P1 correctness bug surfaced by proptest during v0.9.2rc1 pre-flight, plus 5 P2 tooling/canon carryovers that have been deferring through milestones. After this drain, v0.9.2 stable should be cuttable.

#### Headliner — #1260 (P1, real VDOM correctness bug, design-novel)

- [ ] **#1260 — VDOM fuzz_test::round_trip_correctness fails on mixed-keyed/unkeyed diff** — proptest surfaced a real failure: 4 unkeyed text children + 1 keyed div in `tree_a`, reordered to keyed-first + 2 unkeyed-removed in `tree_b`, produces an incorrect diff/patch round-trip. The audit's weakness #5/#6 (currently rated 🟡 with warnings only) needs an actual fix in `crates/djust_vdom/src/diff.rs` keyed-diff handling. **Solo PR** — design-novel, can't batch with the canon items. Required before v0.9.2 stable.

#### Tooling/canon carryovers (P2, can batch as one grouped PR)

- [ ] **#1248 — Stage 7 self-applicability check for canon PRs** — v0.9.2-2 retro Action Tracker #206. Mandatory checklist item: when a PR adds a new mandatory rule, answer (a) does the rule false-positive on this PR? (b) would it have caught the originating bug? Both should be explicit before merge.
- [ ] **#1249 — Extract retro-marker regex to shared constants module** — v0.9.2-2 retro Action Tracker #207. Same regex defined in `scripts/audit-pipeline-bypass.py:38-39` and the Stage 14 `subagent_prompt`. Single source of truth via `scripts/lib/retro_markers.py` import.
- [ ] **#1250 — Direct-to-main audit gap** — v0.9.2-2 retro Action Tracker #208. The daily retro-gate audit GHA scans merged PRs only; direct commits to main bypass it. Two fixes: (a) extend audit script, OR (b) pipeline-drain skill always uses PR-only workflow. Recommend (b) — branch protection + audit consistency.
- [ ] **#1251 — `git diff --cached --stat` reflex (bundling check)** — v0.9.2-2 retro Action Tracker #209. Pre-commit reflex to catch when `git add <file>` silently bundles pre-existing uncommitted modifications (the failure mode that hit pipeline-skill `CANON.md` commit `bf1a67f`). Ship as Stage 5/9/10 mandatory checklist item.
- [x] **#1259 — Audit-as-pre-staged-work-graph recipe in pipeline-drain skill** — v0.9.2-3 retro Action Tracker #210. Document the high-leverage shape (audit → pre-filed issues → grouped PR → single retro) demonstrated by the v0.9.2-3 milestone (75 min audit-merge to fix-merge).

#### Sequencing

1. **#1260 first** — solo PR, real correctness fix in `diff.rs`. Must land before v0.9.2 stable. Has a fuzz reproducer ready (the case proptest already shrunk).
2. **5-canon batch** — bundle #1248 + #1249 + #1250 + #1251 + #1259 as one grouped PR. All process/template/script changes; touch disjoint files.

`/pipeline-run --milestone v0.9.2-4 --group --all` should produce this shape automatically (pipeline-next will keep #1260 solo since it's a real bugfix and group the 5 P2 tech-debt carryovers).

#### Acceptance for v0.9.2-4

- #1260 closed via merged PR; fuzz seed committed to `crates/djust_vdom/tests/fuzz_test.proptest-regressions`; `cargo test -p djust_vdom --test fuzz_test` green.
- All 5 carryover issues either closed via merged PR or explicitly deferred to v0.9.2-5 with rationale.
- Retro: `/pipeline-retro --milestone v0.9.2-4` after merge.
- Then: `/djust-release 0.9.2` to cut stable.

---

### Milestone: v0.9.2-3 — VDOM correctness hardening (Phase 1)

**Status:** 🚧 open — drained 2026-04-30 from the [VDOM engine audit](docs/vdom/AUDIT-2026-04-30.md). Five quick-win fixes targeting current correctness and DX weaknesses in the Rust + JS VDOM stack.

*Goal:* Close out the 5 Phase-1 quick wins from the audit. All are small (~5-50 LoC + 1 regression test each), low-risk, and target real correctness or compatibility gaps. Phase 2 (correctness hardening: shallow-clone reference aliasing, raw-pointer audit, fast-path parent-context) and Phase 3 (architectural: text-node djust_ids, unified focus state-machine) are tracked separately.

#### Tasks (P2 tech-debt)

- [ ] **#1252 — VDOM: clear `cached_html` in `splice_ignore_subtrees` to prevent stale `dj-update="ignore"` re-renders** — Audit weakness #1 (🔴). `lib.rs:303-313`. ~2 LoC + 1 regression test.
- [ ] **#1253 — VDOM: validate `dj-id` format in parser (prevent template injection of compact-IDs)** — Audit weakness #10. `parser.rs:377`. ~3 LoC + 1 regression test.
- [ ] **#1254 — VDOM: promote duplicate-key + mixed-keyed-unkeyed warnings from `vdom_trace!` to `tracing::warn!` with stable error codes** — Audit weaknesses #5 + #6. `diff.rs:411-425, 458-488`. ~10 LoC + update non-existent error-code URL.
- [ ] **#1255 — VDOM JS: allow Web Components (`tagName.includes('-')`) and add `window.djustAllowedTags` extension hook** — Audit weakness #8. `12-vdom-patch.js:217-244`. ~10 LoC + 1 vitest regression.
- [ ] **#1256 — VDOM: extend SVG attribute camelCase normalization (or warn on unknown SVG attrs)** — Audit weakness #9. `parser.rs:38-98`. ~50 LoC list extension + debug warning.

#### Sequencing

All 5 issues touch disjoint files in the Rust crate + JS patcher and can ship as one grouped PR (`feat/v0.9.2-3-vdom-phase1`) or split if any one finds unexpected scope. Use `/pipeline-drain --milestone v0.9.2-3 --group --all` to triage and drain in one batch.

#### Acceptance for v0.9.2-3

- All 5 issues closed via merged PR(s).
- Full Rust test suite (`make test-rust`) green.
- JS test suite (`npx vitest run`) green.
- Retro: `/pipeline-retro --milestone v0.9.2-3` after merge.

#### Out of scope (deferred to later milestones)

- **Phase 2 (correctness hardening)**: weaknesses #2 (shallow clone), #3 (fast-path parent context), #4 (raw pointer audit). Each is a split-foundation PR pair (foundation + capability) per Action Tracker #163. Recommend filing as v0.9.2-4 or v0.9.3-1 milestone after Phase 1 lands.
- **Phase 3 (architectural)**: text-node djust_ids in production (closes weakness #7), per-render djust_id index map, unified focus state-machine, template-compile-time keyed-diff validator. Multi-PR ADR-class work. Recommend v0.10.x planning.
- **Phase 4 (documentation)**: see audit §5 Phase 4 — pick up opportunistically alongside Phase 1/2 PRs.

---

### Milestone: v0.9.2-2 — pipeline-template canon batch (Stage 4 + Stage 7 additions)

**Status:** ✅ complete — shipped 2026-04-30. Closed 3 issues across 2 PRs (#1246 closes #1245; #1247 closes #1243 + #1244). Retro at `RETRO.md` §v0.9.2-2.

*Goal:* Land the two pipeline-template canon updates that the v0.9.2-1 retro filed (Stage 4 plan-fidelity + Stage 7 workflow-header cross-ref). Both touch the same `.pipeline-templates/{feature,bugfix}-state.json` files in disjoint regions (Stage 4 vs Stage 7 subagent prompts/checklists), so they batch cleanly as one grouped PR.

#### Tasks (P2 tech-debt)

- [ ] **#1243 — Stage 4 plan-template item: verify literal API contracts before locking the plan** — v0.9.2-1 retro Action Tracker #203. The plan for #1240 said `transport.send_error(..., type="mount_error")`; existing convention is `error_type=`. Implementer correctly followed convention but the spec was wrong. Add a mandatory Stage 4 checklist item: "for every literal API call in the plan, grep for the contract before locking."
- [ ] **#1244 — Stage 7 self-review item: cross-ref new workflow files' header-comment claims against actual step semantics** — v0.9.2-1 retro Action Tracker #204. The retro-gate-audit.yml header claimed "annotations not red runs" but the audit script's exit 1 + `pipefail` produced red runs. Stage 11 caught it; Stage 7 should have. Add a Stage 7 checklist item that fires when changed files include `.github/workflows/*.yml`: list every behavioral claim in the header docstring and verify each against the actual step semantics.

#### Sequencing

Single grouped PR (`feat/v0.9.2-2-template-canon` or similar). Both items edit `.pipeline-templates/feature-state.json` + `.pipeline-templates/bugfix-state.json` (same files as PR #1246's #1245 fix), at disjoint stages. Order doesn't matter; bundle for one review cycle and one CI run.

#### Acceptance for v0.9.2-2

- Both #1243 and #1244 closed via merged PR.
- Both templates have new mandatory checklist items at Stage 4 / Stage 7.
- Retro: `/pipeline-retro --milestone v0.9.2-2` after merge.

---

### Milestone: v0.9.2-1 — SSE transport DRY refactor + tracker carryovers

**Status:** ✅ complete — shipped 2026-04-30. 5 issues closed across 4 PRs (#1238 ADR + #1239 SSE refactor + #1241 carryover bundle + #1242 use_actors follow-up). Retro at RETRO.md §v0.9.2-1.

*Goal:* Fix the 3 SSE-transport bugs reported in #1237 by establishing a transport-agnostic dispatch layer (`ViewRuntime` + `Transport` Protocol) that both WebSocket and SSE share. The 3 bugs are fixed as a side-effect of routing SSE through the shared path, not as 3 separate one-off patches. Decision captured in [ADR-016](docs/adr/016-transport-runtime-interface.md).

#### Headliner — #1237 SSE transport bug bundle (P1, 1 PR, 3 sub-bugs)

- [ ] **PR: SSE transport DRY refactor** — closes #1237. Three SSE bugs filed post-v0.9.1-cut against the `use_websocket: False` mode (downstream-consumer prototype):
  1. URL kwargs not resolved — SSE reads `request.path` (the SSE endpoint URL) instead of the actual page URL. WebSocket equivalent at `websocket.py:1851` reads `data["url"]` from the client mount frame.
  2. `LiveViewSSE.sendMessage()` missing — `_executePatch()` at `18-navigation.js:317-321` calls `liveViewWS.sendMessage({type: 'url_change', ...})`, crashes with `TypeError` over SSE. Eight other JS call sites also affected.
  3. `handle_params()` never invoked over SSE — Phoenix-parity contract. Views that read URL state in `handle_params` keep mount-time defaults.

  **Approach** (per ADR-016): new `python/djust/runtime.py` (~280 LoC) factors out `dispatch_mount` / `dispatch_event` / `dispatch_url_change` so both transports share one code path. New SSE `POST /djust/sse/<sid>/message/` endpoint dispatches identically to a WS frame. WebSocket's `handle_url_change` becomes a thin shim over `ViewRuntime.dispatch_url_change` (proves the shared codepath). `LiveViewSSE.sendMessage(data)` mirrors `LiveViewWebSocket.sendMessage` so existing call sites work transparently. The Referer header is deliberately NOT used (privacy + spoofability + correctness — see ADR-016).

  **Scope** (~1100 LoC, ~750 of which is tests + docs):
  - New `python/djust/runtime.py`
  - `python/djust/sse.py` (+120 / -30): new `/message/` endpoint, `_sse_mount_view` shrinks to thin wrapper, `_sse_handle_event` deletes
  - `python/djust/websocket.py` (+15 / -50): `handle_url_change` shim only — other handlers unchanged in this PR
  - `python/djust/static/djust/src/03b-sse.js` (+90): `sendMessage`, `_sendMountFrame`, `sendEvent` delegating
  - Tests: `python/tests/test_sse.py` (+200), new `python/djust/tests/test_runtime.py` (~150), new `python/tests/test_sse_ws_symmetry.py` (~80), `tests/js/sse-transport.test.js` (+120)
  - Docs: `docs/sse-transport.md` (+40 / -8), `CHANGELOG.md` entry, `docs/adr/016-transport-runtime-interface.md` (this PR — already merged separately)
  - Branch: `feat/sse-runtime-1237`

  **Phasing** — PR-A scope is intentionally minimal; only `handle_url_change` migrates to the runtime (proves the shared codepath). Subsequent PRs migrate `handle_event`, `handle_mount`, `handle_mount_batch`, etc., none blocked by this one. See ADR-016 §Phasing.

#### Tracker carryovers from v0.9.1 retro (P2, deferred)

- [x] ~~**#1234 — pipeline-bypass CI check (ongoing)**~~ ✅ Shipped (PR #1241). Daily-cron `.github/workflows/retro-gate-audit.yml` calls `scripts/audit-pipeline-bypass.py --limit 50` and surfaces flagged PRs as workflow annotations. v0.9.1 retro Action Tracker #200.
- [x] ~~**#1235 — isolated cargo-test target for `filter_registry::tests`**~~ ✅ Shipped (PR #1241). New integration-test file `crates/djust_templates/tests/test_filter_registry_isolated.rs`; in-module `OnceLock` workaround removed. v0.9.1 retro Action Tracker #201.
- [x] ~~**#1236 — watch-list for release-workflow-touching dep bumps**~~ ✅ Shipped (PR #1241). New `.github/workflows/check-release-workflow-deps.yml` requires the `release-workflow-reviewed` label on PRs modifying release-critical workflow files. v0.9.1 retro Action Tracker #202.
- [x] ~~**#1240 — explicit `use_actors` error envelope in `ViewRuntime.dispatch_mount` over SSE**~~ ✅ Shipped. Stage 11 review of #1239 flagged plan-fidelity slippage on plan §Risks #3 / ADR-016 — closed in this PR with a 5-line guard + 1 test. Filed post-#1239-merge as immediate-follow-up.

#### Sequencing

1. **#1237 first** — ✅ shipped in PR #1239. Headline real-bug fix; architecture extraction unlocked all three sub-bugs.
2. **#1234 / #1235 / #1236** — ✅ shipped together in PR #1241 (bundled, mechanical, disjoint files).
3. **#1240** — ✅ shipped as immediate follow-up to PR #1239 (Stage 11 finding); rode alone since the carryovers had already shipped.

#### Acceptance for v0.9.2-1

- #1237 closed (all 3 sub-bugs fixed, runtime + transport interface in place, symmetry test green).
- All 3 carryover issues either closed or explicitly deferred to `v0.9.2-2` with rationale.
- Retro: `/pipeline-retro --milestone v0.9.2-1` per the established cadence.

#### Pipeline runner notes

- `/pipeline-drain --milestone v0.9.2-1 --label tech-debt` to triage carryovers.
- `/pipeline-run --milestone v0.9.2-1` to start the #1237 PR.
- Apply v0.9.1 retro lessons proactively: single-implementer-per-checkout (#180/#1172), two-commit shape impl+tests / docs+CHANGELOG (#181/#1173), reproducer-first per Stage 4 (#1218/#1210).

---

### Priority Matrix — What Moves the Needle Most

| Priority | Feature | Why | Milestone |
|----------|---------|-----|-----------|
| ~~**P0**~~ | ~~VDOM structural patching (#559)~~ ✅ | ~~Blocks all conditional rendering — every new user hits this~~ | v0.4.0 |
| ~~**P0**~~ | ~~Focus preservation across re-renders~~ ✅ | ~~Forms feel broken without it — table-stakes for any interactive framework~~ | v0.4.0 |
| ~~**P0**~~ | ~~Event sequencing (#560)~~ ✅ | ~~User events silently dropped during ticks — trust-destroying~~ | v0.4.0 |
| ~~**P0**~~ | ~~`dj-value-*` static event params~~ ✅ | ~~Most underrated Phoenix feature; used on virtually every event binding~~ | v0.4.0 |
| ~~**P0**~~ | ~~`handle_params` callback (complete)~~ ✅ | ~~`live_patch` is half-implemented without it — partial impl exists, needs finish~~ | v0.4.0 |
| ~~**P1**~~ | ~~JS Commands (`dj.push`, `dj.show`, etc.)~~ ✅ Shipped — `static/djust/src/26-js-commands.js` (fluent chain API) + `27-exec-listener.js` | ~~Biggest DX gap vs Phoenix; eliminates server round-trip for UI interactions~~ | ~~v0.4.1~~ |
| ~~**P1**~~ | ~~Flash messages (`put_flash`)~~ ✅ Shipped — `FlashMixin` (live_view.py:41,142) + `static/djust/src/23-flash.js` | ~~Every app reinvents this; 40 lines to eliminate universal boilerplate~~ | ~~v0.4.0~~ |
| ~~**P1**~~ | ~~`on_mount` hooks~~ ✅ Shipped — `python/djust/hooks.py` + `live_view.py` integration | ~~Cross-cutting auth/telemetry without copy-pasting into every mount()~~ | ~~v0.4.0~~ |
| ~~**P1**~~ | ~~Function Components (stateless)~~ ✅ Shipped — `python/djust/components/function_component.py` (`@component` decorator + `{% call %}` tag) | ~~Cheap render-only components without WS overhead — Phoenix.Component parity~~ | ~~v0.5.0~~ |
| ~~**P1**~~ | ~~`assign_async` / AsyncResult~~ ✅ Shipped — `python/djust/async_result.py` + `mixins/async_work.py` (`assign_async()` method) | ~~Foundation for responsive dashboards — independent loading boundaries~~ | ~~v0.5.0~~ |
| ~~**P1**~~ | ~~Template fragments (static subtree)~~ ✅ Shipped — `crates/djust_live/src/lib.rs` `clear_fragment_cache` + `build_fragment_text_map` (Rust-side static subtree fingerprinting) | ~~Biggest wire-size optimization; how Phoenix achieves sub-ms updates~~ | ~~v0.5.0~~ |
| ~~**P1**~~ | ~~LiveView testing utilities~~ ✅ Shipped in v0.5.1 (7 methods + 21 tests) | ~~`assert_push_event()`, `assert_patch()`, `render_async()` — test DX is adoption-critical~~ | ~~v0.5.0~~ |
| ~~**P1**~~ | ~~Keyed for-loop change tracking~~ ✅ Shipped — `crates/djust_vdom/src/parser.rs` (per-item change detection in `{% for %}` loops via `dj-key`) | ~~O(changed) not O(total) for list re-renders — foundation for large-list performance~~ | ~~v0.5.0~~ |
| ~~**P1**~~ | ~~Temporary assigns~~ ✅ Shipped — `LiveView.temporary_assigns` dict (live_view.py:120,272) + `_reset_temporary_assigns` (live_view.py:818) | ~~Phoenix's #1 memory optimization — without it, large lists (chat, feeds) leak memory unboundedly~~ | ~~v0.5.0~~ |
| **P1** | ✅ `manage.py djust_gen_live` scaffolding | Phoenix's generators are the #1 onboarding DX feature; scaffold views/templates/tests from a model | v0.4.0 |
| **P1** | ✅ Transition/priority updates | React 18/19 `startTransition` concept — mark re-renders as low-priority so user events always win | v0.4.0 |
| ~~**P1**~~ | ~~Suspense boundaries (`{% dj_suspense %}`)~~ ✅ Shipped — `python/djust/components/suspense.py` (`{% dj_suspense await=… %}…{% enddj_suspense %}` with fallback + skeleton support) | ~~Template-level loading boundaries wrapping `assign_async` — React Suspense parity~~ | ~~v0.5.0~~ |
| ~~**P2**~~ | ~~Named slots with attributes~~ ✅ Shipped — `components/function_component.py` + `components/assigns.py` (slot attrs in function components) | ~~Phoenix's `<:slot>` with slot attrs — foundation for composable component libraries~~ | ~~v0.5.0~~ |
| ~~**P2**~~ | ~~Server Actions (`@action` decorator)~~ ✅ Shipped — `python/djust/decorators.py:233` (`@action` with auto-tracked `_action_state[name] = {pending, error, result}`) | ~~React 19 parity; standardized pending/error/success for mutations~~ | ~~v0.8.0~~ |
| ~~**P2**~~ | ~~Async Streams~~ ✅ Shipped — `python/djust/streaming.py` `StreamingMixin` (token-by-token DOM updates via `stream_to(...)` + LLM streaming primitives) | ~~Phoenix 1.0 parity; infinite scroll and real-time feeds at scale~~ | ~~v0.8.0~~ |
| **P2** | Connection multiplexing | Pages with 5+ live sections need this to not waste connections | v0.6.0 |
| **P2** | Dead View / Progressive Enhancement — _deferred to post-1.0 (strategy 2026-05-17): additive capability, does not break the 1.0 API contract_ | 1.0 requirement for government/accessibility projects | post-1.0 |
| **P1** | Accessibility (ARIA/WCAG) — _Partial: WCAG color-contrast validation shipped (`python/djust/theming/accessibility.py`); framework-wide ARIA/WCAG markup audit is unit 4 of the v1.0.0 milestone (strategy 2026-05-17)._ | 1.0 requirement; Phoenix was criticized for shipping without this | v1.0.0 |
| ~~**P2**~~ | ~~Type-safe template validation~~ ✅ Shipped in v0.5.1 (`manage.py djust_typecheck`) | ~~Catch template variable typos at CI — unique differentiator vs all competitors~~ | ~~v0.5.1~~ |
| ~~**P2**~~ | ~~Keep-Alive / `dj-activity`~~ ✅ Shipped — `static/djust/src/49-activity.js` + `templatetags/live_tags.py` `{% dj_activity %}` (React 19.2 `<Activity>` parity, server-canonical visibility) | ~~Pre-render hidden routes, preserve state — React 19.2 parity~~ | ~~v0.7.0~~ |
| ~~**P2**~~ | ~~Streaming markdown renderer~~ ✅ Shipped in v0.7.0 (`{% djust_markdown %}` + `djust.render_markdown`, pulldown-cmark backend, provisional-line splitter) | ~~Incremental markdown for LLM output — strongest AI vertical signal~~ | ~~v0.7.0~~ |
| ~~**P1**~~ | ~~Database change notifications (pg_notify)~~ ✅ | ~~PostgreSQL LISTEN/NOTIFY → LiveView push — killer feature for reactive dashboards~~ | v0.5.0 |
| ~~**P1**~~ | ~~Virtual/windowed lists (`dj-virtual`)~~ ✅ | ~~DOM virtualization for 100K+ rows at 60fps — mandatory for data-heavy apps~~ | v0.5.0 |
| ~~**P2**~~ | ~~Multi-step wizard (`WizardMixin`)~~ ✅ Shipped in PR #632 (`python/djust/wizard.py`) | ~~#2 most common UI pattern after CRUD — no framework has this natively~~ | ~~v0.5.1~~ |
| ~~**P2**~~ | ~~Error overlay (dev mode)~~ ✅ Shipped in v0.5.1 (`36-error-overlay.js`) | ~~In-browser error display like Next.js/Vite — faster debugging loop~~ | ~~v0.5.1~~ |
| ~~**P2**~~ | ~~WebSocket compression~~ ✅ Shipped — `config.py:65` `websocket_compression: True` default + `mixins/post_processing.py:245` propagation (`window.DJUST_WS_COMPRESSION` + ASGI server permessage-deflate negotiation) | ~~`permessage-deflate` for 60-80% bandwidth reduction — cheapest optimization available~~ | ~~v0.6.0~~ |
| ~~**P2**~~ | ~~Static asset tracking (`dj-track-static`)~~ ✅ Shipped — `static/djust/src/39-dj-track-static.js` (Phoenix `phx-track-static` parity, stale-on-reconnect prompt) | ~~Detect stale JS/CSS on reconnect, prompt reload — Phoenix `phx-track-static` parity~~ | ~~v0.6.0~~ |
| ~~**P3**~~ | ~~View Transitions API~~ ✅ Shipped — View Transitions ADR-013 (v0.8.5/v0.8.6); static/djust/src/12-vdom-patch.js:1934 | ~~Cheapest way to make navigation feel native~~ | ~~v0.5.0~~ |
| **P3** | Islands of interactivity | Content-heavy sites with small interactive zones | v0.7.1 |
| **P3** | Offline mutation queue | Mobile/spotty-connection differentiator | v0.6.0 |
| ~~**P3**~~ | ~~Native `<dialog>` integration~~ ✅ Shipped in v0.5.1 (`dj-dialog="open|close"`, 8 tests) | ~~Browser-native modals with better a11y than custom implementations~~ | ~~v0.5.0~~ |
| ~~**P0**~~ | ~~`push_commands` + `djust:exec` auto-executor~~ ✅ ([ADR-002](docs/adr/002-backend-driven-ui-automation.md) Phase 1a) | ~~Foundation primitive for every backend-driven UI feature in ADRs 002-006~~ | v0.4.2 |
| ~~**P0**~~ | ~~`wait_for_event` async primitive~~ ✅ ([ADR-002](docs/adr/002-backend-driven-ui-automation.md) Phase 1b) | ~~Lets background handlers pause until real user actions — required for TutorialMixin~~ | v0.4.2 |
| ~~**P0**~~ | ~~`TutorialMixin` + `{% tutorial_bubble %}`~~ ✅ ([ADR-002](docs/adr/002-backend-driven-ui-automation.md) Phase 1c) | ~~Declarative guided tours with zero custom JS — v0.4.2 headline feature~~ | v0.4.2 |
| ~~**P1**~~ | ~~Scaffold `DEBUG=False` default + `.env.example`~~ ✅ (#637) | ~~Security-adjacent carry-over; fails-safe default complements A014 static check~~ | v0.4.2 |
| ~~**P1**~~ | ~~Defer `reinitAfterDOMUpdate` for pre-rendered mount~~ ✅ (#619) | ~~Visible layout-flash bugfix carried over from v0.4.1~~ | v0.4.2 |
| ~~**P3**~~ | ~~Dependabot batch carry-over (v0.4.2)~~ ✅ | ~~Vitest/jsdom/tokio/indexmap/etc. — single "ci: bump deps" PR~~ | v0.4.2 |
| ~~**P1**~~ | ~~Private `_` attributes wiped between WebSocket events (#627)~~ ✅ | ~~Core state management broken — any `_private` attr is lost after each event~~ | v0.4.2 |
| ~~**P1**~~ | ~~Pre-rendered WS reconnect drops `_private` attributes (#611)~~ ✅ | ~~State loss on reconnect after HTTP GET pre-render — related to #627~~ | v0.4.2 |
| ~~**P1**~~ | ~~VDOM patcher calls element methods on text nodes (#622)~~ ✅ | ~~`setAttribute`/`appendChild` crash on `#text` nodes — breaks conditional rendering~~ | v0.4.2 |
| ~~**P1**~~ | ~~`as_live_field()` ignores `widget.attrs` (#683)~~ ✅ | ~~Form fields lose `type`, `placeholder`, `pattern` — forms DX broken~~ | v0.4.2 |
| ~~**P2**~~ | ~~`form.cleaned_data` Python types serialized to null (#628)~~ ✅ | ~~`date`, `Decimal`, `UUID` in cleaned_data become `null` in public state~~ | v0.4.2 |
| ~~**P0**~~ | ~~`{% csrf_token %}` renders `CSRF_TOKEN_NOT_PROVIDED` in Rust engine (#696)~~ ✅ | ~~Poisons client.js CSRF lookup — HTTP fallback always 403~~ | v0.4.3 |
| ~~**P0**~~ | ~~HTTP fallback replaces page with logged-out render (#705)~~ ✅ | ~~`dj-submit`/`dj-click` POST loses session context — page goes blank~~ | v0.4.3 |
| ~~**P1**~~ | ~~WebSocket 404 with django-tenants (#706)~~ | ~~Nginx config issue, not framework bug — closed~~ | v0.4.3 |
| ~~**P1**~~ | ~~Rust engine HTML-escapes content in `<script>` tags (#707)~~ | ~~By design — `\|safe` and `\|json_script` handle this — closed~~ | v0.4.3 |
| ~~**P2**~~ | ~~Wrap HTTP fallback context cleanup in try/finally (#711)~~ ✅ | ~~Tech-debt from PR #710 review — exception safety~~ | v0.4.3 |
| ~~**P2**~~ | ~~Add regression test for HTTP fallback auth (#712)~~ ✅ | ~~Tech-debt from PR #710 review — missing test coverage~~ | v0.4.3 |
| ~~**P2**~~ | ~~Rust renderer: honor Django DATE_FORMAT settings (#713)~~ ✅ | ~~`\|date` filter ignores Django settings~~ | v0.4.3 |
| ~~**P1**~~ | ~~Incremental Rust state sync skips derived context vars (#703)~~ ✅ | ~~Already fixed in 94d37692 + 97f7b7aa — `_collect_sub_ids` cascades detection~~ | v0.4.3 |
| ~~**P1**~~ | ~~Rust `\|date` filter doesn't work on DateField (#719)~~ ✅ | ~~Only works on DateTimeField — NaiveDate fallback added~~ | v0.4.3 |
| ~~**P2**~~ | ~~HTML-escape CSRF token value in renderer.rs (#715)~~ ✅ | ~~Manual escape chain added in PR #721~~ | v0.4.3 |
| ~~**P2**~~ | ~~Log warning for bare `except` in rust_bridge.py (#716)~~ ✅ | ~~Logging with exc_info added in PR #721~~ | v0.4.3 |
| ~~**P2**~~ | ~~Unify GET/POST context processor pattern (#717)~~ ✅ | ~~`_processor_context` context manager in PR #721~~ | v0.4.3 |
| ~~**P2**~~ | ~~Python integration test for DATE_FORMAT injection (#718)~~ ✅ | ~~4 tests in PR #721~~ | v0.4.3 |
| ~~**P3**~~ | ~~Use `filters::html_escape()` for CSRF token (#722)~~ ✅ | ~~Deduplicated in PR #727~~ | v0.4.3 |
| ~~**P3**~~ | ~~Move contextmanager import to module level (#723)~~ ✅ | ~~Fixed in PR #727~~ | v0.4.3 |
| ~~**P3**~~ | ~~Wire `_processor_context` into GET path or fix docstring (#724)~~ ✅ | ~~Docstring fixed in PR #727~~ | v0.4.3 |
| ~~**P3**~~ | ~~Add negative test for `\|date` filter (#725)~~ ✅ | ~~4 negative tests in PR #727~~ | v0.4.3 |
| ~~**P2**~~ | ~~Document `\|date` filter Django compatibility gaps (#726)~~ ✅ | ~~Doc comment added in PR #727~~ | v0.4.3 |
| ~~**P1**~~ | ~~Cache VDOM subtrees for `dj-update="ignore"` sections~~ ✅ | ~~Rust serialize 5.8ms→0.7ms, PR #735~~ | v0.4.5 |
| ~~**P2**~~ | ~~Skip `to_html()` for unchanged VDOM subtrees~~ ✅ | ~~Solved by cached_html in PR #735~~ | v0.4.5 |
| ~~**P2**~~ | ~~Reduce Python→Rust serialization overhead~~ ✅ | ~~Fast path for primitives, PR #736~~ | v0.4.5 |
| ~~**P3**~~ | ~~WebSocket close race on TurboNav (#732)~~ ✅ | ~~Fixed in PR #734~~ | v0.4.5 |
| ~~**P1**~~ | ~~Per-node template dependency map (#737 phase 1)~~ ✅ | ~~Foundation for partial render — compute which context vars each template node uses, PR #738~~ | v0.4.5 |
| ~~**P1**~~ | ~~Changed keys bridge Python→Rust (#737 phase 2)~~ ✅ | ~~Pass _changed_keys to Rust so it knows which context vars changed, PR #738~~ | v0.4.5 |
| ~~**P0**~~ | ~~Partial template render + VDOM splice (#737 phase 3)~~ ✅ | ~~Skip unchanged nodes, parse only changed fragments — template render 1.4ms→0.1ms, PR #738~~ | v0.4.5 |
| ~~**P2**~~ | ~~Lazy context via dependency map (#737 phase 4)~~ ✅ | ~~Investigation: already optimized — incremental sync only sends changed keys, SafeString scan skips unchanged~~ | v0.4.5 |
| ~~**P0**~~ | ~~Extends inheritance resolution caching (#737 phase 3b)~~ ✅ | ~~OnceLock on Template for resolved nodes — extends templates use partial render, Rust 14ms→0.02ms~~ | v0.4.5 |
| ~~**P1**~~ | ~~Text-only VDOM fast path (#737 phase 3b)~~ ✅ | ~~Skip html5ever + diff for text changes — parse 12ms→0.001ms, in-place VDOM mutation~~ | v0.4.5 |
| ~~**P2**~~ | ~~`set()` not JSON-serializable as public state (#626)~~ ✅ | ~~`set` in view state crashes serialization — common Python type~~ | v0.4.2 |
| ~~**P2**~~ | ~~`dict` state deserialized as `list` after Rust sync (#612)~~ ✅ | ~~Round-trip through Rust state sync corrupts dict → list~~ | v0.4.2 |
| ~~**P2**~~ | ~~VDOM patcher should handle `autofocus` on inserted elements (#617)~~ ✅ | ~~Dynamically inserted inputs don't receive focus even with `autofocus` attr~~ | v0.4.2 |
| ~~**P2**~~ | ~~Debug panel SVG attributes double-escaped (#613)~~ ✅ | ~~`viewBox`, `path d` attributes rendered garbled in the debug toolbar~~ | v0.4.2 |
| ~~**P3**~~ | ~~docs: `data-*` attribute naming convention undocumented (#623)~~ ✅ | ~~How `data-foo-bar` maps to `foo_bar` event params — every new user asks~~ | v0.4.2 |
| ~~**P3**~~ | ~~chore: reduce system check noise — T002, V008, C003 (#603)~~ ✅ | ~~Noisy checks on every `manage.py` invocation annoy developers~~ | v0.4.2 |
| ~~**P1**~~ | ~~TutorialMixin `__init__` not called when listed after LiveView (#691)~~ ✅ | ~~Django's `View.__init__` breaks `super()` chain — mixin silently uninitialised~~ | v0.4.2 |
| ~~**P1**~~ | ~~`@background` silently drops `async def` handlers (#692)~~ ✅ | ~~Coroutine returned but never awaited — any async background handler is dead~~ | v0.4.2 |
| ~~**P1**~~ | ~~`push_commands` in `@background` tasks never flush until task ends (#693)~~ ✅ | ~~Push events queue up but don't reach client mid-task — tours show nothing~~ | v0.4.2 |
| ~~**P1**~~ | ~~`get_context_data` includes non-serializable class attrs, corrupting state (#694)~~ ✅ | ~~MRO walker adds class attrs to context; serializer converts to strings~~ | v0.4.2 |
| ~~**P1**~~ | ~~`@background` should natively support `async def` handlers (#697)~~ ✅ | ~~Coroutine detection is a fragile workaround — decorator should handle it properly~~ | v0.4.2 |
| ~~**P2**~~ | ~~`_flush_pending_push_events` callback not wired on WS reconnect (#698)~~ ✅ | ~~Push commands in background tasks may silently queue after reconnect~~ | v0.4.2 |
| ~~**P3**~~ | ~~docs: tutorial bubble must be outside `dj-root` (#699)~~ ✅ | ~~Morphdom recovery wipes bubble if inside LiveView container — undocumented~~ | v0.4.2 |
| ~~**P2**~~ | ~~push_commands-only handlers should auto-skip VDOM re-render (#700)~~ ✅ | ~~Unnecessary re-renders cause patch failures + morphdom recovery during tours~~ | v0.4.2 |
| ~~**P1**~~ | ~~Derived context vars stale under incremental Rust sync (#703)~~ ✅ | ~~`id()` optimization skips sub-objects of mutated dicts — templates render stale data~~ | v0.4.2 |
| ~~**P2**~~ | ~~Fold `djust-auth` + `djust-tenants` into core ([ADR-007](docs/adr/007-package-taxonomy-and-consolidation.md) Phase 1)~~ ✅ Shipped — auth/tenants folded into core; `auth`/`tenants` extras in pyproject.toml (ADR-007) | ~~Eliminate theoretical-audience package fragmentation; extras pattern + compat shim~~ | ~~v0.5.0~~ |
| ~~**P2**~~ | ~~Fold `djust-theming` into core ([ADR-007](docs/adr/007-package-taxonomy-and-consolidation.md) Phase 2)~~ ✅ Shipped in v0.5.0 (PR #772) | ~~Unified CSS/theming story with core; compat shim for plain-Django users~~ | ~~v0.5.1~~ |
| ~~**P2**~~ | ~~Fold `djust-components` into core ([ADR-007](docs/adr/007-package-taxonomy-and-consolidation.md) Phase 3)~~ ✅ Shipped in PR #773 — `djust[components]` extra (ADR-007 Phase 3) | ~~Largest fold — 64K LOC — dedicated release window in v0.5.2~~ | ~~v0.5.2~~ |
| **P3** | Strip `examples/demo_project` to a test harness (move to `tests/test_project/`) | Stops pretending the repo has a demo; real starter is `djust-scaffold`. See `docs/plans/strip-demo-project-to-test-harness.md` | v0.5.2 |
| ~~**P2**~~ | ~~Consolidation sunset — remove compat shims ([ADR-007](docs/adr/007-package-taxonomy-and-consolidation.md) Phase 4)~~ ✅ **Shipped v0.6.0 (PR #971)** — Path A (tag-only sunset). All 5 sibling repos tagged `v99.0.0`. djust core ships `djust[auth]` / `djust[tenants]` / `djust[theming]` / `djust[components]` / `djust[admin]` extras. Migration guide at `docs/website/guides/migration-from-standalone-packages.md`. | ~~v0.6.0~~ |
| **P1** | `broadcast_commands` + multi-user sync ([ADR-002](docs/adr/002-backend-driven-ui-automation.md) Phase 4) | Instructor → students UI sync in a single primitive; novel for Python frameworks | v0.5.x |
| **P1** | Consent envelope for remote control ([ADR-005](docs/adr/005-consent-envelope-for-remote-control.md)) | Security-critical primitive for support handoffs, accessibility caregivers, AI assist | v0.5.x |
| **P0** | `AssistantMixin` + LLM provider abstraction ([ADR-002](docs/adr/002-backend-driven-ui-automation.md) Phase 5, [ADR-003](docs/adr/003-llm-provider-abstraction.md), [ADR-004](docs/adr/004-undo-for-llm-driven-actions.md)) | Voice/chat-driven djust apps; market window is ~12 months; largest revenue angle | v0.5.x |
| **P0** | AI-generated UIs with capture-and-promote ([ADR-006](docs/adr/006-ai-generated-uis-with-capture-and-promote.md)) | "User builds an app with an LLM" — v0.6.0 headline feature; lossless export to Python | **v0.6.1** (deferred from v0.6.0rc1) |
| ~~**P1 ⭐**~~ | ~~**Auto-generated HTTP API from `@event_handler`** ([ADR-008](docs/adr/008-auto-generated-http-api-from-event-handlers.md))~~ ✅ Shipped in PR #835 — ADR-008, v0.5.1 headline (`expose_api=` in decorators.py) | ~~**v0.5.1 headline feature (pulled forward from v0.7.0).** Opt-in `expose_api=True` turns handlers into `POST /djust/api/<view>/<handler>/` endpoints with OpenAPI schema — unlocks mobile, S2S, CLI, and AI-agent callers without duplicating logic. Transport adapter over the existing handler stack (same coercion, permissions, rate limiter) → manifesto principle #4 preserved.~~ | ~~v0.5.1~~ |
| ~~**P1**~~ | ~~3 pre-existing main test failures (#935)~~ ✅ Resolved — #935 closed-completed | ~~`test_api_response`, `test_observability_eval_handler`, `test_observability_reset_view` — failing on main, surfaced during PR #924~~ | ~~v0.5.2~~ |
| ~~**P1**~~ | ~~FormArrayNode drops inner template content (#930)~~ ✅ Shipped in PR #939 | ~~Latent bug — `{% form_array %}inner{% endform_array %}` silently loses markup~~ | ~~v0.5.2~~ |
| ~~**P1**~~ | ~~tag_input missing `name=` attribute (#932)~~ ✅ Resolved — #932 closed-completed | ~~Form submissions silently drop field values~~ | ~~v0.5.2~~ |
| ~~**P1**~~ | ~~Audit all HttpResponseRedirect sites (#921)~~ ✅ Resolved — #921 closed-completed | ~~`url_has_allowed_host_and_scheme` coverage — close open-redirect category~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~Drop redundant `ch == ' '` in sanitize_for_log (#914)~~ ✅ Resolved — #914 closed-completed | ~~1-line simplification; ASCII space is printable~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~gallery/registry.py dead discover_* path (#933)~~ ✅ Resolved — #933 closed-completed | ~~`get_gallery_data` never consumes discovery results~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~add javascript: + HTTPS-downgrade + path-traversal edge tests (#922)~~ ✅ Resolved — #922 closed-completed | ~~Test coverage gaps flagged in PR #920 review~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~10 py-format-drift files (#915)~~ ✅ Resolved — #915 closed-completed | ~~Pre-existing ruff-format drift; bulk reformat~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~dj-remove teardown dedupe via _teardownState (#900)~~ ✅ Shipped in commit b9746987 | ~~Code-quality refactor; Stage 11 nit from PR #898~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~dj-remove 2-token-form debug warn (#901)~~ ✅ Shipped in commit b9746987 | ~~Silent fall-through on malformed spec; debug-only warn~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~dj-transition-group reduce 700ms test wallclock (#905)~~ ✅ Shipped in PR #942 | ~~Override `dj-remove-duration=50` in the integration test~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~dj-transition-group nested-group regression test (#906)~~ ✅ Shipped in PR #942 | ~~Verify inner groups install independently~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~dj-transition parser reject comma/paren separators (#886)~~ ✅ Shipped in PR #941 | ~~Input validation; avoid silent coercion~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~dj-transition fallback timer vs detached element (#887)~~ ✅ Resolved — #887 closed-completed | ~~Timer fires against node already removed from DOM~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~dj-transition stabilize transitionend-dispatch tests (#888)~~ ✅ Resolved — #888 closed-completed | ~~2 tests skipped in PR #885 — fix under vitest parallel load~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~dj-mutation test for pre-debounce removal (#882)~~ ✅ Resolved — #882 closed-completed | ~~Assert no CustomEvent fires when element removed before debounce~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~dj-mutation/sticky-scroll observer misses attr removal (#879)~~ ✅ Shipped in PR #943 | ~~Root observer doesn't re-scan when attribute removed on kept element~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~dj-sticky-scroll document scroll-to-bottom install behavior (#881)~~ ✅ Resolved — #881 closed-completed | ~~Unconditional on install — explicit doc~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~dj-track-static document Map-vs-WeakMap choice (#880)~~ ✅ Resolved — #880 closed-completed | ~~`39-dj-track-static.js` — explain non-weak reference~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~UploadMixin schema-changed saved-configs replay (#892)~~ ✅ Shipped in PR #944 | ~~Defensive replay when allow_upload kwargs shift between versions~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~_restore_listen_channels vs _assert_same_loop (#896)~~ ✅ Shipped in PR #944 | ~~Cross-loop restore interaction — verify no AssertionError~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~ADR for mixin-side-effect replay pattern (#897)~~ ✅ Shipped in PR #944 | ~~Document the `_restore_*` pattern formally~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~CodeQL MaD model for sanitize_for_log (#934)~~ ✅ Shipped in PR #945 | ~~Teach CodeQL the custom sanitizer — close FP class~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~Automate CHANGELOG test-count validation (#908)~~ ✅ Shipped in PR #945 | ~~Pre-commit hook or make target; 3 retros flagged drift~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~codeql-triage.sh script (#916)~~ ✅ Shipped in PR #945 | ~~Dump alerts as markdown triage table~~ | ~~v0.5.2~~ |
| ~~**P2**~~ | ~~Audit open-ended dep ceilings (#910)~~ ✅ Shipped in PR #946 | ~~`requests>=2.28`, `markdown>=3.0` etc. — add upper bounds~~ | ~~v0.5.2~~ |
| ~~**P3**~~ | ~~Variable-height virtual-list items via ResizeObserver (#797)~~ ✅ Shipped in PR #947 | ~~~200 LOC; extends virtual-list to variable row heights~~ | ~~v0.5.x~~ |
| ~~**P3**~~ | ~~Ship final standalone package compat shims (#778)~~ ✅ Shipped in commit b8995e6c | ~~djust-auth/tenants/theming/components final PyPI releases~~ | ~~v0.6.0~~ |
| ~~**P1**~~ | ~~`djust.A010` check recognize proxy-trusted deployments (#890)~~ ✅ Shipped in PR #957 | ~~AWS ALB / L7-LB deployments need `ALLOWED_HOSTS=['*']`; current check forces silencing workaround~~ | ~~v0.5.7~~ |
| ~~**P1**~~ | ~~`LiveView.get_state()` filter framework-internal attrs (#762)~~ ✅ Shipped in commit 0c054792 | ~~~30 framework attrs leak into state_sizes + reactive-state debug payloads~~ | ~~v0.5.7~~ |
| ~~**P2**~~ | ~~Pre-signed S3 PUT URLs — client-direct upload (#820)~~ ✅ Shipped in commit fbaaf1b7 | ~~Bypass djust for large uploads; djust only signs URL + observes completion~~ | ~~v0.5.7~~ |
| ~~**P2**~~ | ~~Resumable uploads across WS disconnects (#821)~~ ✅ Shipped in PR #959 | ~~Client-side byte tracking + Redis MPU state; Phoenix 1.0 pattern~~ | ~~v0.5.7~~ |
| ~~**P2**~~ | ~~First-class GCS + Azure Blob UploadWriter subclasses (#822)~~ ✅ Resolved — #822 closed-completed | ~~`djust.contrib.uploads.gcs` / `azure`; optional extras~~ | ~~v0.5.7~~ |
| ~~**P1**~~ | ~~NameError on module load — `DjustFileChangeHandler` references undefined `FileSystemEventHandler` when `watchdog` is not installed (#994)~~ ✅ Shipped in PR #998 | ~~Breaks `manage.py check` in any production install without the `[dev]` extra — latent since ≥v0.5.4rc1, surfaced v0.7.0rc1~~ | ~~v0.7.2~~ |
| ~~**P1**~~ | ~~Rust renderer ignores `__str__` key in serialized model dicts — renders literal `[Object]` (#968)~~ ✅ Shipped in PR #999 | ~~Asymmetry with Django template semantics: `{{ obj }}` should call `__str__`, the dict already carries `"__str__"` from `_serialize_model_safely`, Rust just doesn't consume it~~ | ~~v0.7.2~~ |
| ~~**P2**~~ | ~~docs: prominent `key_template` convention for `s3_events` UUID extraction (#964)~~ ✅ Shipped in PR #1000 | ~~Silent `upload_id` fallback when key doesn't match UUID-prefix shape; doc + debug-warn~~ | ~~v0.7.2~~ |
| ~~**P2**~~ | ~~tooling: weekly real-cloud CI matrix job for S3 / GCS / Azure upload writers (#963)~~ ✅ Shipped in PR #1001 | ~~All v0.5.7 writer tests mock SDKs; weekly happy-path integration run~~ | ~~v0.7.2~~ |
| ~~**P2**~~ | ~~feat: inline radio buttons in forms (#991)~~ ✅ Shipped in PR #1007 | ~~Segmented controls / filter pills / Yes-No — common LiveView UX; API TBD (form-level flag vs widget attr vs template variant)~~ | ~~v0.7.2~~ |
| ~~**P2**~~ | ~~policy: decide breaking rename of framework-internal attrs to `_*` prefix (#962)~~ ✅ **Closed without code in v0.7.2** — [ADR-012](docs/adr/012-framework-internal-attrs-filter-vs-rename.md) documents the decision: keep the `_FRAMEWORK_INTERNAL_ATTRS` filter (shipped #762), do NOT rename. Rename would break every user view reading `self.login_required` / `self.template_name` without net defense-in-depth benefit. | ~~v0.7.2~~ |
| ~~**P1**~~ | ~~`djust.C011` doesn't catch stale/placeholder `output.css` (#1003)~~ ✅ Shipped in PR #1008 | ~~`_check_missing_compiled_css` only tests `os.path.exists` — a committed placeholder passes; site serves without Tailwind utilities silently~~ | ~~v0.7.3~~ |
| ~~**P1**~~ | ~~`djust.A070` false positive on `{% verbatim %}`-wrapped `dj_activity` examples (#1004)~~ ✅ Shipped in PR #1014 | ~~A070 scans template source as raw text and fires on docs/marketing examples wrapped in `{% verbatim %}`~~ | ~~v0.7.3~~ |
| ~~**P2**~~ | ~~`djust_theming.W001` should only contrast-check the active pack (#1005)~~ ✅ Shipped in PR #1015 | ~~65+ built-in packs produce hundreds of warnings on every `manage.py check` — bad S/N ratio means real warnings get ignored~~ | ~~v0.7.3~~ |
| ~~**P2**~~ | ~~py3.14 timing-sensitive CI flake class (#1016)~~ ✅ Shipped in PR #1021 | ~~`test_hotreload_slow_patch_warning` + `test_broadcast_latency_scales[10]` flake on py3.14 only — pick per-runner tolerance / `@flaky(reruns=2)` / non-required matrix slot~~ | ~~v0.7.4~~ |
| ~~**P2**~~ | ~~docs: `_FRAMEWORK_INTERNAL_ATTRS` PR-checklist reminder (#1017)~~ ✅ Shipped in commit 6b20da67 | ~~ADR-012 mitigation — one bullet in `PULL_REQUEST_CHECKLIST.md`~~ | ~~v0.7.4~~ |
| ~~**P2**~~ | ~~docs: "misleading existing tests" pattern note (#1018)~~ ✅ Resolved — #1018 closed-completed | ~~One paragraph in `PULL_REQUEST_CHECKLIST.md` — when fixing a check, audit existing tests whose fixtures exemplify the broken behavior~~ | ~~v0.7.4~~ |
| ~~**P2**~~ | ~~docs: whitespace-preserving redaction pattern in check-authoring guide (#1019)~~ ✅ Resolved — #1019 closed-completed | ~~New section documenting the `_strip_verbatim_blocks` pattern as canonical reference for line-number-aware regex scanners~~ | ~~v0.7.4~~ |
| ~~**P2**~~ | ~~docs: scope-decision helper extraction pattern in check-authoring guide (#1020)~~ ✅ Resolved — #1020 closed-completed | ~~New section documenting `_contrast_check_scope` / `_presets_to_check` as canonical reference for config-driven check scope~~ | ~~v0.7.4~~ |
| ~~**P1**~~ | ~~Bisect 6 flaky tests that fail in full pytest run, pass in isolation (#1134)~~ ✅ Shipped in PR #1159 | ~~Every PR pays a ~30s skip-marker tax on full-suite runs; root cause is a polluting test mutating global state (Django settings / Channels registry / Redis mock). Bisect first, fix the polluter — unblocks the pre-push hook for every future PR.~~ | ~~v0.9.1~~ |
| ~~**P1**~~ | ~~Rust template renderer rejects project-defined `register.filter` (#1121)~~ ✅ Shipped in PR #1161 | ~~Real bug, surfaced post-v0.9.0 — projects that register custom filters via the Django registry don't see them in the Rust path. Asymmetry with the Python engine; same shape as the v0.7.2 `__str__` fix (#968).~~ | ~~v0.9.1~~ |
| ~~**P2**~~ | ~~A075 system check — sticky+lazy template scan (#1146)~~ ✅ Shipped in PR #1163 | ~~ADR-015 §"Deferred from PR-B". Catch `{% live_render sticky=True lazy=True %}` collision at startup, not template-render time. ~80 LoC + tests.~~ | ~~v0.9.1~~ |
| ~~**P2**~~ | ~~CSP-nonce-aware activator script for `<dj-lazy-slot>` fills (#1147)~~ ✅ Shipped in PR #1163 | ~~ADR-015 §"Deferred from PR-B". Sites with strict CSP need the framework to thread the request CSP nonce through `live_tags.py` + `50-lazy-fill.js` so inline activators match the document policy.~~ | ~~v0.9.1~~ |
| ~~**P2**~~ | ~~Rust template engine `{% live_render %}` lazy=True parity (#1145)~~ ✅ Shipped in PR #1166 | ~~Surfaced in PR #1138 integration tests — production users on the Rust path can't use `lazy=True`. Port the Django implementation to a Rust tag handler in `crates/djust_templates/`.~~ | ~~v0.9.1~~ |
| ~~**P2**~~ | ~~Replay handler argument validation — defense-in-depth (#1148)~~ ✅ Shipped in PR #1164 | ~~PR #1142 follow-up. Augment `replay_event` to validate `event_name` against `view._djust_event_handlers` registry rather than the bare underscore-prefix guard, limiting replay to actual handlers.~~ | ~~v0.9.1~~ |
| ~~**P2**~~ | ~~Theming cookie namespace to prevent cross-project bleed on localhost (#1158)~~ ✅ Shipped in PR #1168 | ~~Follow-up to closed-as-workaround #1013. Cookies are domain-scoped, not port-scoped — multiple djust projects on `localhost:80xx` share `djust_theme*` cookies and overwrite each other. Add `LIVEVIEW_CONFIG['theme']['cookie_namespace']` setting; namespaced reads/writes with fallback to legacy unprefixed names.~~ | ~~v0.9.1~~ |
| ~~**P3**~~ | ~~Descriptor-pattern component time-travel verification test (#1150)~~ ✅ Shipped in PR #1164 | ~~PR #1141 Stage 11 deferral. End-to-end test that constructs a view with a class-level `LiveComponent.descriptor()` and asserts capture+restore preserves the component's state. Locks in the `_COMPONENT_INTERNAL_ATTRS` defense layer.~~ | ~~v0.9.1~~ |
| ~~**P3**~~ | ~~`markdown` package missing from default test env (#1149)~~ ✅ Shipped in PR #1164 | ~~Carryover from v0.8.7 retro. Add to dev-dependencies or mark dependent tests with `pytest.importorskip("markdown")`.~~ | ~~v0.9.1~~ |
| ~~**P3**~~ | ~~data_table row-level navigation — `row_click_event` / `row_url` (#1111)~~ ✅ Shipped in PR #1119 | ~~Feat slot — common UX pattern for click-to-detail. Decide: handler attribute on `<tr>` vs URL builder, accessibility (Enter/Space, role=button), default-prevent for nested controls.~~ | ~~v0.9.1~~ |
| ~~**P2**~~ | ~~Pipeline template canonicalization (#1173 + #1174)~~ ✅ Shipped in PR #1176 | ~~Add two-commit shape (impl+tests / docs+CHANGELOG) as a Stage 9 boundary in `.pipeline-templates/feature-state.json` + `.pipeline-templates/bugfix-state.json`; add "3 clean full-suite runs" verification gate in Stage 6 for pollution-class fixes.~~ | ~~v0.9.2~~ |
| ~~**P2**~~ | ~~CSP-strict defaults canonicalization (#1175)~~ ✅ Shipped in PR #1178 | ~~CLAUDE.md + `docs/PULL_REQUEST_CHECKLIST.md` + `docs/website/guides/security.md` addition documenting "external static JS module + auto-bind on marker class" as the canonical CSP-friendly pattern for new client-side framework code. v1.0 readiness.~~ | ~~v0.9.2~~ |
| ~~**P2**~~ | ~~Custom filter bridge polish (#1162)~~ ✅ Shipped in PR #1179 | ~~6 sub-items from PR #1161 Stage 11 review: hot-path Mutex perf via `AtomicBool` short-circuit, hardcoded autoescape consultation, weak negative-case test tightening, drop unused `custom_filter_exists`, fixture isolation, silent async filter handling. All in `crates/djust_templates/`.~~ | ~~v0.9.2~~ |
| ~~**P3**~~ | ~~Test/dev-env hygiene group (#1160 + #1165)~~ ✅ Shipped in PR #1181 | ~~Tighten `test_redis_serialization_performance` perf bound or soften docstring (#1160). Add `caplog` assertions for #1148 replay rejection logging + descriptor auto-promotion gap doc + `scripts/check-dev-env-imports.py` (#1165).~~ | ~~v0.9.2~~ |
| ~~**P3**~~ | ~~Tag registry test isolation + sidecar bridge extension (#1167)~~ ✅ Shipped in PR #1182 | ~~Pre-existing test-isolation flake in `tests/unit/test_assign_tag.py` (after `test_tag_registry.py` leaks a `broken` handler) — tighten teardown with autouse fixture. Plus extend `call_handler_with_py_sidecar` pattern to block-tag and assign-tag handlers for symmetry with custom-tag handlers (mechanical follow-up to PR #1166).~~ | ~~v0.9.2~~ |
| ~~**P3**~~ | ~~Cookie namespace polish (#1169)~~ ✅ Shipped in PR #1183 | ~~4 sub-items from PR #1168 Stage 11 review: empty-namespaced-cookie defeats fallback (`_read('') or None` masks empty case), no validation on namespace value (whitespace/`=`/`;` produces malformed cookies), no JSDOM test for the WRITE side of `theme.js`, legacy unprefixed cookie persists indefinitely after migration.~~ | ~~v0.9.2~~ |
| ~~**P3**~~ | ~~data_table row navigation polish (#1171)~~ ✅ Shipped in PR #1184 | ~~3 sub-items from PR #1170 Stage 11 review: missing `<details>`/`<summary>`/`<option>` from nested-control selector, refactor `window.__djustRowClickNavigate` test-hook into the namespaced exports, add Python-side allowlist regression test.~~ | ~~v0.9.2~~ |
| ~~**P1**~~ | ~~happy-dom + undici WebSocket unhandled errors in `tests/js/sw_advanced.test.js` (#1186)~~ ✅ Shipped in PR #1187 | ~~Blocks `/djust-release 0.9.0rc3` pre-flight: `make test` exits non-zero with 3 unhandled `WebSocket.dispatchEvent` errors. CI's vitest config silently swallows these; local `make test` surfaces them. All actual tests pass. Filter in vitest.config OR stub WebSocket constructor in test setup.~~ | ~~v0.9.3~~ |
| ~~**P2**~~ | ~~Vitest unhandled-rejection in `tests/js/view-transitions.test.js` (#1152)~~ ✅ Shipped in PR #1187 | ~~Sibling issue to #1186: non-deterministic `EnvironmentTeardownError` during the test's own teardown phase. Same class (test-environment WebSocket / async-callback interop). v0.9.0 retro Action Tracker #178.~~ | ~~v0.9.3~~ |
| ~~**P2**~~ | ~~`asyncio.as_completed._wait_for_one` warning suppression in `tests/integration/test_chunks_overlap.py` (#1153)~~ ✅ Shipped in PR #1187 | ~~Python-side analog to #1186/#1152: `DeprecationWarning: There is no current event loop` under teardown. Filter locally OR fix `_cancel_pending` lifecycle in `arender_chunks`. v0.9.0 retro Action Tracker #179.~~ | ~~v0.9.3~~ |

---

## Completed

### Core Framework (Stable)

- Rust-powered template engine (10-100x faster than Django's Python engine)
- Sub-millisecond VDOM diffing with DOM morphing
- WebSocket real-time communication via Django Channels
- HTTP fallback for environments without WebSocket support
- Django Forms integration with real-time field validation
- Two-tier component system (Component + LiveComponent)
- Redis state backend for horizontal scaling
- Hot reload for development (file watcher + WS broadcast)
- Debug panel (`Ctrl+Shift+D`) with event history, VDOM patches, state inspection, network tab
- System checks (`manage.py djust_check`) and security audit (`manage.py djust_audit`)
- All 57 Django built-in template filters supported in Rust engine
- `{% url %}` tag with arguments (including inside `{% for %}` loops)
- MCP server for AI-assisted development
- TurboNav integration with documented contract and guards
- WebSocket security hardening (rate limiting, per-IP connection limits, message size checks, error disclosure prevention)
- Keyed VDOM diff with LIS optimization (`dj-key` / `data-key`), proptest/fuzzing coverage
- `dj-confirm` attribute — browser confirmation dialog before event execution
- JIT serialization for M2M, nested dicts, `@property`
- File modularization: `client.js`, `live_view.py`, `websocket.py`, `state_backend.py`, `template_backend.py` all split into focused modules

### State Management Decorators (Phases 1-5)

All state management features are production-ready:

- `@debounce` — Reduce server requests by waiting for input to settle
- `@throttle` — Rate-limit event handlers with leading/trailing edge control
- `@loading` — Automatic loading states with configurable UI feedback
- `@cache` — Client-side LRU caching with TTL for idempotent operations
- `@client_state` — Reactive state bus for cross-component state sharing
- `@optimistic` — Optimistic UI updates with automatic rollback on error
- `DraftModeMixin` — Draft/discard/publish flow with localStorage persistence

**Result**: 87% code reduction compared to equivalent manual JavaScript.

### Real-Time Collaboration (Phase 6, partial)

- Presence tracking (who's online, idle detection)
- Broadcasting (pub/sub messaging across LiveView instances)
- Live indicators (typing, user count)
- Collaborative notepad example app

### v0.3.0 "Phoenix Rising"

- Progressive Web App support with offline-first implementation, service worker integration, 8 PWA template tags
- Multi-tenant architecture with flexible tenant resolution, automatic data isolation, tenant-aware state backends
- 114 new tests (53 PWA, 61 multi-tenant)

### v0.3.6–v0.3.8rc1

- File uploads over binary WebSocket frames with chunked transfer, drag-and-drop zones, client-side image preview, progress tracking, magic-byte MIME validation, auto-upload, extension/MIME filtering (`UploadMixin`, `allow_upload()`, `consume_uploaded_entries()`)
- Server-Sent Events (SSE) fallback transport — same message interface as WebSocket, works in environments that block WS
- `live_session()` URL routing — groups URL patterns into shared WebSocket connections with route map injection for client-side `live_redirect`
- `StreamingMixin` for token-by-token partial DOM updates (LLM response streaming) with 60fps batching
- `dj-patch` on `<select>` and `<input>` elements — WebSocket `url_change` instead of full page reload
- FormMixin serialization fix for `ModelForm` over WebSocket, `model_pk`/`model_label` for re-hydration
- Debug toolbar: state size breakdown (memory + serialized bytes), TurboNav persistence, search in Network/State tabs
- `dj-hook` re-initialization after VDOM patching
- VDOM version sync improvements, multi-tab cache key fix (`request.path`), canvas `width`/`height` preservation during morph
- `djust-deploy` CLI for deployment automation
- `model.id` returns native type (not string) — breaking change in v0.3.6

---

## In Progress

### Stability & Correctness

Active bugs being fixed before expanding feature scope:

| Issue | Description | Status |
|-------|-------------|--------|
| [#560](https://github.com/johnrtipton/djust/issues/560) | Tick auto-refresh causes VDOM version mismatch, dropping user events | Open |
| [#559](https://github.com/johnrtipton/djust/issues/559) | VDOM patching fails when `{% if %}` blocks add/remove DOM elements | Open |
| [#561](https://github.com/johnrtipton/djust/pull/561) | WS cache key collision, canvas morph clear, dj-patch navigation | PR open |

### Rust Template Engine Parity

Closing the remaining gaps between the Rust engine and Django's Python engine:

| Gap | Impact | Workaround |
|-----|--------|------------|
| Model attribute access (`.field_name`) | High | Convert models to dicts in context |
| `"` not escaped to `&quot;` in attributes | Medium | Use hidden `<pre>` + JS `.textContent` |
| Custom `{% load %}` template tags | Medium | Write raw HTML with correct CSS classes |
| `request.path` not available | Low | Inject via context processor |

---

## Next Up

### Milestone: v0.4.0 — Stability & Core DX (Scope Trimmed)

*Goal:* Make djust reliable enough that developers don't hit surprising breakage in normal use. Fix the sharp edges that make new users bounce. *Scope intentionally trimmed from the previous 28-feature v0.4.0 — ship the must-haves, then iterate. JS Commands moved to v0.4.1.*

#### Critical Bug Fixes

**VDOM structural patching** (#559) ✅ — Fixed in PR #563. Comment node placeholders (`<!--dj-if-->`) are now included in client-side child index resolution (`getSignificantChildren`, `getNodeByPath`, `createNodeFromVNode`), matching the Rust VDOM's index computation. Conditional `{% if %}` blocks no longer break surrounding element patches.

**Event sequencing during ticks** (#560) ✅ — Fixed in PR #566. Render lock serializes tick/event operations; ticks yield to user events; client buffers tick patches during pending event round-trips; monotonic event ref for request/response matching.

**Focus preservation across re-renders** ✅ PR #564 (2026-03-18) — When the VDOM patches the DOM, focused elements lose focus and cursor position. This makes typing in forms feel broken when other parts of the page update. Fix: capture `document.activeElement`, selection range, and scroll position before patching; restore after. *Phoenix preserves focus automatically via `phx-update="ignore"` and morph internals; React preserves it via reconciliation. This is table-stakes for feeling like a real app.*

#### JS Commands (Biggest DX Gap)

**JS Commands (`dj.push`, `dj.show`, `dj.hide`, `dj.toggle`, `dj.addClass`, `dj.removeClass`, `dj.transition`, `dj.dispatch`, `dj.focus`, `dj.set_attr`, `dj.remove_attr`)** — This is the single biggest DX gap vs Phoenix LiveView. Phoenix's `JS` module lets developers chain client-side DOM manipulations that execute instantly without a server round-trip: show/hide modals, toggle classes, add transitions, dispatch custom events — all from template attributes. Currently, djust requires a server round-trip for every UI change, creating perceptible latency for simple interactions like opening a dropdown. Implementation: a `DJ` command builder (Python-side) that serializes to a JSON instruction set executed by the client JS. Commands must survive DOM patches (classes added by `dj.addClass` persist across re-renders).

```python
# Target API (Python-side, used in templates)
from djust import DJ

# In template:
# <button dj-click="{{ DJ.push('toggle_sidebar') | DJ.toggle('#sidebar') | DJ.toggle_class('active', '#btn') }}">
# Executes client-side instantly, THEN pushes event to server
```

#### Quick Wins (High impact, low effort)

**Connection state CSS classes** ✅ — Auto-apply `dj-connected` / `dj-disconnected` CSS classes to the body element based on WebSocket/SSE state. Phoenix does this with `phx-connected`/`phx-disconnected` — trivial to implement, big DX win for showing connection status without custom JS.

**`dj-confirm` attribute** — ✅ Already implemented in `09-event-binding.js`. Native browser confirmation dialog before executing an event.

**`dj-disable-with` attribute** ✅ — Automatically disable submit buttons and replace text during form submission. `<button type="submit" dj-disable-with="Saving...">Save</button>`. Prevents double-submit and provides instant visual feedback. Phoenix's `phx-disable-with` is one of its most-loved small features.

**`dj-key` attribute** — ✅ Already implemented. Keyed VDOM diff with LIS optimization.

**Window/document event scoping** ✅ — `dj-window-keydown`, `dj-window-scroll`, `dj-document-click` attributes for binding events to `window` or `document` rather than the element itself. Phoenix has `phx-window-*`. Essential for keyboard shortcuts, infinite scroll triggers, and click-outside-to-close patterns.

**`dj-debounce` / `dj-throttle` as HTML attributes** ✅ — Currently debounce/throttle only works as Python decorators on event handlers, applying the same delay to every caller. Phoenix allows per-element control: `<input dj-change="search" dj-debounce="300">` vs `<select dj-change="filter" dj-debounce="0">`. This is strictly more flexible — the Python decorator becomes the default, the attribute becomes the override. Implementation: client-side timer per element+event pair, ~50 lines of JS.

**`live_title` & document metadata** ✅ — Update `<title>` and `<meta>` tags from the server without a page reload. Phoenix's `live_title_tag` is trivial but surprisingly impactful — it enables unread counts, status indicators, and notification badges in browser tabs. React 19 went further with native document metadata support (title, link, meta hoisted to `<head>` automatically). API: `self.page_title = "Chat (3 unread)"` and `self.page_meta = {"description": "...", "og:image": "..."}` in any event handler, sent as a lightweight WS message that updates `document.title` and `<meta>` tags without a VDOM diff. The meta tag support is especially valuable for SPAs that need dynamic Open Graph tags for link previews. ~50 lines total.

**`dj-mounted` event** ✅ — Fire a server event when an element enters the DOM (after VDOM patch inserts it). Use cases: scroll-into-view for new chat messages, trigger data loading when a tab becomes active, animate elements on appearance. Phoenix has `phx-mounted`. Pairs naturally with `dj-remove` (exit event). Uses a WeakSet in `bindLiveViewEvents()` to detect newly-added elements after VDOM patches (not initial page load).

**`dj-click-away`** ✅ — Fire an event when the user clicks outside an element. `<div dj-click-away="close_dropdown">`. This is the single most common pattern developers manually implement in every interactive app (dropdowns, modals, popovers). Currently requires `dj-window-click` + manual coordinate checking or a JS hook. One attribute, ~20 lines of JS, eliminates boilerplate in every project.

**`dj-lock` — Prevent concurrent event execution** ✅ — Disable an element until its event handler completes. `<button dj-click="save" dj-lock>Save</button>` prevents double-clicks and concurrent submissions. Different from `dj-disable-with` (which is cosmetic) — `dj-lock` actually blocks the event from firing again until the server acknowledges completion. Phoenix handles this implicitly via its event acknowledgment protocol. Uses `data-djust-locked` marker attribute and `disabled` for form elements or `djust-locked` CSS class for non-form elements. All locked elements unlocked on server response.

**`dj-auto-recover` — Custom reconnection recovery** ✅ — Fires a custom server event on WebSocket reconnect instead of the default form-value replay. `<div dj-auto-recover="restore_state">`. Use case: views with complex state (drag positions, canvas state, multi-step wizard progress) that can't be recovered from form values alone. The handler receives `params` with whatever the client can serialize from the DOM. Phoenix's `phx-auto-recover` solves the same problem — not every reconnection fits the "replay form values" pattern.

**`dj-value-*` — Static event parameters** — Pass static values alongside events without `data-*` attributes or hidden inputs. `<button dj-click="delete" dj-value-id="{{ item.id }}" dj-value-type="soft">Delete</button>` sends `{"id": "42", "type": "soft"}` as params. Phoenix's `phx-value-*` is used everywhere — it's the standard way to pass context with events. Currently djust requires either `data-*` attributes (which the client must extract) or hidden form fields. This is ~20 lines of JS (collect `dj-value-*` attributes on the trigger element and merge into event params) but eliminates boilerplate in every template. *This is arguably the single most underrated Phoenix feature — once developers have it, they use it on every event.*

**`handle_params` callback** ✅ PR #567 (2026-03-18) — Invoked when URL parameters change via `live_patch` or browser navigation. Phoenix's `handle_params/3` is the standard pattern for URL-driven state (pagination, filters, search, tab selection). Currently, `live_patch` updates the URL but there's no server-side callback to react to the change — developers must manually parse `request.GET` in event handlers. API: `def handle_params(self, params, url, **kwargs)` called after `mount()` on initial render and on every subsequent URL change. This enables bookmark-friendly state: users can share URLs like `/dashboard?tab=metrics&range=7d` and the view reconstructs itself from params. ~50 lines Python. *Without this, `live_patch` is only half-implemented — you can push URLs but can't react to them.*

**`dj-shortcut` — Keyboard shortcut binding** ✅ — Declarative keyboard shortcuts on any element. `<div dj-shortcut="ctrl+k:open_search, escape:close_modal">`. Use cases: command palettes (`Ctrl+K`), close modals (`Escape`), save (`Ctrl+S`), undo (`Ctrl+Z`), navigation (`j`/`k` for list items). Currently requires `dj-window-keydown` + manual key checking in Python event handlers — a round-trip for every keypress. `dj-shortcut` handles matching client-side and only fires the event on match. Supports modifier keys (`ctrl`, `shift`, `alt`, `meta`), key combos, and `prevent` modifier to suppress browser defaults (`dj-shortcut="ctrl+s:save" dj-shortcut-prevent`). ~60 lines of JS. *Every productivity app needs keyboard shortcuts. React developers use `react-hotkeys-hook`; this is the built-in equivalent.*

**`dj-copy` — Copy to clipboard** ✅ — Copy text content to clipboard on click without a server round-trip. `<button dj-copy="#code-block">Copy</button>` copies the text content of `#code-block`. `<button dj-copy="literal text here">Copy</button>` copies the literal string. Optionally fires a server event for analytics: `dj-copy="#code-block" dj-copy-event="copied"`. Shows visual feedback (configurable CSS class, default: `dj-copied` for 2s). Use cases: code snippets, share links, API keys, referral codes. Currently requires a `dj-hook` for every copy button. ~30 lines of JS. *This is the kind of small built-in that makes developers think "this framework gets it" — every documentation site, every admin panel needs copy buttons.*

**`dj-cloak` — Prevent flash of unstyled content** ✅ — Elements with `dj-cloak` are hidden (`display: none !important`) until the WebSocket/SSE mount response is received. CSS is injected automatically by client.js. Vue has `v-cloak`, Alpine has `x-cloak` — this is expected in any framework that enhances server-rendered HTML.

**`on_mount` hooks (promoted from v0.6.0)** — Module-level hooks that run on every LiveView mount, declared via `@on_mount` decorator or class attribute. Use cases: authentication checks, telemetry, tenant resolution, feature flags. Phoenix added this in v0.17 and it's now the standard pattern for cross-cutting concerns. Replaces repetitive auth checks in individual `mount()` methods. *Promoted to v0.4.0 because every real app needs cross-cutting mount logic from day one — auth, tenant resolution, telemetry. Without this, developers copy-paste the same 5 lines into every view's `mount()`. Simple to implement (~100 lines Python), massive DX win.*

```python
# Target API
from djust import LiveView, on_mount

@on_mount
def require_auth(view, request, **kwargs):
    if not request.user.is_authenticated:
        return view.redirect('/login/')

class DashboardView(LiveView):
    on_mount = [require_auth]
```

**`_target` param in form change events** ✅ — When multiple fields share one `dj-change="validate"` handler, the `_target` parameter identifies which field triggered the change. Essential for efficient per-field validation without needing separate handlers per field. The client includes the triggering element's `name` (or `id`, or `null`) as `_target` in the event params for `dj-change`, `dj-input`, and `dj-submit` (submitter button name). Matches Phoenix LiveView's `_target` convention.

**`dj-scroll-into-view` — Auto-scroll to element on render** ✅ — Elements with `dj-scroll-into-view` are automatically scrolled into view after DOM updates (mount, VDOM patch). Supports scroll behavior via attribute value: `""` (smooth/nearest), `"instant"`, `"center"`, `"start"`, `"end"`. One-shot per DOM node via WeakSet tracking. VDOM-replaced fresh nodes scroll again correctly. Use cases: chat messages, form validation errors, notification toasts.

**`dj-page-loading` — Navigation loading bar** ✅ — NProgress-style thin loading bar at the top of the page during TurboNav and `live_redirect` navigation. Always active by default. Exposed as `window.djust.pageLoading` with `start()`, `finish()`, and `enabled` for manual control. Disable via `window.djust.pageLoading.enabled = false` or CSS override.

**Flash messages (promoted from v0.5.0)** — Built-in ephemeral notification pattern with `self.put_flash(level, message)` and auto-dismissing client-side rendering. Phoenix's `put_flash` is used in virtually every app. *Promoted to v0.4.0 because this is the #1 pattern developers reinvent in every project. A `FlashMixin` with `put_flash('info', 'Saved!')`, a `{% dj_flash %}` template tag, and ~40 lines of client JS for appear/auto-dismiss animations. Flash messages survive `live_patch` but clear on `live_redirect`. Without this, every djust app ships with a slightly different homegrown toast system.*

#### Transition / Priority Updates (React 18/19 `startTransition` concept)

**✅ Priority-aware event queue** *(completed v0.4.0)* — Server-initiated broadcasts (`server_push`) and async completions (`_run_async_work`) are now tagged with `source="broadcast"` and `source="async"` respectively, and the client buffers them during pending user event round-trips (same as tick buffering from #560). `server_push` acquires the render lock and yields to in-progress user events to prevent version interleaving. Client-side pending event tracking upgraded from single ref to `Set`-based tracking, supporting multiple concurrent pending events. Buffer flushes only when all pending events resolve.

#### Scaffolding

**✅ `manage.py djust_gen_live` — Model-to-LiveView scaffolding** *(completed v0.4.0)* — Phoenix's `mix phx.gen.live` is the #1 onboarding accelerator: give it a model and it generates a LiveView, templates, and tests for CRUD operations in seconds. djust has the MCP server for AI-assisted scaffolding, but a CLI command is essential for developers who aren't using AI tools. `manage.py djust_gen_live posts Post title:string body:text published:boolean` generates: (1) a LiveView class with `mount()`, `handle_event()` for create/edit/delete, (2) index/show/form templates with `dj-model` bindings and `dj-submit`, (3) URL patterns via `live_session()`, (4) test file with `LiveViewTestClient` smoke tests. Respects the project's existing patterns (detects whether the project uses function-based or class-based views, which CSS framework, etc.). Optional `--no-tests`, `--api` (JSON responses), `--belongs-to=User` flags. ~400 lines Python management command + Jinja2 templates. *Every framework with fast adoption has a generator: Rails scaffold, Phoenix gen.live, Laravel make:livewire. This is how new developers go from "installed" to "productive" in under 5 minutes. The MCP server is great for AI-assisted dev, but the CLI command is the universal onramp.*

#### Developer Tooling

~~**Error message quality**~~ ✅ — VDOM patch errors now include patch type, `dj-id`, parent element info, and suggested causes. WebSocket `send_error` includes `debug_detail`, `traceback`, and `hint` in DEBUG mode. Debug panel intercepts `[LiveView]` warnings and shows a badge.

~~**`manage.py djust_doctor`**~~ ✅ — Single diagnostic command checking 12 items: djust/Python/Django versions, Rust extension, Channels, ASGI, channel layers, Redis, template dirs, Rust render, static files, ASGI server. Supports `--json`, `--quiet`, `--check NAME`, `--verbose`.

~~**Latency simulator**~~ ✅ — Debug panel latency controls with presets (Off/50/100/200/500ms), custom value, jitter, localStorage persistence. Injected on both WebSocket send and receive. Badge on debug button shows active latency.

**Profile & improve performance** — *Moved forward to v0.6.0* — Full-request-path profiling with explicit targets was parked while v0.4.5 delivered the concrete Rust-side render-perf wins (phases 1-4 of #737). Revisit now that there's a stable baseline to measure against.

#### Reconnection Resilience

~~**Form recovery on reconnect**~~ ✅ — After WebSocket reconnects, the client auto-fires `dj-change` with current DOM form values to restore server state. Compares DOM values against server-rendered defaults, skips unchanged fields. Supports `dj-no-recover` opt-out and defers to `dj-auto-recover` containers.

~~**Reconnection backoff with jitter**~~ ✅ — Exponential backoff with random jitter (AWS full-jitter strategy). Min 500ms, max 30s, 10 attempts. Reconnection banner with attempt count, `data-dj-reconnect-attempt` attribute and `--dj-reconnect-attempt` CSS custom property on `<body>`.

### Milestone: v0.4.1 — Security Hardening, JS Commands & Interaction Polish

*Goal:* Close the biggest DX gap vs Phoenix (JS Commands), ship the remaining quick wins that didn't fit in v0.4.0's bug-fix focus, and fix security findings from the 2026-04-10 penetration test (#653, #654, #655, plus the #657/#659/#660/#661 audit-enhancement batch).

*Status (2026-04-11):* Security hardening batch complete (#653/#654/#655 shipped). Audit-enhancement batch complete (#657/#659/#660/#661 all shipped). `{% live_input %}` (#650) shipped. `dj-paste` shipped (PR #671). JS Commands (P1) shipped (PR #672) — full 11-command suite, template/hook/JS/attribute entry points, scoped targets (`to`/`inner`/`closest`), immutable chains, `push` with `page_loading`. v0.4.1 is feature-complete; only any v0.4.0 leftover quick wins remain before release.

#### Security hardening (from pentest findings 2026-04-10)

**✅ Reject cross-origin WebSocket connections by default (#653, CSWSH)** — Shipped as PR #658 (merged 2026-04-10). ⚠️ **High priority.** `djust.websocket.LiveViewConsumer.connect()` calls `self.accept()` without validating the `Origin` header, and no djust helper (`DjustMiddlewareStack`, `live_session`, the scaffold `asgi.py` template) wraps the router in `channels.security.websocket.AllowedHostsOriginValidator`. Every djust application is vulnerable to Cross-Site WebSocket Hijacking by default — any page on the internet can mount a LiveView in a victim's browser, dispatch events, and read VDOM patches back. Demonstrated against a live deployment via `websockets.connect(TARGET, origin="https://evil.example")`. Three complementary fixes: (1) Add an Origin check to `LiveViewConsumer.connect()` that rejects with `close(code=4403)` when the Origin host is not in `settings.ALLOWED_HOSTS` (empty Origin is allowed to keep curl/test scripts working). (2) Update `DjustMiddlewareStack` in `djust/routing.py` to wrap in `AllowedHostsOriginValidator` by default, with an opt-out kwarg for apps that truly need cross-origin access. (3) Update the `ASGI_PY` template in `djust/scaffolding/templates.py` to include origin validation in generated `asgi.py` files. Release notes must call out the interaction with `ALLOWED_HOSTS = ["*"]` (the validator respects `*` as explicit opt-out). ~40 lines Python. *CWE-346, CWE-942, OWASP WSTG-INPV-11. This is the single highest-impact security fix in v0.4.1.*

**✅ Gate VDOM patch timing/performance metadata behind `DEBUG` (#654)** — Shipped as PR #663 (merged 2026-04-10). Every `patch` response from `LiveViewConsumer` previously included `timing` (handler/render/total ms) and `performance` (full nested timing tree with handler names, phase names, durations, and warnings) — unconditionally, regardless of `settings.DEBUG`. This leaks server-side code path structure to any client including unauthenticated cross-origin attackers (see #653). Enables timing-based code path differentiation (DB hit vs cache miss, valid vs invalid CSRF), internal structure disclosure, and load-based DoS timing. Fix: gate both emissions on `settings.DEBUG or getattr(settings, "DJUST_EXPOSE_TIMING", False)` in `djust/websocket.py` around lines 629-640 and line 719. Keep the existing behavior in debug mode so the browser debug panel still gets its data. Add a test asserting that `timing`/`performance` keys are absent from patch responses when `DEBUG=False`. ~15 lines Python + test. *Medium severity alone, but paired with #653 this becomes a real reconnaissance primitive.*

**✅ Nonce-based CSP support — drop `'unsafe-inline'` from `script-src` / `style-src` (#655)** — Shipped as PR #664 (merged 2026-04-10). Low priority enhancement. djust apps currently must allow `'unsafe-inline'` in `CSP_SCRIPT_SRC` and `CSP_STYLE_SRC` because djust's client runtime bootstrap and `djust-theming`'s dynamic `<style>` injection don't carry CSP nonces. This negates most of CSP's XSS defense. Three changes: (1) `djust-theming` — inline `<style>` tags emitted for theme variables accept and render a nonce from `request.csp_nonce` when `django-csp` middleware is active. (2) djust client runtime — wherever the bootstrap `<script>` is emitted (likely a `{% djust_client %}` template tag or the theme head), apply the same nonce. (3) Scaffold `settings.py` defaults — once nonces are supported, update the generated CSP settings to use `CSP_INCLUDE_NONCE_IN = ("script-src", "script-src-elem", "style-src", "style-src-elem")` and drop `'unsafe-inline'`. Requires `django-csp>=4.0`. Document the upgrade path for existing apps in release notes. ~30 lines Python across djust + djust-theming + scaffold templates. *Hardening, not a live vulnerability — but closes the biggest remaining CSP gap for djust apps handling sensitive data.*

#### `djust_audit` enhancements (pentest follow-ups)

The same 2026-04-10 pentest that surfaced #653/#654/#655 also surfaced a broader observation: several of the 17 findings would have been catchable at CI time by an enhanced audit tool. Four follow-up issues extend `djust_audit` with new checkers and modes, each filed separately so they can land incrementally. All four share context (pentest source analysis) but no implementation complexity, so they're grouped here but scoped individually.

**✅ Declarative permissions document for `djust_audit` (#657)** — Shipped as PR #665 (merged 2026-04-11). Adds a `--permissions <file>` flag that validates every LiveView against a committed YAML/TOML permissions document. `djust_audit` today can tell "no auth at all" from "some auth is set," but it cannot tell whether `login_required=True` should have been `permission_required("claims.view_supervisor_dashboard")`. The pentest found that every claim detail view in a downstream consumer's app had `login_required=True` and djust_audit reported them all as "protected," but the lowest-privilege authenticated user could still read every claim by ID walk. The fix is to make the expected permission model an **auditable artifact**: a `permissions.yaml` at the project root that lists every view with its expected `public: true` / `roles: [...]` / `permissions: [...]` config, and `djust_audit --permissions permissions.yaml --strict` fails CI on any deviation (undeclared view, mismatched config, or code-level auth that contradicts the document). ~200 lines Python for the parser + validator + diff reporter. *The missing RBAC audit primitive — lets security reviewers sign off on the permission model once and have CI enforce it forever.*

**✅ `djust_audit` — ASGI stack, config, and misc static security checks (#659)** — Shipped as PR #666 (merged 2026-04-11). Seven static check IDs added: A001 (ASGI origin validator), A010/A011/A012 (ALLOWED_HOSTS footguns), A014 (insecure SECRET_KEY), A020 (hardcoded login redirect + multi-group), A030 (admin without brute-force protection). Manifest scanning (k8s/helm/docker-compose) remains out of scope and will land in a follow-up. Four cheap, high-signal static checks added as a batch: (A) ASGI stack validator — parses `asgi.py` to check that the `"websocket"` entry is wrapped in `AllowedHostsOriginValidator` (static-analysis companion to #653 for existing apps not yet rebuilt from the new scaffold). (B) Configuration audit — catches `ALLOWED_HOSTS` footguns, missing `SECURE_PROXY_SSL_HEADER` behind proxies, `DEBUG=True` shipped to prod via `os.environ.get("DEBUG", "True")`, unbounded `CSRF_TRUSTED_ORIGINS`. (C) Misc middleware ordering checks — `SecurityMiddleware` before `CommonMiddleware`, `csp.middleware.CSPMiddleware` present when `CSP_*` settings exist. (D) Recognize djust helper signatures (`djust.routing.live_session`, `DjustMiddlewareStack`) so the ASGI validator handles indirect ASGI app construction. Each check ~15-100 lines Python with essentially zero false-positive risk. *Catches the subset of pentest findings that live in config, not user code.*

**✅ `djust_audit` — AST-based security anti-pattern scanner (#660)** — Shipped as PR #670 (merged 2026-04-10). Seven stable finding codes added under a new `X0xx` prefix so they coexist with the existing `P0xx` permissions-document codes from #657. X001 (IDOR), X002 (unauthenticated state-mutating handler), X003 (SQL string formatting), X004 (open redirect), X005 (unsafe `mark_safe`), X006 (template `|safe`), X007 (template `{% autoescape off %}`). Suppression via `# djust: noqa XNNN` on the offending Python line or `{# djust: noqa XNNN #}` inside templates. New CLI flags: `--ast`, `--ast-path`, `--ast-exclude`, `--ast-no-templates`. Supports `--json` and `--strict`. 52 new tests covering positive + negative cases for every checker, noqa suppression, and management-command integration. ~720 lines Python in `python/djust/audit_ast.py`. Closes the v0.4.1 audit-enhancement batch.

**✅ `djust_audit --live <url>` — runtime security header and WebSocket probe (#661)** — Shipped as PR #667 (merged 2026-04-11). 30 stable finding codes djust.L001–L091 for headers, cookies, path probes, WebSocket CSWSH probe, and connectivity. Zero new runtime dependencies (stdlib urllib + optional websockets package). Add a `--live <url>` mode (or a separate `djust_live_audit` command) that fetches an actual HTTP response from a running deployment and verifies security headers, plus opens a WebSocket handshake with a bogus Origin to verify CSWSH defense end-to-end. This catches the class of issues that **static analysis cannot see** — middleware correctly configured in `settings.py` but the response is stripped, rewritten, or never emitted by the time it reaches the client. The source pentest caught a critical CSP misconfiguration where `django-csp` was correctly configured but the `Content-Security-Policy` header was completely absent from production responses (stripped by an nginx ingress annotation). Validates `Strict-Transport-Security`, `Content-Security-Policy`, `X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy`, `Permissions-Policy`, and probes `wss://<host>/ws/` with `Origin: https://evil.example` to confirm the server closes the handshake. Modes: basic, `--json --strict` (CI-friendly), `--paths` (multi-URL), `--no-websocket-probe`. ~250 lines Python. *The only way to catch config-drift between source and production. Two-second feedback loop vs waiting for a pentest.*

#### Feature / polish work

**✅ JS Commands (`dj.push`, `dj.show`, `dj.hide`, `dj.toggle`, `dj.addClass`, `dj.removeClass`, `dj.transition`, `dj.dispatch`, `dj.focus`, `dj.set_attr`, `dj.remove_attr`)** — Shipped as PR #672 (merged 2026-04-11). All 11 commands available from four entry points: (1) Python helper `djust.js.JS` fluent chain builder that stringifies to a JSON command list wrapped in `SafeString`; (2) client-side `window.djust.js` mirror with `camelCase` method names; (3) hook API `this.js()` returning a chain bound to the hook element; (4) attribute dispatcher — `dj-click` detects JSON command lists and executes them locally without a server round-trip. 37 Python tests + 30 JS tests. Full guide in `docs/website/guides/js-commands.md`.

**✅ Programmable JS Commands from hooks (Phoenix 1.0 parity)** — Shipped as part of PR #672. Every `dj-hook` instance has a `this.js()` method that returns a fresh `JSChain`; call `.exec(this.el)` to run it against the hook's element.

**✅ `to: {:inner, selector}` and `to: {:closest, selector}` JS Command targets (Phoenix 1.0 parity)** — Shipped as part of PR #672. Every command accepts at most one of `to=` (absolute selector), `inner=` (scoped to origin descendants), `closest=` (walk up from origin). A single `<button dj-click="{{ JS.hide(closest='.modal') }}">Close</button>` works in every modal with no per-instance IDs.

**✅ `page_loading` option on `dj.push` (Phoenix 1.0 parity)** — Shipped as part of PR #672. `JS.push('generate_report', page_loading=True)` triggers `dj-page-loading` elements during the server round-trip.

**✅ `dj-paste` — Paste event handling** — Shipped as PR #671 (merged 2026-04-11). Fires a server event when the user pastes content (text, images, files) into an element. `<textarea dj-paste="handle_paste">`. The client extracts paste payload: plain text via `clipboardData.getData('text/plain')`, rich HTML via `getData('text/html')`, and file metadata via `clipboardData.files`. Sends structured params: `{"text": "...", "html": "...", "has_files": true, "files": [{name, type, size}, ...]}`. When combined with `dj-upload="<slot>"`, clipboard files are auto-routed through the upload pipeline via a new `window.djust.uploads.queueClipboardFiles(element, fileList)` export. Native paste still happens by default; add `dj-paste-suppress` to intercept fully. Participates in `dj-confirm` / `dj-lock`. 11 JS tests. ~80 lines JS. Docs: `docs/website/guides/dj-paste.md`.

**✅ Standalone `{% live_input %}` template tag for non-form state (#650)** — Shipped as PR #668 (merged 2026-04-11). All 10 design points from the PR #652 review delivered: dedicated tag name, explicit `event=` kwarg, single HTML builder path via new `djust._html.build_tag`, field-type registry, `name=` default from handler, CSS class via `config.get_framework_class('field_class')`, full XSS test matrix, `docs/guides/live-input.md` guide, `debounce=`/`throttle=` forwarding, no `data-field_name` (one handler per field). 12 supported field types. `FormMixin.as_live_field()` and `WizardMixin.as_live_field()` render form fields with proper CSS classes and `dj-input`/`dj-change` bindings for views backed by a Django `Form` class. But non-form views — modals, inline panels, settings pages, search boxes, filter bars, toggles, anywhere state lives directly on view attributes — have no equivalent ergonomic helper. Developers write raw `<input class="form-input" dj-input="set_x" value="{{ x }}">` by hand, forget the class, or use inconsistent event bindings. This is the 80% of UI state that doesn't need a full `forms.Form`. *(GitHub issue #650 tracks the user-facing feature request — claim notes panel, reclassification modal, settlement offer modal, and every other inline form in a downstream consumer's app currently uses raw HTML. #650 and the `{% live_input %}` plan below are the same feature from two sides: the user ask and the implementation design.)*

*PR #652 explored an initial implementation by overloading the existing `{% live_field %}` tag with a field-type string as its first argument, dispatching to a standalone path when the first arg is a known type. On review we decided that design has several problems worth fixing before shipping, so that PR is closed and the work will restart cleanly for v0.4.1.*

**Design notes for the clean-slate implementation** (captured from the PR #652 review so we don't re-discover them):

1. **New tag, not an overload.** Use a dedicated `{% live_input %}` (or `{% live_state %}`) tag instead of overloading `{% live_field %}`. The existing `{% live_field %}` stays as the Form-based path that expects `(view, field_name)`. A new tag name makes the call site visually unambiguous at the template and decouples the supported field-type set from argument-dispatch logic — adding a new type is a dict entry, not a change to parsing heuristics.

2. **Explicit event override.** Accept an `event=` kwarg so the caller can opt into `dj-input` (per-keystroke), `dj-change` (blur/selection), or `dj-blur`. Default sensibly per type (`text/textarea` → `dj-input`, `select` → `dj-change`), but never force the caller to bail out of the tag just because they want debounced text or a validate-on-blur select. Pairs naturally with `debounce=`/`throttle=` kwargs that forward to `dj-debounce`/`dj-throttle` attributes already supported in 0.4.0.

3. **Single source of HTML building.** Don't reimplement the escape-by-hand attribute builder. `frameworks.py` has `_build_tag(tag, attrs, content)` which centralises attribute escaping via `django.utils.html.escape`. Either import it directly or promote it to a shared `djust._html` module. Two escape paths is how XSS regressions happen.

4. **Field-type registry, not a hardcoded set.** Define field types as a dict of `{name: render_fn}` so adding a new type (`checkbox`, `number`, `date`, `datetime-local`, `hidden`, `radio`, `range`, `color`) is a one-line registration. Each render function takes `(handler, value, css_class, **kwargs)` and returns an HTML string. First-class types at launch: `text`, `textarea`, `select`, `password`, `email`, `number`, `url`, `tel`, `checkbox`, `radio`, `hidden`. Use cases mapped to types documented in the guide.

5. **Emit `name` attribute by default.** Derive from the handler name or accept an explicit `name=` kwarg. Without a `name`, no-JS form submission doesn't work as a fallback, which is a hidden degradation for users on slow connections / JS failures.

6. **CSS class resolution.** Use `config.get_framework_class("field_class")` (already used by the Form-based path) so Bootstrap/Tailwind/Plain configs are honoured. Fall back to `"form-input"` only if config lookup fails. Narrow the exception catch in the fallback — `except (ImportError, AttributeError)` not bare `Exception`.

7. **XSS test matrix.** Every field type needs a test that injects `<script>alert(1)</script>` into (a) the value, (b) custom kwargs (placeholder, aria-label, title), and (c) choice labels for `select`/`radio`. This is cheap and catches 99% of future regressions.

8. **User-facing documentation.** `docs/website/guides/forms.md` (or a new `guides/state-bound-fields.md`) with a full example showing: a modal with a `{% live_input %}` subject + body + type-select, the corresponding event handlers (`set_subject`, `set_body`, `set_type`), and when to reach for `{% live_input %}` vs `FormMixin` vs `WizardMixin`.

9. **Integration with `dj-debounce`/`dj-throttle` shipped in 0.4.0.** `{% live_input "text" handler="search" debounce="300" %}` should just work by passing `dj-debounce="300"` through.

10. **Conservative decision on `data-field_name`.** The Form-based path emits `data-field_name="..."` so a single validate handler can serve many fields. The standalone path has one handler per field, so `data-field_name` is not strictly needed — but worth documenting the omission so users migrating from `FormMixin` know what changes. *(Superseded by #2145: the premise was wrong. The Form-based path's shared validate handler was served by the widget's `name` attribute all along — `getFieldName`, `09-event-binding.js:504` — and no client code ever read `data-field_name`. It has been removed from all three renderers; nothing about the shared-handler capability changes.)*

*Ships the ergonomic primitive developers actually want for the 80% of UI state that doesn't need a Django Form — toggles, search inputs, inline editors, modal fields.*

**Remaining v0.4.0 quick wins** — Any items from the v0.4.0 quick wins list that didn't ship in the initial release ship here. (`dj-lock`, `dj-mounted`, `dj-shortcut`, `dj-click-away`, window/document event scoping, connection CSS, `dj-cloak`, `dj-page-loading`, `dj-scroll-into-view`, `dj-copy`, `dj-auto-recover`, `dj-debounce`/`dj-throttle`, and `live_title`/document metadata shipped in v0.4.0.)

### Milestone: v0.4.2 — Backend-Driven UI (Phase 1) & Carry-Over Fixes

*Goal:* Land the MVP of backend-driven UI automation (`push_commands`, `wait_for_event`, `TutorialMixin`) so server-side Python can declaratively drive the browser through guided flows. Fix the open bug backlog: state management bugs (#627, #611), VDOM patcher issues (#622, #617), serialization hardening (#628, #626, #612), forms (#683), debug panel (#613). Clean up docs (#623) and noisy system checks (#603). Ship the dependabot batch and carry-over fixes from v0.4.1.

*Execution order:* The BDUI features shipped first as 1a → 1b → 1c (dependency chain). The remaining bug fixes, docs, and chores are independent — pipeline runners can use `--all --group` to batch related issues (e.g. the serialization cluster #628/#626/#612 ships as one PR, the state management pair #627/#611 ships as one PR).

**✅ `push_commands(chain)` + client-side `djust:exec` auto-executor ([ADR-002](docs/adr/002-backend-driven-ui-automation.md) Phase 1a)** — Shipped. The foundation primitive for every backend-driven UI feature in ADRs 002-006. Adds `self.push_commands(chain)` as a one-line server-side helper that pushes a `JSChain` (v0.4.1) to the current session for immediate execution. Paired with a new ~40-line `djust:exec` auto-executor (framework-provided, no hook needed) registered automatically on every page — users don't write any client code to consume it. In single-user mode the chain is sent via `push_event("djust:exec", {"ops": chain.ops})` over the current WebSocket; presence-group broadcasting lands later in Phase 4. The client auto-executor calls `window.djust.js._executeOps(ops, null)` from v0.4.1's JS Commands module on every payload. Includes: 1 Python module (`djust/server_driven/mixin.py`), 1 JS module (`python/djust/static/djust/src/27-exec-listener.js`), test harness for push-commands round-trip, and one worked example on djust.org's counter demo ("drive it from the server" button that runs a 5-step narration + highlight tour). Branch: `feat/push-commands-server-driven`. *~20 lines Python + 15 lines JS + ~50 lines tests + 1 docs page. Tiny feature, biggest leverage — unblocks everything else.*

**✅ `wait_for_event` async primitive ([ADR-002](docs/adr/002-backend-driven-ui-automation.md) Phase 1b)** — Shipped. Depends on Phase 1a. Adds `await self.wait_for_event(name, timeout, predicate)` as an async primitive for pausing a `@background` handler until the user performs a specific action. The handler suspends on an `asyncio.Event` latch registered in the LiveView's event dispatch layer; when an `@event_handler`-decorated method with the matching name is called, the normal handler runs AND the latch resolves with the handler's kwargs. Optional `predicate(kwargs) -> bool` filter lets callers wait for "the user clicks *this specific* button." Optional `timeout` raises `asyncio.TimeoutError` on elapsed. Required by `TutorialMixin` (Phase 1c) for "wait for the user to actually click Next" without polling. Implementation: ~40 lines in `djust/server_driven/waiters.py` + integration with `djust/live_view.py`'s existing event dispatch + ~80 lines tests (happy path, timeout, predicate, cancellation, concurrent waits). Branch: `feat/wait-for-event-async-primitive`. *~40 lines implementation + tests. Small feature but structurally tricky because it touches the event dispatch path.*

**✅ `TutorialMixin` + `TutorialStep` + `{% tutorial_bubble %}` template tag ([ADR-002](docs/adr/002-backend-driven-ui-automation.md) Phase 1c)** — Shipped. Depends on Phases 1a and 1b. The headline feature of v0.4.2. Ships a declarative state machine for guided tours: apps describe the tutorial as a list of `TutorialStep` dataclasses (target selector, message, position, wait_for event name, optional on_enter/on_exit chains, optional auto-advance timeout), mix in `TutorialMixin`, and call `start_tutorial()` from any event handler. The mixin runs the steps in order: for each step it pushes a "highlight + narrate" chain (add class, show bubble, position it, set message text, focus for accessibility), awaits the `wait_for` event (via `wait_for_event`) or sleeps for the step's timeout, then cleans up the highlight and advances. Ships a default `{% tutorial_bubble %}` template tag so users don't have to style their own overlay unless they want to — honours `config.get_framework_class()` for Bootstrap/Tailwind/Plain apps. Includes: `djust/tutorials/mixin.py`, `djust/tutorials/step.py`, `djust/templatetags/djust_tutorials.py`, `~150 lines tests (happy path, skip, cancel, timeout per step, on_enter/on_exit chains), and a djust.org homepage tour demo (7 steps showing features, captured as the first example app). Branch: `feat/tutorial-mixin`. *~200 lines Python + template tag + tests + demo. The v0.4.2 headline — user-facing, marketable, demoable.*

**✅ #637 — Scaffold defaults `DEBUG=False` and generates `.env.example`** — Shipped. Carry-over bugfix from v0.4.1. Independent of the BDUI track; can ship in parallel. Rebased and cleaned up: the original PR bundled scaffold changes with stale `client.js` edits that would regress #625 and stale `debug-panel.js` edits that duplicate #633. Ship only the scaffold slice: `python/djust/scaffolding/generator.py` + `python/djust/scaffolding/templates.py` + new `.env.example` template. Close the original PR #637 as superseded. Fails-safe default (`DEBUG = os.environ.get("DEBUG", "False")...`, `ALLOWED_HOSTS` from env) complements the A014/A001 static checks from #666. Branch: `fix/scaffold-debug-default-637`. *~30 lines Python. 1-2 days.*

**✅ #619 — Defer `reinitAfterDOMUpdate` via `requestAnimationFrame` on pre-rendered mount** — Shipped. Carry-over bugfix from v0.4.1. Independent of the BDUI track; can ship in parallel. Rebase onto current main, edit `python/djust/static/djust/src/03-websocket.js` to wrap the post-mount block in a `requestAnimationFrame` callback (with synchronous fallback when rAF is unavailable for JSDOM tests), preserve the ordering invariant so form recovery still runs after event binding is complete, rebuild `client.js`. Includes 148-line regression test file `tests/js/mount-deferred-reinit.test.js`. Fixes visible layout-flash on pre-rendered HTTP GET content. Branch: `fix/defer-reinit-after-dom-update-619`. *~30 lines JS (source) + rebuild + 148 lines tests. 1-2 days.*

**✅ Dependabot batch carry-over** — Shipped. Independent chore work that was held behind the v0.4.1 release. Ship as a single "ci: bump deps" PR: Vitest 4.1.0 → 4.1.4, `@vitest/ui` + `@vitest/coverage-v8` to match, jsdom 29.0.1 → 29.0.2, happy-dom, tokio 1.50 → 1.51, indexmap 2.13.0 → 2.13.1, proptest, uuid, html5ever, release-drafter, github-script, astral-sh/setup-uv. Full test suite gates the merge. Branch: `chore/dependabot-batch-v042`. *15 deps in one PR. 1 day.*

#### Open issues added to v0.4.2

**✅ #627 — Private `_` attributes wiped between WebSocket events** — Shipped. Root cause: session save used `get_context_data()` output which strips `_`-prefixed attrs. Fix adds `_get_private_state()`/`_restore_private_state()` helpers and wires them into session persistence. 20 new regression tests. Branch: `fix/private-attr-preservation`.

**✅ #611 — Pre-rendered WS reconnect drops `_private` attributes, skipping `mount()`** — Shipped (same PR as #627 — shared root cause). The reconnect path in `RequestMixin._restore_session_state()` now restores private attrs from the `_private_state` session key before the view resumes. Branch: `fix/private-attr-preservation`.

**✅ #622 — VDOM patcher calls element methods on text nodes** — Shipped. The patcher now guards all 5 affected patch types (setAttribute, removeAttribute, appendChild, removeChild, replaceChild) with an `isElement()` check, skipping gracefully on text/comment nodes. Branch: `fix/vdom-patcher-text-nodes-autofocus`.

**✅ #683 — `as_live_field()` ignores `widget.attrs` (type, placeholder, pattern)** — Shipped. `BaseAdapter._merge_widget_attrs()` now merges `field.widget.attrs` into the rendered HTML for all field types (input, textarea, select, checkbox, radio), with djust-specific attributes taking precedence. Branch: `fix/as-live-field-widget-attrs-683`.

~~**#628 — `form.cleaned_data` Python types (date, Decimal) serialized to null**~~ ✅ — Fixed: `DjangoJSONEncoder` and `normalize_django_value()` already handled these types; added 10 regression tests to lock in the behavior. Branch: `fix/serialization-hardening`.

~~**#626 — `set()` not JSON-serializable as public LiveView state**~~ ✅ — Fixed: extended both `DjangoJSONEncoder.default()` and `normalize_django_value()` to serialize `set`/`frozenset` as sorted lists. 11 regression tests. Branch: `fix/serialization-hardening`.

~~**#612 — `dict` state attributes deserialized as `list` after Rust state sync**~~ ✅ — Fixed: replaced `#[serde(untagged)]` derived `Deserialize` on `Value` with a custom visitor-based implementation that uses `visit_map`/`visit_seq` to correctly distinguish maps from arrays in MessagePack. 4 Rust + 1 Python regression tests. Branch: `fix/serialization-hardening`.

**✅ #617 — VDOM patcher should handle `autofocus` on inserted elements** — Shipped. The patcher now detects `autofocus` on newly inserted elements after each patch cycle and calls `.focus()` explicitly. Branch: `fix/vdom-patcher-text-nodes-autofocus`.

**✅ #613 — Debug panel SVG attributes double-escaped** — Shipped. The Rust VDOM's `to_html()` was HTML-escaping text inside `<script>`/`<style>` raw text elements, corrupting JS/CSS code on roundtrip. Fix: `_to_html(in_raw_text)` skips escaping for raw text element children. Branch: `fix/debug-svg-escape-613`.

~~**#623 — docs: `data-*` attribute naming convention for event handler params not documented**~~ ✅ — Documented in Events guide: dash-to-underscore rule, type-hint suffixes, `dj-value-*` alternative, quick-reference table. Shipped in `chore/docs-and-checks-cleanup`.

~~**#603 — chore: reduce system check noise — T002, V008, C003**~~ ✅ — Added `suppress_checks` config key to `DJUST_CONFIG`/`LIVEVIEW_CONFIG`. Accepts short (`"T002"`) or qualified (`"djust.T002"`) IDs, case-insensitive. Only Info-level variants are suppressible. 7 new tests. Shipped in `chore/docs-and-checks-cleanup`.

#### TutorialMixin integration bugs (found during live testing)

~~**#691 — TutorialMixin `__init__` not called when listed after LiveView in MRO**~~ ✅ — Added system check `djust.V010` that detects wrong MRO ordering at startup and emits an Error with a fix hint. Tutorials guide updated with correct ordering. 5 new tests. Shipped in `fix/tutorial-integration-bugs`.

~~**#692 — `@background` decorator silently drops `async def` handlers**~~ ✅ — The coroutine detection in `_run_async_work` (workaround already on main) is the proper fix. 11 new regression tests verify both sync and async handlers execute. Shipped in `fix/tutorial-integration-bugs`.

~~**#693 — `push_commands` inside `@background` tasks never flush until task completes**~~ ✅ — The `_flush_pending_push_events` callback mechanism (workaround already on main) is the proper fix. Added public `await self.flush_push_events()` API on PushEventMixin. 7 new tests. Shipped in `fix/tutorial-integration-bugs`.

~~**#694 — `get_context_data` includes non-serializable class attributes, corrupting state**~~ ✅ — `ContextMixin.get_context_data()` now skips class-level attributes that fail a JSON serialisability probe. `TutorialMixin` stores steps as `_tutorial_steps` with a read-only property. 14 new tests. Shipped in `fix/tutorial-integration-bugs`.

### Milestone: v0.4.3 — HTTP Fallback & Template Engine Fixes

*Goal:* Fix critical bugs found during djustlive.com production deployment that make djust unusable without WebSocket. These are all P0/P1 blockers for any real-world deployment behind proxies, with django-tenants, or where WebSocket connectivity is unreliable.

~~**#696 — `{% csrf_token %}` renders as literal `CSRF_TOKEN_NOT_PROVIDED`**~~ ✅ — Rust engine now renders empty when no token in context; Python injects real token in `_sync_state_to_rust()`; client.js falls through to cookie. Merged as PR #708.

~~**#705 — HTTP fallback POST replaces page with logged-out render**~~ ✅ — Apply `_apply_context_processors()` before `render_with_diff()` in the POST handler so auth context (user, perms, messages) is available during re-render. Merged as PR #710.

~~**#706 — WebSocket 404 with django-tenants**~~ — Closed as nginx configuration issue (not a framework bug). Upgrade headers must be explicitly forwarded by the ingress. Documented in issue comments.

~~**#707 — Rust engine HTML-escapes `<script>` tag content**~~ — Closed as by-design. `|safe` and `|json_script` filters already handle this. Documented in issue comments.

~~**#711 — tech-debt: wrap HTTP fallback context processor cleanup in try/finally**~~ ✅ — Wrapped render_with_diff() in try/finally so cleanup always runs. Merged as PR #714.

~~**#712 — tech-debt: add regression test for authenticated HTTP fallback render**~~ ✅ — 4 new tests: auth POST, anonymous POST, attr cleanup, cleanup-on-error. Merged as PR #714.

~~**#713 — Rust renderer: honor Django DATE_FORMAT/DATETIME_FORMAT settings**~~ ✅ — New `apply_filter_with_context()` checks context for format settings. Python injects Django settings into Rust context. Merged as PR #714.

~~**#703 — Incremental Rust state sync silently skips derived context vars**~~ ✅ — Already fixed in commits `94d37692` and `97f7b7aa` (same day as issue filing). `_collect_sub_ids()` cascades change detection to nested sub-objects. Verified with reproduction script.

~~**#719 — Rust `|date` filter doesn't work on DateField**~~ ✅ — Added NaiveDate fallback parsing in `format_date()` for bare date strings like "2026-03-15". Falls back to midnight UTC. Merged as PR #720.

~~**#715 — HTML-escape CSRF token value in renderer.rs**~~ ✅ — Manual `.replace()` chain for &, ", <, > on the token value. Merged as PR #721.

~~**#716 — Log warning for bare `except` in rust_bridge.py**~~ ✅ — Changed to `logging.warning()` with `exc_info=True`. Merged as PR #721.

~~**#717 — Unify GET/POST context processor application pattern**~~ ✅ — New `_processor_context()` context manager replaces manual try/finally. Merged as PR #721.

~~**#718 — Python integration test for DATE_FORMAT settings injection**~~ ✅ — 4 tests in `test_date_format_injection.py`: injection, TIME_FORMAT, explicit override, no-op without Rust view. Merged as PR #721.

~~**#722 — tech-debt: use `filters::html_escape()` for CSRF token**~~ ✅ — Replaced manual `.replace()` chain with shared `filters::html_escape()`. Merged as PR #727.

~~**#723 — tech-debt: move contextmanager import to module level**~~ ✅ — Moved from class body to module-level import. Merged as PR #727.

~~**#724 — tech-debt: wire `_processor_context` into GET path or fix docstring**~~ ✅ — Fixed docstring to say "POST (HTTP fallback) path". Merged as PR #727.

~~**#725 — tech-debt: add negative test for `|date` filter**~~ ✅ — 4 tests: invalid date, non-date string, empty string, partial date. Merged as PR #727.

~~**#726 — tech-debt: document `|date` filter Django compatibility gaps**~~ ✅ — Doc comment on `format_date()` listing supported vs unsupported input types. Merged as PR #727.

### Milestone: v0.4.5 — Server-Side Render Performance

*Goal:* Reduce server-side render overhead from ~45ms to ~25ms for large pages (304KB HTML, 17 sections). The client side is now optimized (5ms) — the remaining bottleneck is the Rust html5ever parse (19ms), HTML serialization (6ms), and Python overhead (17ms).

~~**Cache VDOM subtrees for `dj-update="ignore"` sections**~~ ✅ — `splice_ignore_subtrees()` reuses old VDOM children for ignored nodes; `cache_ignore_subtree_html()` caches HTML for `to_html()` skip. Rust serialize: 5.8ms → 0.7ms. Merged as PR #735.

~~**Skip `to_html()` serialization for unchanged VDOM subtrees**~~ ✅ — Solved by the `cached_html` field on VNode, populated by `cache_ignore_subtree_html()`. Merged as PR #735.

~~**Reduce Python→Rust serialization overhead**~~ ✅ — Fast path for primitives: skip `_collect_safe_keys()` recursion and `normalize_django_value()` traversal for int/float/bool/None/str. Direct SafeString check for strings. Merged as PR #736.

~~**WebSocket close race on TurboNav (#732)**~~ ✅ — Suppress onerror when `_intentionalDisconnect` is true; don't call `close()` on CONNECTING websockets. Merged as PR #734.

~~**Per-node template dependency map (#737 phase 1)**~~ ✅ — `extract_per_node_deps()` in parser.rs computes `HashSet<String>` per top-level node. Merged as PR #738.

~~**Changed keys bridge Python→Rust (#737 phase 2)**~~ ✅ — `set_changed_keys()` on RustLiveViewBackend, called from `_sync_state_to_rust()`. Merges across multiple calls. Merged as PR #738.

~~**Partial template render + VDOM splice (#737 phase 3)**~~ ✅ — `render_nodes_partial()` skips unchanged nodes, `render_nodes_collecting()` populates cache on first render. Template render 1.4ms→0.1ms. Merged as PR #738.

~~**Lazy context via dependency map (#737 phase 4)**~~ ✅ — Investigation complete: the incremental sync in `_sync_state_to_rust()` already only sends changed keys to Rust (3-layer detection at lines 299-330), and SafeString/normalization scanning only runs on the changed subset. `get_context_data()` is user code that can't be lazily evaluated without API changes. The 20ms Python overhead is dominated by `get_context_data()`, `sync_to_async`, and Django session access — none of which benefit from the dep map. Closed as already optimized.

~~**#758 — eval_handler dry_run misses bulk ORM writes**~~ ✅ **Shipped in v0.4.5 (PR #769)** — `DryRunContext` now patches `QuerySet.update` / `QuerySet.delete` / `bulk_create` / `bulk_update` in addition to `Model.save` / `Model.delete`.

~~**#759 — DryRunContext._uninstall swallows setattr errors**~~ ✅ **Shipped in v0.4.5 (PR #765)** — Restore failures now log at warning level instead of silently continuing with a wrapped `Model.save`.

~~**#760 — observability dry_run tests over-claim what they verify**~~ ✅ **Shipped in v0.4.5 (PR #766)** — Test assertions tightened with explicit mock verification.

~~**#761 — client.js unguarded console.log violates project rule**~~ ✅ **Shipped in v0.4.5 (PR #768)** — All client-side logs now gated on `globalThis.djustDebug` or the `djLog()` helper.

~~**#763 — hot-reload sends 14KB empty-patch message on unrelated file changes**~~ ✅ **Shipped in v0.4.5 (PR #767)** — Empty-patch early-return when the trigger was a file-watch event.

### Milestone: v0.5.0 — Full Package Consolidation

*Goal:* Fold all five runtime packages into `djust` core as optional extras. One install, one version, one CHANGELOG. `pip install djust` stays lean; `pip install djust[all]` gets everything. Revised 2026-04-18 to include all packages in a single milestone (previously split across v0.5.0/v0.5.1/v0.5.2).

**Package consolidation: fold all 5 runtime packages into djust core as extras ([ADR-007](docs/adr/007-package-taxonomy-and-consolidation.md))** — Move each package's source into `python/djust/<name>/`, add `[project.optional-dependencies]` entries in pyproject.toml, update all internal imports, ship final standalone versions as thin compat shims with `DeprecationWarning`, update downstream consumers (djust.org, djustlive, demo_project). Tests merged into djust's suite with pytest markers.

Execute in order (smallest → largest to amortize risk):

1. **`djust-auth` → `djust[auth]`** (879 LOC, 13 files) — Django-generic auth mixins. Move to `python/djust/auth/`. Extra deps: none beyond Django. Shim: final `djust-auth` release re-exports from `djust.auth` with DeprecationWarning.

2. **`djust-tenants` → `djust[tenants]`** (3,277 LOC, 21 files) — Multi-tenant schema isolation. Move to `python/djust/tenants/`. Sub-extras: `tenants-redis`, `tenants-postgres` for backend-specific deps. Currently has optional djust dep → becomes unconditional once inside core.

3. **`djust-admin` → `djust[admin]`** (3,878 LOC, 23 files) — Admin UI extensions. Move to `python/djust/admin_ext/` (avoid collision with `django.contrib.admin`). Already depends on djust ≥0.3.0rc5.

4. **`djust-theming` → `djust[theming]`** (49,105 LOC, 176 files) — CSS theming engine + design tokens. Move to `python/djust/theming/`. Currently Django-generic (no djust dep) → will gain implicit djust dep once inside core. Extra deps: any theming-specific packages (Sass, etc.).

5. **`djust-components` → `djust[components]`** (99,681 LOC, 371 files) — Pre-built UI component library. Move to `python/djust/components/`. Largest fold (~100K LOC). Already depends on djust ≥0.3.0rc5. May have its own template tags, static assets, management commands — merge carefully. Check for Cargo.toml (Rust components?).

Per-package checklist:
- [ ] Create `python/djust/<name>/` in djust repo
- [ ] Move source files preserving directory structure
- [ ] Update all imports (`from djust_<name>` → `from djust.<name>`)
- [ ] Add `[project.optional-dependencies] <name> = [...]` to pyproject.toml
- [ ] Add `__all__` exports for backward compat
- [ ] Ship final standalone version as compat shim with DeprecationWarning
- [ ] Update downstream: djust.org, djustlive, demo_project
- [ ] Merge test suite (pytest markers: `pytest -m auth`, `pytest -m components`, etc.)
- [ ] CHANGELOG entry
- [ ] Close open issues on old repo

~~**Rust VDOM diff does not detect attribute changes inside `|safe` HTML blobs ([#783](https://github.com/djust-org/djust/issues/783))**~~ ✅ — Originally attributed to PR #779 (container value equality tracking), but the downstream-consumer regression test stayed red after that — PR #779 only fixed the Python-side `id()` comparison. True root cause found 2026-04-20: `crates/djust_templates/src/parser.rs::extract_from_nodes` had no arm for nested `Include` / `CustomTag` / `BlockCustomTag` / `InlineIf` Nodes, so their variable refs (or `"*"` wildcard) never bubbled up to the enclosing `{% if %}` / `{% for %}` / `{% with %}`'s dep set. In a deep wrapper chain (`{% extends %} → {% block %} → {% if %} → {% include %} → {{ field_html.x|safe }}`), changing only a key referenced inside the innermost layer left the wrapper's dep set unintersected with `changed_keys` — partial render reused the cached fragment, text-region fast-path found identical old/new HTML, returned `patches=[]` with `diff_ms: 0`. Fix: propagate `"*"` from nested `Include`/`CustomTag` and extract non-literal vars from `InlineIf`'s three expressions. 7 new regression tests in `tests/test_rust_vdom_safe_diff_783.py`. Fixed a latent sibling bug (`{{ x if cond else y }}` inside `{% for %}`) in the same commit.

**Dep-extractor hardening ([#783](https://github.com/djust-org/djust/issues/783) follow-up — P0)** — The #783 class of bug is structural: `extract_from_nodes` is a ~200-line `match` with a silent `_ => {}` default arm. Any new `Node` variant added to `parser.rs` is automatically dep-less until someone adds an arm, and nothing fails loudly. Three-part hardening pass to turn this silent failure mode into an explicit opt-in:

1. **Unit tests for `extract_per_node_deps`** — new `mod tests` inside `parser.rs` with table-driven assertions: one row per AST shape (`{{ a|f:b }}`, `{% if c %}{% include "x" %}{% endif %}`, `{% for k,v in d.items %}{{ v|safe }}{% endfor %}`, `{% extends %} → {% block %} → {% with %} → {% custom_tag %}`, inline-if inside inline-if, etc.). Asserts expected deps / `"*"` membership. ~80 lines Rust.

2. **Exhaustiveness check across `Node` variants** — a test that instantiates a dummy of every `Node` variant, calls `extract_per_node_deps` on it, and fails if the result is empty UNLESS the variant appears in an explicit `NO_VARS` allow-list (`Text`, `Comment`, `CsrfToken`, `Static`, `TemplateTag`, `Now`, `Extends`, `Load`). Breaks compilation (or the test) the moment someone adds a new variant without touching the extractor. ~40 lines Rust.

3. **Partial-render correctness harness** — pytest helper that renders a template twice (baseline + mutation), then re-runs the mutation path with `node_html_cache` cleared as a control, and asserts the two HTMLs are byte-identical. Catches any dep miss end-to-end regardless of Node type or wrapper depth. Added to `tests/test_rust_vdom_safe_diff_783.py` as a parametrized helper; applied to a matrix of nesting patterns (no wrapper, `if`, `for`, `with`, `block`, nested `extends`, `include`, custom tag). ~120 lines Python.

Rationale: #783 is the *second* time a text-region-fast-path + dep-tracking bug has silently dropped correctness (first was #774, fixed by #779). The fast-path returns `patches=[]` with `diff_ms: 0` when reality is "changes were missed" — indistinguishable from "nothing changed" without a correctness oracle. This harness is the oracle.

~~**`assign_async` / `AsyncResult` (promoted from v0.7.0)**~~ ✅ **Shipped in PR feat/async-rendering-v050** — High-level async data loading inspired by Phoenix's `assign_async` and React's Suspense. Wrap a function in `assign_async()` — the template receives an `AsyncResult` with `.loading`, `.ok`, `.failed` states and renders accordingly. Multiple async assigns load concurrently. Auto-cancels on navigation via `cancel_async("assign_async:<name>")`. Nested async loading within components enables independent loading boundaries (one slow query doesn't block the entire page). *Promoted from v0.7.0 because this is the #1 pattern for building responsive dashboards — every panel loads independently with its own skeleton state. Without this, developers either block the entire mount on the slowest query or manually wire up `start_async` + loading flags for every data source. Phoenix added this in 0.19 and it immediately became the default pattern for all data loading.*

```python
# Target API
class DashboardView(LiveView):
    def mount(self, request, **kwargs):
        self.assign_async('metrics', self._load_metrics)
        self.assign_async('notifications', self._load_notifications)
        # Template renders loading states independently:
        # {% if metrics.loading %}<div class="skeleton">{% endif %}
        # {% if metrics.ok %}{{ metrics.result }}{% endif %}
        # {% if metrics.failed %}Error: {{ metrics.error }}{% endif %}

    async def _load_metrics(self):
        return await expensive_query()
```

~~**Temporary assigns**~~ ✅ **Already shipped in an earlier release; ROADMAP entry was laggy.** Feature lives at `LiveView._initialize_temporary_assigns` / `_reset_temporary_assigns` with exclusion from change tracking in `mixins/rust_bridge.py:519-522`. A dedicated regression test (`tests/unit/test_temporary_assigns.py`) was added in PR feat/async-rendering-v050 — prior coverage was indirect (context processor, on_mount, testing-utils suites). Original ROADMAP description (kept for posterity): Phoenix's most critical memory optimization, completely absent from djust today. `temporary_assigns` resets specified attributes to a default value *after every render*, so the server doesn't hold large collections in memory between events. Without this, a chat app with 10,000 messages keeps all 10,000 in server memory for every connected user — even though only the last 50 are visible. With temporary assigns, the server renders the full list once, sends the diff, then resets `self.messages = []` — the client already has the DOM, the server doesn't need the data anymore. New messages append via streams. API: `temporary_assigns = {'messages': [], 'search_results': []}` class attribute, or `self.temporary_assign('messages', [])` in `mount()`. The render pipeline checks `temporary_assigns` after each render cycle and resets the values. ~60 lines Python. *This is not optional for production apps with large lists. Phoenix has had this since 0.4.0 (2019) and it's used in virtually every app that displays collections. Without it, djust apps will hit memory limits at modest scale. A chat room with 100 concurrent users × 10,000 messages × ~1KB per message = ~1GB of memory just for message state. With temporary assigns: ~0. This is the single highest-ROI feature for production readiness.*

```python
# Target API
class ChatView(LiveView):
    temporary_assigns = {'messages': []}

    def mount(self, request, **kwargs):
        self.messages = Message.objects.order_by('-created')[:50]
        # After first render, self.messages resets to []
        # Client already has the DOM — server doesn't need the data

    def handle_info(self, message):
        if message['type'] == 'new_message':
            self.messages = [message['data']]  # Append one, reset after render
```

~~**Suspense boundaries (`{% dj_suspense %}`)**~~ ✅ **Shipped in PR feat/async-rendering-v050** — Explicit `await="var1,var2"` syntax; fallback renders via Django template loader (or a built-in default skeleton); failed-state renders an error div with an HTML-escaped message; nesting composes naturally. Block handler registered in `python/djust/components/suspense.py`, no Rust changes. Template-level loading boundaries that wrap sections dependent on `assign_async` data. When the async data is loading, the suspense boundary renders a fallback (skeleton, spinner, or custom template). When data arrives, the boundary swaps to the real content with an optional transition. React's `<Suspense>` transformed how developers think about loading states — instead of `{% if data.loading %}` conditionals scattered through templates, you wrap sections declaratively. API: `{% dj_suspense fallback="skeleton.html" %}{{ metrics }}{% enddj_suspense %}` or inline: `{% dj_suspense %}<div class="skeleton h-20">{% enddj_suspense %}...{% enddj_suspense_content %}{{ metrics }}{% enddj_suspense_content %}`. Multiple suspense boundaries on one page load independently — a slow query in one section doesn't block the others. Nested suspense boundaries cascade (inner resolves independently of outer). Implementation: the Rust template engine emits placeholder markers for unresolved `AsyncResult` values; the client swaps them when the server pushes resolved data. ~80 lines Python + ~40 lines JS + Rust template tag. *This is the declarative counterpart to `assign_async` — without it, every async section needs manual `{% if x.loading %}` / `{% if x.ok %}` conditionals, which is verbose and error-prone. React proved that Suspense boundaries are the right abstraction for async rendering.*

```html
<!-- Target API in templates -->
<div class="dashboard">
  {% dj_suspense fallback="components/metric_skeleton.html" %}
    <div class="metric-card">{{ metrics.total_users }}</div>
  {% enddj_suspense %}

  {% dj_suspense fallback="components/chart_skeleton.html" %}
    <canvas dj-hook="Chart" data-values="{{ chart_data }}"></canvas>
  {% enddj_suspense %}
  <!-- Each section loads independently — fast data shows instantly -->
</div>
```

**Named slots with attributes (Phoenix `<:slot>` parity)** — Phoenix's slot system lets parent templates pass named content blocks *with attributes* into components. This is strictly more powerful than Django's `{% block %}` (which has no attributes) or basic `children` passing. Named slots enable composable patterns like tables where the parent defines columns with headers and cell renderers. API: `{% slot header label="Name" sortable=True %}{{ item.name }}{% endslot %}` in the parent, `{% render_slot header %}` in the component template with access to slot attributes via `{{ slot.label }}`. Multiple slots of the same name create a list (essential for table columns, tab panels, accordion sections). Implementation: slots are collected during template parsing and passed as structured data to the component's context. ~120 lines Python + Rust template support. *This is the missing piece for building real component libraries. Without named slots with attributes, components can't express patterns like "here are my columns, each with a header label and a cell renderer" — which is the foundation of every table, tab, and accordion component. Phoenix's slot system is what made HEEx components genuinely composable.*

```python
# Parent template usage:
# {% component "data_table" rows=users %}
#   {% slot col label="Name" sortable=True %}{{ row.name }}{% endslot %}
#   {% slot col label="Email" %}{{ row.email }}{% endslot %}
#   {% slot col label="Role" %}{{ row.get_role_display }}{% endslot %}
#   {% slot empty %}No users found.{% endslot %}
# {% endcomponent %}

# Component template (data_table.html):
# <table>
#   <thead><tr>
#     {% for col in slots.col %}
#       <th {% if col.attrs.sortable %}dj-click="sort" dj-value-field="{{ col.attrs.label }}"{% endif %}>
#         {{ col.attrs.label }}
#       </th>
#     {% endfor %}
#   </tr></thead>
#   <tbody>
#     {% for row in rows %}
#       <tr>{% for col in slots.col %}<td>{% render_slot col %}</td>{% endfor %}</tr>
#     {% empty %}
#       <tr><td colspan="{{ slots.col|length }}">{% render_slot slots.empty.0 %}</td></tr>
#     {% endfor %}
#   </tbody>
# </table>
```


```python
# Component usage in parent template:
{% component "button" variant="primary" class="mt-4" aria-label="Save" data-testid="save-btn" %}
# Component template renders: <button class="btn btn-primary mt-4" aria-label="Save" data-testid="save-btn">
```

**Function Components (stateless render functions)** — Lightweight components that are just a Python function returning HTML, with no WebSocket connection, no state, and no lifecycle. Phoenix's `Phoenix.Component` module (added in 0.18) transformed how people write UIs — most "components" are stateless and don't need the overhead of a LiveComponent. API: `@component` decorator on a function that takes a dict of assigns and returns a string. Callable from templates via `{% call button variant="primary" %}Click me{% endcall %}`. The Rust engine resolves these at render time with zero overhead. ~150 lines Python + Rust template support.

```python
from djust import component

@component
def button(assigns):
    variant = assigns.get('variant', 'default')
    children = assigns['children']
    return f'<button class="btn btn-{variant}">{children}</button>'
```

*This is the missing middle ground between "write raw HTML" and "create a full LiveComponent." 80% of reusable UI pieces (buttons, cards, badges, icons, alert boxes) are stateless. Forcing developers to create a LiveComponent class for a styled button is the kind of friction that makes people reach for React instead. Phoenix learned this lesson and added function components — djust should too.*

**Declarative component assigns (Phoenix 1.0 parity)** — Declare expected assigns with types, defaults, and required/optional status on LiveComponents and function components. Phoenix's `attr :name, :string, required: true` and `slot :inner_block, required: true` macros catch misconfiguration at compile time. djust equivalent: class-level `assigns` declaration validated at mount time, with clear error messages in DEBUG mode. This enables: auto-generated component documentation, IDE autocomplete for component attributes, runtime validation that catches typos early, and automatic type coercion (string → int for numeric assigns). ~120 lines Python.

```python
from djust import LiveComponent, Assign

class Button(LiveComponent):
    assigns = [
        Assign('variant', type=str, default='default', values=['default', 'primary', 'danger']),
        Assign('size', type=str, default='md'),
        Assign('disabled', type=bool, default=False),
    ]
    slots = ['inner_block']  # Required slot (children)
    template_name = 'components/button.html'
```

~~**`JS.ignore_attributes` equivalent (Phoenix 1.1 parity)**~~ ✅ **Shipped in v0.5.0** — `<dialog dj-ignore-attrs="open">` / `<div dj-ignore-attrs="data-lib-state, aria-expanded">`. Comma-separated opt-out list; VDOM `SetAttr` patches for listed keys are skipped. See `python/djust/static/djust/src/31-ignore-attrs.js` + the guard in `12-vdom-patch.js::applySinglePatch` (`case 'SetAttr'`).

~~**Colocated JS hooks with namespacing (Phoenix 1.1 parity)**~~ ✅ **Shipped in v0.5.0** — `{% colocated_hook "Chart" %}...{% endcolocated_hook %}` emits a `<script type="djust/hook" data-hook="Chart">` tag with a `/* COLOCATED HOOK: Chart */` auditor banner; client runtime walks `script[type="djust/hook"]` on init and after each VDOM morph and registers each body as `window.djust.hooks[name]`. Namespacing is opt-in via `DJUST_CONFIG = {"hook_namespacing": "strict"}` (prefixes hook name with `<view_module>.<view_qualname>`); per-tag opt-out with `{% colocated_hook "X" global %}`. See `python/djust/static/djust/src/32-colocated-hooks.js`, `python/djust/templatetags/live_tags.py::ColocatedHookNode`, `docs/website/guides/hooks.md`.

~~**`UploadWriter` — Raw upload byte stream access (Phoenix 1.0 parity)**~~ ✅ **Shipped in v0.5.0** — `djust.uploads.UploadWriter` base class + `BufferedUploadWriter` helper. `allow_upload('avatar', writer=S3Writer)` bypasses disk buffering entirely: writer instance is created lazily on the first chunk with `(upload_id, filename, content_type, expected_size)`, `open()` is called once, `write_chunk(bytes)` for each client chunk, `close() -> Any` on completion (return value stored on `entry.writer_result` and templated as `{{ entry.writer_result }}`), `abort(error: BaseException)` on any failure path (open/write raised, client cancelled, size-limit hit, WS disconnect via `UploadManager.cleanup()`). `BufferedUploadWriter` accumulates raw 64 KB client chunks until `buffer_threshold` (default 5 MB = S3 MPU minimum) then calls `on_part(bytes, part_num)` + `on_complete()`. Legacy disk path untouched when `writer=` is omitted. Documented in `docs/website/guides/uploads.md`.

~~**Rust template engine parity**~~ ✅ **(v0.5.0)** — ~~Close the remaining gaps: model attribute access via PyO3 `getattr` fallback, `&quot;` escaping in attribute context, broader custom tag handler support.~~ Shipped as a single PR: PyO3 `getattr` fallback with PyObject sidecar on `Context` (templates now reference Django models directly), dedicated `html_escape_attr` split with parse-time `in_attr` classification on every `Node::Variable`, and `register_assign_tag_handler()` for context-mutating tags (returns `dict[str, Any]` merged into context). Known limitations left as future work: loader access for block handlers (2b) and parent-tag propagation for nested handlers (2c).

~~**Database change notifications (PostgreSQL LISTEN/NOTIFY → LiveView push)**~~ ✅ **Shipped in v0.5.0** — `python/djust/db/decorators.py`, `python/djust/db/notifications.py`, `python/djust/mixins/notifications.py`. `@notify_on_save` decorator hooks `post_save` / `post_delete` → `pg_notify`; `self.listen(channel)` in `mount()` joins the `djust_db_notify_<channel>` Channels group; `handle_info(message)` receives `{"type": "db_notify", "channel": ..., "payload": ...}`. Process-wide `PostgresNotifyListener` on a dedicated `psycopg.AsyncConnection` (outside Django's pool, auto-reconnect on drop). Channel names strictly validated (`^[a-z_][a-z0-9_]{0,62}$`) — load-bearing because Postgres NOTIFY takes no bind parameters for the channel. `send_pg_notify()` helper for Celery tasks / management commands. See `docs/website/guides/database-notifications.md`.

```python
# Target API
from djust import LiveView
from djust.db import notify_on_save

@notify_on_save  # Auto-sends pg_notify on Order.save()
class Order(models.Model):
    status = models.CharField(max_length=20)

class OrderDashboardView(LiveView):
    def mount(self, request, **kwargs):
        self.orders = list(Order.objects.filter(status='pending'))
        self.listen('orders')  # Subscribe to pg_notify channel

    def handle_info(self, message):
        if message['type'] == 'db_notify':
            self.orders = list(Order.objects.filter(status='pending'))
```

~~**Virtual/windowed lists (`dj-virtual`)**~~ ✅ **Shipped in v0.5.0** — `python/djust/static/djust/src/29-virtual-list.js`. Render only the visible portion of large lists, recycling DOM elements as the user scrolls. `<div dj-virtual="items" dj-virtual-item-height="48" dj-virtual-overscan="5">` renders ~20-30 visible items plus overscan, even if `items` has 10,000 entries. Fixed-height model via `dj-virtual-item-height`; variable-height deferred to v0.5.1. See `docs/website/guides/large-lists.md`.

~~**`dj-viewport-top` / `dj-viewport-bottom` — Bidirectional infinite scroll**~~ ✅ **Shipped in v0.5.0** — `python/djust/static/djust/src/30-infinite-scroll.js` and `stream()` `limit=` kwarg on `StreamsMixin`. Once-per-entry firing semantics matches Phoenix; re-arm via `djust.resetViewport(container)` or by replacing the sentinel child. `stream_prune` op trims children from the opposite edge so chat / feed / log patterns cap DOM growth. See `docs/website/guides/large-lists.md`.

~~**Service worker core improvements**~~ ✅ **Shipped in v0.5.0** — Opt-in SW at `python/djust/static/djust/service-worker.js` registered via `djust.registerServiceWorker({ instantShell: true, reconnectionBridge: true })`. Instant page shell (SW caches first-navigate response split into shell + main; subsequent navigates serve shell immediately and swap `<main>` innerHTML via `X-Djust-Main-Only: 1` header handled by `djust.middleware.DjustMainOnlyMiddleware`). WebSocket reconnection bridge (client wraps `sendMessage` to `postMessage` buffered payloads to SW during disconnect, capped at 50/connection; replays via `DJUST_DRAIN` on reconnect). 17 tests (10 JS + 7 Python). See `docs/website/guides/service-worker.md`.

### Milestone: v0.5.1 — HTTP API Headline + Developer Experience, Testing & Form Patterns

*Goal:* Ship the **auto-generated HTTP API from `@event_handler`** as the headline feature (unlocks mobile, S2S, CLI, and AI-agent callers). On the developer-experience side: ship the testing utilities, error overlay, form patterns, and computed state that transform the daily development experience. The DX items were split from v0.5.0 to ship the core async/component primitives faster; the API work was pulled forward from v0.7.0 because its strategic cost — every non-browser consumer of djust apps — is paid on every day it ships late.

**Auto-generated HTTP API from `@event_handler` — P1 HEADLINE ([ADR-008](docs/adr/008-auto-generated-http-api-from-event-handlers.md))** — Opt-in `@event_handler(expose_api=True)` exposes a handler at `POST /djust/api/<view_slug>/<handler_name>/` with an auto-generated OpenAPI schema entry. The handler itself is unchanged — same signature, same `validate_handler_params` coercion, same `@permission_required` / `@rate_limit` stack, same assigns-diff response. This is a **transport adapter**, not a new framework surface: everything security-relevant lives in the existing decorator stack and runs identically regardless of transport. Unlocks four caller classes that cannot reach djust today: (1) **mobile/native clients** that don't hold WebSockets, (2) **server-to-server integrations** and CLI scripts, (3) **cron jobs** firing one-shot actions, and (4) **AI agents** that consume OpenAPI-described tools — direct plug-in for ADR-002/003 AssistantMixin work. Manifesto principle #4 ("One Stack, One Truth") is preserved: no parallel serializer hierarchy, no DRF view classes, no "validation runs in two places" drift. Implementation is ~600-800 LOC Python: a dispatch view (`djust_api_dispatch(request, view_slug, handler_name)`), URL wiring via `djust.urls.api_patterns()`, a pluggable auth hook (default honors existing `login_required` / `permission_required` / `check_view_auth`), an OpenAPI 3.1 generator that walks all `@event_handler(expose_api=True)` sites via the existing `get_handler_signature_info()`, and the `expose_api=True` kwarg plumbing in `@event_handler`. Rate limiting shares the same token bucket as the WS path so a handler cannot be abused by switching transports. Response shape mirrors the WS assigns-diff format — clients with a local state cache can apply patches without a full refetch. Tests include: handler accessible via HTTP with correct permissions, handler NOT accessible when `expose_api=False`, coercion parity between WS and HTTP, rate limit shared, OpenAPI schema validates against the 3.1 spec, and a regression that a handler change only needs to happen in one place to affect both transports.

~~**Transport-conditional API returns (`_api_request` flag + `@api_returns` decorator) — P2 follow-up to ADR-008**~~ ✅ **Shipped in v0.5.1** as `api_response()` convention + `@event_handler(expose_api=True, serialize=...)` override — simpler than the originally-scoped two-decorator form. Three-tier resolution on the HTTP path (zero overhead on WS): per-handler `serialize=` wins when set; otherwise the view's `api_response(self)` runs (DRY convention — one method, many handlers); otherwise the handler return value passes through. `serialize=` accepts a callable (arity-detected) or a method-name string. Async-safe. `self._api_request = True` flag kept as an escape hatch. 22 tests. See `docs/website/guides/http-api.md` under "Transport-conditional returns". (`python/djust/decorators.py`, `python/djust/api/dispatch.py`)

*Why HEADLINE for v0.5.1 (pulled forward from v0.7.0):* ADR-008 is a strategic inflection point. Every LLM-agent platform consumes OpenAPI; every mobile team avoids WebSocket-first frameworks; every S2S integration wants plain HTTP. Shipping this in v0.5.1 makes djust a credible back-end choice for those workloads — not just a reactive-UI framework — a full two minor releases earlier than originally scoped. Cost is low because all security-relevant pieces already exist (decorator metadata, `validate_handler_params`, `@permission_required`, rate-limit buckets, `get_handler_signature_info`). Scoped per ADR-008 §"Decision" + §"Design sketch"; does NOT include streaming responses (HTTP/2 SSE deferred) or the GraphQL-style batching mentioned in ADR-008 §"Out of scope". Server functions (in-browser RPC) stay in v0.7.0 — they reuse the dispatch-view router landing here.

~~**Package consolidation: fold `djust-theming` into core** ([ADR-007](docs/adr/007-package-taxonomy-and-consolidation.md))~~ ✅ **Shipped in v0.5.0 (PR #772)** — Phase 2 of the three-phase consolidation landed as part of the v0.5.0 "Full Package Consolidation" milestone rather than slipping to v0.5.1. `djust_theming/` (~37.6K LOC) was moved to `python/djust/theming/` with `djust-theming 0.5.0` shipping as a compat shim. Retained in the ROADMAP for historical context; sunset tracked under v0.6.0 Phase 4.

~~**LiveView testing utilities**~~ ✅ **Shipped in v0.5.1** (7 methods + 21 tests in `LiveViewTestClient`). `assert_push_event`, `assert_patch`, `assert_redirect`, `render_async`, `follow_redirect`, `assert_stream_insert`, `trigger_info` all match the v0.5.1 roadmap spec. Full user guide at `docs/website/guides/testing.md`. See also the priority matrix row above.

```python
# Target API
from djust.testing import LiveViewTestClient

async def test_search_with_debounce(self):
    view = await LiveViewTestClient.mount(SearchView, user=self.user)
    await view.type('#search-input', 'django')  # simulates dj-model input
    await view.assert_has_element('.search-results')
    await view.assert_push_event('highlight', {'query': 'django'})
```

~~**Error overlay (development mode)**~~ ✅ **Shipped in v0.5.1** — `36-error-overlay.js` renders a dev-only full-screen panel on `djust:error`. Shows the error message, triggering event, traceback, hint, and validation details. Gated on `window.DEBUG_MODE` so production ships nothing. 10 JSDOM tests. See `docs/website/guides/error-overlay.md`.

~~**`@computed` decorator for derived state**~~ ✅ **Shipped in v0.5.1rc1** (State & computation primitives batch) — `@computed("dep1", "dep2")` memoizes derived values keyed on shallow-fingerprint of listed deps; plain `@computed` retains property semantics. See `python/djust/decorators.py`.

```python
from djust.decorators import computed

class ProductView(LiveView):
    @computed('items', 'tax_rate')
    def total_price(self):
        subtotal = sum(i['price'] * i['qty'] for i in self.items)
        return subtotal * (1 + self.tax_rate)
```

~~**`dj-lazy` — Lazy component loading**~~ ✅ **Lazy LiveView hydration shipped in PR #54** (`python/djust/static/djust/src/13-lazy-hydration.js`). `<div dj-view="..." dj-lazy>` (and `dj-lazy="click|hover|idle"`) defers WebSocket connection + LiveView mount until the element enters the viewport (or the named trigger fires). Note: this covers full LiveView hydration — deferred rendering of *individual LiveComponent instances* within an already-mounted view is a narrower variant that remains unshipped and can be picked up if a user actually needs it. Retained in ROADMAP for completeness.

~~**Component context sharing**~~ ✅ **Shipped in v0.5.1rc1** (State & computation primitives batch) — `self.provide_context(key, value)` / `self.consume_context(key, default)` walk the `_djust_context_parent` chain. Scoped per render tree. See `python/djust/live_view.py`.

~~**`dj-trigger-action` — Bridge live validation to standard form POST**~~ ✅ **Shipped in v0.5.1rc1** (Form & submit polish batch) — `self.trigger_submit("#form-id")` pushes an event that submits the target form's native `.submit()` after validation. Form must opt in via `dj-trigger-action`. See `python/djust/mixins/push_events.py` and `python/djust/static/djust/src/34-form-polish.js`.

~~**Scoped loading states (`dj-loading`)**~~ ✅ **Shipped in v0.5.1rc1** (Form & submit polish batch) — `<div dj-loading="search">` shorthand auto-hides on register and shows only during in-flight `search` events. Coexists with existing `dj-loading.*` modifiers. See `python/djust/static/djust/src/10-loading-states.js`.

~~**Error boundaries**~~ ✅ **Shipped via the v0.5.0 components consolidation (PR #773)** — `python/djust/components/components/error_boundary.py` provides a style-agnostic error boundary for catching rendering errors within a LiveComponent subtree. See the components reference docs for usage.

~~**Nested form handling (`inputs_for`)**~~ ✅ **Shipped in v0.5.1** — `{% inputs_for formset as form %}` block tag in `djust.templatetags.djust_formsets` pairs with `djust.formsets.FormSetHelpersMixin` (and the direct `add_row` / `remove_row` helpers) for add/remove event handlers. Respects `max_num` / `absolute_max` caps; uses Django's standard `DELETE=on` protocol on remove. 16 tests in `python/djust/tests/test_formsets.py`. (commit 335cce26)

~~**Stable component IDs (React 19 `useId` equivalent)**~~ ✅ **Shipped in v0.5.1rc1** (State & computation primitives batch) — `self.unique_id(suffix="")` returns `djust-<viewslug>-<n>[-<suffix>]`, deterministic per logical position, reset at render boundaries. See `python/djust/live_view.py`.

~~**Native `<dialog>` element integration**~~ ✅ **Shipped in v0.5.1** — `dj-dialog="open|close"` attribute, MutationObserver-driven sync, 8 JSDOM tests. See `python/djust/static/djust/src/35-dj-dialog.js`.

~~**Automatic dirty tracking**~~ ✅ **Shipped in v0.5.1rc1** (State & computation primitives batch) — `self.is_dirty` / `self.changed_fields` / `self.mark_clean()` track which public view attrs differ from the post-mount baseline. Respects `static_assigns` and skips private attrs. See `python/djust/live_view.py`.

~~**Type-safe template validation (`manage.py djust_typecheck`)**~~ ✅ **Shipped in v0.5.1** — Python-side static analysis (walks LiveView subclasses, resolves each `template_name`, extracts referenced names via regex + AST extraction of class attrs / `self.x =` assigns / properties / literal `get_context_data` returns). Supports `{# djust_typecheck: noqa name #}` pragma, `strict_context = True` per-view opt-in, `DJUST_TEMPLATE_GLOBALS` setting. Flags: `--json`, `--strict`, `--app`, `--view`. 14 tests. See `docs/website/guides/typecheck.md`. *Chose pure Python regex+AST instead of Rust AST extraction — simpler to iterate and the perf headroom isn't needed for a CI check.*

~~**Multi-step form wizard primitive (`WizardMixin`)**~~ ✅ **Shipped in PR #632** (`python/djust/wizard.py`). Built-in support for multi-step forms (onboarding, checkout, surveys, registration) with step index management, per-step validation, back/forward navigation with state preservation, URL sync via `live_patch`, and `on_wizard_complete(step_data)` callback. API matches the original spec: `current_step`, `step_data`, `next_step()`, `prev_step()`. Retained in ROADMAP for historical context.

```python
# Target API
from djust import LiveView
from djust.wizard import WizardMixin, Step

class OnboardingView(WizardMixin, LiveView):
    steps = [
        Step('account', AccountForm, template='onboarding/account.html'),
        Step('profile', ProfileForm, template='onboarding/profile.html'),
        Step('preferences', PrefsForm, template='onboarding/prefs.html'),
    ]

    def wizard_complete(self, data):
        user = User.objects.create(**data['account'])
        Profile.objects.create(user=user, **data['profile'])
        self.put_flash('success', 'Welcome!')
        self.live_redirect(f'/dashboard/')
```

~~**`dj-no-submit` — Prevent enter-key form submission**~~ ✅ **Shipped in v0.5.1rc1** (Form & submit polish batch) — `<form dj-submit="save" dj-no-submit="enter">`. Document-level keydown listener; textareas, submit buttons, and modified Enter (Shift/Ctrl) unaffected. See `python/djust/static/djust/src/34-form-polish.js`.

### Milestone: v0.5.2 — Demo Harness Cleanup

*Goal:* Originally scoped around the `djust-components` fold, which actually shipped in v0.5.0 alongside auth / tenants / admin / theming (confirmed in the v0.5.0 retrospective). With the headline item retired, v0.5.2 becomes a narrow-scope cleanup release — the demo-project split into test harness + scaffold pointer.

~~**Package consolidation: fold `djust-components` into core ([ADR-007](docs/adr/007-package-taxonomy-and-consolidation.md) Phase 3)**~~ ✅ **Shipped in v0.5.0** as part of the "Full Package Consolidation" milestone. All 272 Python files already live under `python/djust/components/` (4.3 MB). The standalone `djust-components` repo continues to exist as a compat shim; its sunset is tracked under v0.6.0 Phase 4 along with auth/tenants/theming.

**Tech-debt drain (28 open issues, P1–P3)** — Overnight drain batch 2026-04-23. Process through pipeline-run grouping where related. Grouped as:

- **Real bugs** (P1): #930 FormArrayNode drops inner content, #932 tag_input missing `name=`, #935 3 pre-existing main test failures.
- **Security audit** (P1–P2): #921 redirect site audit for `url_has_allowed_host_and_scheme`, #922 javascript:/HTTPS-downgrade/path-traversal edge tests.
- **dj-remove / dj-transition / dj-transition-group follow-ups** (P2): #900 teardown dedupe, #901 2-token warn, #886 parser, #887 detached timer, #888 stabilize skipped tests, #905 reduce 700ms wallclock, #906 nested-group test.
- **Other JS observer fixes** (P2): #879 attr-removal miss, #882 dj-mutation pre-debounce, #880/#881 docs.
- **Mixin-replay** (P2): #892 UploadMixin schema change, #896 _restore_listen_channels cross-loop, #897 ADR for replay pattern.
- **Tooling** (P2): #908 CHANGELOG test-count check, #916 codeql-triage.sh, #934 CodeQL MaD for sanitize_for_log.
- **Mechanical cleanup** (P2): #914 redundant char check, #915 10 py-format-drift files, #933 gallery/registry dead path, #910 audit dep ceilings.
- **Larger / deferred** (P3): #797 variable-height virtual-list, #778 standalone package compat shims.

**Strip `examples/demo_project` down to a test harness — P3 (opportunistic)** — The directory currently plays two roles: (1) the pytest/playwright test-harness (settings.py, urls.py, asgi.py — maintained) and (2) ~12 pseudo-demo apps (`demo_app`, `djust_homepage`, `djust_demos`, `djust_forms`, `djust_tests`, `djust_docs`, `djust_rentals`, `djust_shared` — unmaintained, bit-rotting). The real user-facing starter template is the sibling `djust-scaffold` repo. Split the two: move the test-harness to `tests/test_project/`, delete the 12 demo apps, and point users at `djust-scaffold`. Critical-path effort is ~2 hours (dependency audit already done) — 5 real couplings require ports (`test_query_optimizer*.py` needs `djust_rentals` models → move to `tests/test_project/test_rentals/`; `test_demo_views.py` needs inline tenant view; playwright tests need `/tests/loading/`, `/cache/`, `/draft-mode/` routes ported into a minimal `test_playwright_views` app). Also touches `pyproject.toml` `DJANGO_SETTINGS_MODULE`, `Makefile` 8 targets, `.github/workflows/test.yml` playwright job, `tests/conftest.py` sys.path. Full plan with file-by-file audit in `docs/plans/strip-demo-project-to-test-harness.md`. *Benefit is non-mechanical: stops the public repo from shipping a pretend-maintained demo that contradicts the real starter (djust-scaffold). Smaller repo, faster CI checkout, clearer story. One purpose per tree.*

### Milestone: v0.5.7 — Deployment Ergonomics & Upload Feature Family

*Goal:* Clear the narrow-scope feature + bugfix queue that accumulated during the v0.5.6 security arc. Two framework cleanups (ALB-deployment friction, `get_state()` internal-attr leak) plus the three upload-transport features that branched off PR #819's `UploadWriter` work.

**`djust.A010` check — recognize proxy-trusted deployments (#890) — P1** — Current behavior: `A010` raises a hard error whenever `ALLOWED_HOSTS = ['*']` in production. Blocks every AWS ALB / Cloudflare / Fly.io / L7-load-balancer deployment where task private IPs rotate per redeploy/autoscale. The deployer has no enumeration option — the ALB target IP changes constantly. Current user workaround is `SILENCED_SYSTEM_CHECKS = ['djust.A010', 'djust.A011']` in `prod.py`, which works but defeats the check's intent. **Fix**: allow `'*'` in `ALLOWED_HOSTS` when `SECURE_PROXY_SSL_HEADER` is set AND a new `DJUST_TRUSTED_PROXIES` setting is non-empty — the deployer is explicitly asserting a trusted proxy terminates the request. Add a matching hint to A010's message. ~40 LOC in `python/djust/checks.py` + 3 tests (proxy-trusted path, untrusted path still errors, hint text). Real-world evidence: a downstream consumer AWS Fargate + ALB deployment. *v0.5.7 P1 because every production deployer hits this; the silencing workaround is a footgun.*

**`LiveView.get_state()` internal-attr filter (#762) — P1** — ~30 framework-internal attrs (`sync_safe`, `login_required`, `template_name`, `http_method_names`, `on_mount_count`, `page_meta`, `static_assigns_count`, ...) leak into `get_state()` and the `_debug.state_sizes` observability payload. Three consequences: state reasoning is noisier (user's real reactive state is swamped by framework config), `_snapshot_assigns` hashes all of this on every event (minor perf), and the observability debug endpoint payload balloons. **Fix**: non-breaking filter via `_FRAMEWORK_INTERNAL_ATTRS: frozenset[str]` set in `live_view.py`; `get_state()` + `_snapshot_assigns` skip matching keys. Covers Django `View`-inherited attrs too (`http_method_names`, `args`, `kwargs`). No user rename required. ~60 LOC + regression test that `get_state()` on an unmodified LiveView returns `{}` (or just the user's explicit assigns). Defer the breaking-rename to `_*` prefix to v0.7.0 if still wanted. *v0.5.7 P1 because the observability-debug noise directly hurts the MCP browser-tools UX shipping to developers.*

**Pre-signed S3 PUT URLs (#820) — P2** — Complement to PR #819's `UploadWriter`. Instead of `client → djust → S3` (bytes flow through the djust server), sign a pre-signed PUT URL on the server and let the client upload directly to S3. djust's role is only to sign the URL (fast) and observe completion via an S3 event notification. Different threat model — client bytes never touch djust's process — useful when bandwidth to djust is constrained or uploads are >100MB. Deliverables: `djust.contrib.uploads.s3_presigned.PresignedS3Upload` class + `dj-upload-mode="presigned"` client attribute + `on_upload_complete` hook triggered by the S3 event webhook. ~300 LOC + `boto3` as an optional extra (`djust[s3]`). ADR-adjacent to ADR-008. *v0.5.7 P2 because the existing `UploadWriter` covers most use cases; the presigned path is opt-in for high-volume flows.*

**Resumable uploads across WS disconnects (#821) — P2** — Current upload system (including `UploadWriter`) aborts mid-transfer if the WebSocket drops. Add a resumable-upload protocol matching the Phoenix 1.0 pattern: client tracks `bytes_sent`, server stores multipart-upload (MPU) state in Redis or session storage, reconnect resumes from the last completed chunk. Deliverables: new `ResumableUploadWriter` subclass, Redis-backed state store (new `djust.uploads.storage.RedisUploadState`), client-side resume protocol in `client.js`, reconnect handler that queries `GET /djust/uploads/<upload_id>/status` before re-sending. ~500+ LOC. Needs ADR for the wire protocol. *v0.5.7 P2 because long-running mobile uploads hit this constantly; desktop browsers rarely enough.*

**GCS and Azure Blob UploadWriter subclasses (#822) — P2** — Users can already subclass `UploadWriter` for GCS/Azure today, but every user reimplements the same credential-wiring, multipart-upload-state, error-taxonomy boilerplate. Ship `djust.contrib.uploads.gcs.GCSMultipartWriter` + `djust.contrib.uploads.azure.AzureBlockBlobWriter` as first-class subclasses. ~400 LOC total. Optional deps via extras: `djust[gcs]` pulls `google-cloud-storage`; `djust[azure]` pulls `azure-storage-blob`. Consistent error patterns with existing `S3UploadWriter`. *v0.5.7 P2 because GCS + Azure are the 2nd + 3rd most-requested upload backends after S3.*


### Milestone: v0.6.0 — Production Hardening, Interactivity & Generative UIs

*Goal:* Make djust production-ready for teams deploying real apps, close the remaining interactivity gap with client-side frameworks, and ship the capture-and-promote generative UI story as the headline feature.

**Profile & improve performance — P2 (moved from v0.4.0)** — Use existing benchmarks in `tests/benchmarks/` (`test_e2e.py`, `test_serialization.py`, `test_tag_registry.py`, `test_template_render.py`) as baselines. Profile the full request path end-to-end: HTTP render, WebSocket mount, event dispatch, VDOM diff, patch application. Targets: **<2ms per patch**, **<5ms for list updates**. v0.4.5's Rust-side render-partial work (`extract_per_node_deps`, `render_nodes_partial`) gives a stable floor to measure against — but there has been no systematic profile since the WS consumer, streaming, and VDOM features shipped. Deliverables: (1) a reproducible profiling harness (py-spy / cProfile wiring), (2) a written record of current timings for each path segment, (3) a punch-list of hot spots ranked by time saved vs. engineering cost, (4) fixes for anything over the target bounds. Scope does NOT include optimizing paths already within target.

~~**Pre-minified `client.js` distribution — P1**~~ ✅ **Shipped (first v0.6.0 PR)** — `scripts/build-client.sh` now runs terser after the concat step, producing `client.min.js` (~146 KB from 410 KB raw) plus `.gz` (39 KB) and `.br` (33 KB when brotli is installed) pre-compressed siblings. `post_processing.py` serves `client.min.js` by default in production and `client.js` in DEBUG mode for debuggability; an explicit `DJUST_CLIENT_JS_MINIFIED` setting overrides the DEBUG heuristic. Same artifact layout for `debug-panel.js`. Source map emitted alongside. **Wire-size reduction achieved: 88 KB gzipped concat → 33 KB brotli minified (~62%).** Added `terser` as an npm dev-dependency. 6 tests in `tests/unit/test_client_minified.py`. Does NOT include code-splitting / feature toggles (deferred to v0.6.x) or ESM refactor (deferred indefinitely). <!-- size-claim: historical -->

~~**Package consolidation sunset ([ADR-007](docs/adr/007-package-taxonomy-and-consolidation.md) Phase 4)**~~ ✅ **Shipped v0.6.0 (PR #971)** — Path A closure. All five sibling repos (`djust-auth`, `djust-tenants`, `djust-theming`, `djust-components`, `djust-admin`) tagged `v99.0.0` as the frozen final release; each ships a shim-only `__init__.py` that re-exports from `djust.<name>` with a `DeprecationWarning`. djust core now exposes the consolidation via `[project.optional-dependencies]`: `djust[auth]`, `djust[tenants]` (with `djust[tenants-redis]` / `djust[tenants-postgres]` backend-specific sub-extras), `djust[theming]`, `djust[components]`, `djust[admin]`. Existing PyPI versions remain installable indefinitely for legacy projects; no new PyPI releases planned. Migration guide at `docs/website/guides/migration-from-standalone-packages.md`. ADR-007 status updated from "Proposed" → "Accepted + Phase 4 complete". Cosmetic tech-debt deferred: the sibling repos retain dead `src/djust_<name>/{mixins,views,urls,...}.py` files next to the shim — cleanup is tracked but not user-facing.

**AI-generated UIs with capture-and-promote ([ADR-006](docs/adr/006-ai-generated-uis-with-capture-and-promote.md))** — **Deferred to v0.6.1.** v0.6.0's scope turned out dominated by animations, sticky LiveViews, service-worker advanced features, and package consolidation closure; the AI-generated UIs headline didn't fit the v0.6.0rc1 cut. See the v0.6.1 milestone entry below for the full description and phased deliverables. "User builds an app with an LLM" remains the natural v0.6.x story and begins with Phase A (`@ai_composable` + `CompositionDocument` + `GenerativeMixin` with ephemeral generation) as a standalone PR.


**Animations & transitions** — *(phases 1 + 2a + 2c + 2d shipped in v0.6.0; milestone complete.)* ~~Declarative `dj-transition` attribute for enter/leave CSS transitions with three-phase class application (start → active → end), matching Phoenix's `JS.transition`.~~ ✅ **Shipped (v0.6.0)** — `41-dj-transition.js`, 7 JSDOM tests, guide updated. ~~`dj-remove` (exit animations before element removal).~~ ✅ **Shipped (v0.6.0)** — `42-dj-remove.js`, hooks into 5 VDOM-patch removal sites, 10 JSDOM tests. ~~`dj-transition-group` (React `<TransitionGroup>` / Vue `<transition-group>` equivalent).~~ ✅ **Shipped (v0.6.0)** — `43-dj-transition-group.js`, 11 JSDOM tests, guide updated. ~~FLIP technique for list reordering, Skeleton/shimmer loading-state components.~~ ✅ **Shipped (v0.6.0)** — `44-dj-flip.js` (FLIP list reorder, `dj-flip` / `dj-flip-duration` / `dj-flip-easing`, reduced-motion bypass, `Number`-based duration parsing, CSS-property-breakout guard on easing, author-transform restoration, overlapping-reorder cache-stomp guard, 12 JSDOM tests in `tests/js/dj_flip.test.js`) + `{% djust_skeleton %}` template tag (shape=line|circle|rect, width/height regex-whitelisted, count clamped to `[1,100]`, XSS-escaped via `build_tag()`, shimmer `@keyframes` deduped via `render_context`, 21 Python tests in `tests/unit/test_djust_skeleton_tag.py`). *(View Transitions API integration was promoted to v0.5.0.)*

~~**Sticky LiveViews**~~ ✅ **Shipped (v0.6.0)** — three PRs: #966 (embedding primitive), #967 (preservation), #969 (ADR + guide + demo). `sticky = True` class attr + `{% live_render 'X' sticky=True %}` tag + `[dj-sticky-slot]` markers. Audit: 32 Python + 20 JSDOM + 6 integration tests. ADR-011 documents wire protocol + security model + failure modes.

~~**`dj-mutation` — DOM mutation events**~~ ✅ **Shipped (v0.6.0)** — Fires a `dj-mutation-fire` CustomEvent when the marked element's attributes or children change via MutationObserver. `<div dj-mutation="handle_change" dj-mutation-attr="class,style">` filters attribute changes; omitting `dj-mutation-attr` observes childList instead. `dj-mutation-debounce="N"` (default 150 ms) coalesces bursts. Lands in `static/djust/src/37-dj-mutation.js`. 5 JSDOM tests in `tests/js/dj_mutation.test.js`.

~~**`dj-sticky-scroll` — Auto-scroll preservation**~~ ✅ **Shipped (v0.6.0)** — Keeps a scrollable container pinned to the bottom when children are appended, backs off when the user scrolls up, resumes when they return to the bottom (1 px sub-pixel tolerance). `static/djust/src/38-dj-sticky-scroll.js`. 5 JSDOM tests in `tests/js/dj_sticky_scroll.test.js`.

~~**`dj-track-static` — Static asset change detection (Phoenix `phx-track-static` parity)**~~ ✅ **Shipped (v0.6.0)** — Snapshots `[dj-track-static]` element `src`/`href` on page load; on every subsequent `djust:ws-reconnected` event, diffs against the snapshot. Dispatches `dj:stale-assets` CustomEvent on changed URLs; calls `window.location.reload()` when the changed element carried `dj-track-static="reload"`. Supporting change in `03-websocket.js` dispatches `djust:ws-reconnected` on every reconnect. Convenience `{% djust_track_static %}` template tag in `live_tags.py`. `static/djust/src/39-dj-track-static.js`. 5 JSDOM tests in `tests/js/dj_track_static.test.js` + 4 Python tests in `tests/unit/test_djust_track_static_tag.py`.

~~**WebSocket per-message compression (permessage-deflate)**~~ ✅ **Shipped (v0.6.0)** — Uvicorn and Daphne both negotiate `permessage-deflate` with browsers out of the box, so the actual wire-level compression (60-80 % reduction for VDOM patches) was already free. Shipped the declarative config toggle (`DJUST_WS_COMPRESSION`, default `True`) + `websocket_compression` config key + `window.DJUST_WS_COMPRESSION` client bootstrap, plus a deployment-guide section on the ~64 KB/connection zlib context cost, the CDN double-compression footgun, and Uvicorn/Daphne flags to enforce the decision at server level. 6 tests in `tests/unit/test_ws_compression_config.py`.

~~**Runtime layout switching**~~ ✅ **Shipped (v0.6.0)** — `self.set_layout(path)` queues a layout swap; the WS consumer renders the layout with the view's current context and emits a `layout` frame; the client splices the live `[dj-root]` into the new layout and swaps `<body>`, preserving form state / scroll / focus. Fires `djust:layout-changed` CustomEvent. 18 tests (12 Python + 6 JSDOM). User guide at `docs/website/guides/layouts.md`. Known limitation: `<head>` merging is out of scope for v1 — add dynamic stylesheets to the initial layout's `<head>`.

~~**Advanced service worker features**~~ ✅ **Shipped (v0.6.0)** — VDOM patch caching (per-URL HTML snapshots served on popstate, TTL-enforced, LRU-capped). LiveView state snapshots (opt-in per view via `enable_state_snapshot = True`; JSON-only, restored before `mount()` on back-nav). Mount batching (N lazy-hydration mounts collapsed into one `mount_batch` frame; per-view failures isolated). 4 new system checks (`djust.C301`-`C304`). 25 Python unit + 9 JSDOM + 2 integration tests. Client bundle +1 KB gzipped. Activation: `djust.registerServiceWorker({vdomCache: true, stateSnapshot: true})`.

### Milestone: v0.6.1 — Remaining v0.6.0 scope (deferred)

*Goal:* Complete the v0.6.0 feature items that didn't fit the v0.6.0rc1 cut. Each is substantial enough to deserve its own design session rather than batching. Scope: AI-generated UIs (headline), streaming initial render, time-travel debugging, Hot View Replacement.

**AI-generated UIs with capture-and-promote ([ADR-006](docs/adr/006-ai-generated-uis-with-capture-and-promote.md))** — v0.6.0 headline feature, deferred from v0.6.0rc1 due to scope. Users can chat with an assistant to compose UIs from a vetted component library, iterate through conversation, save drafts, publish them as real routed djust views, and optionally export them to idiomatic Python source for developer customization. Four phased deliverables: (A) `@ai_composable` decorator + `CompositionDocument` schema + `GenerativeMixin` with ephemeral generation; (B) `GeneratedView` model + draft capture lifecycle + drafts panel; (C) publish-and-version flow with URL routing, version history, diff/rollback/fork; (D) Python export generator producing idiomatic LiveView code with zero runtime dependency on the generative layer. The feature is deliberately structured as "LLM composes validated documents" not "LLM writes code" — the composition document is a strict recursive JSON that the framework renders through the same VDOM pipeline as every other djust view. All twelve captured-view threats (prompt injection, data exfiltration, storage quota, cost exploitation, stale bindings, tampering, DoS, accessibility regression, IP ambiguity, cross-tenant leakage, pathological compositions, poisoned component dependencies) have documented mitigations. Eight new A060-A067 system checks. Integrates with `AssistantMixin` from v0.5.x so the generative tool is just another entry in the LLM's tool schema. *~9 weeks total across four subphases; each phase is independently shippable and useful. Phase A is the natural starting point (standalone, no DB persistence).*

~~**Streaming initial render**~~ ✅ Shipped v0.6.1 (Phase 1, PR #TBD) — Chunked HTTP page shell + progressive content. Django's `StreamingHttpResponse` + djust's template engine emit the `<head>` + `<body>` wrapper immediately in a shell-open chunk, then stream the `<div dj-root>` main content and `</body></html>` close as separate chunks. Faster perceived load than full-page wait; competitive with Next.js `renderToPipeableStream` for first-paint. Opt-in via `streaming_render = True` on the LiveView class. See `docs/website/guides/streaming-render.md`. Phase 2 (lazy-child out-of-order streaming via `{% live_render lazy=True %}`) is tracked for v0.6.2.

~~**Time-travel debugging**~~ ✅ Shipped v0.6.1 (PR #TBD) — Per-view bounded ring buffer of `EventSnapshot` entries captured around every `@event_handler` dispatch (reusing `_capture_snapshot_state` from the v0.6.0 state-snapshot work). New `Time Travel` tab in the debug panel renders the timeline; clicking an entry dispatches a `time_travel_jump` WS frame and the server restores state via `safe_setattr` + re-renders through the VDOM patch pipeline. Dev-only — `DEBUG=True` gate at the consumer layer + per-view opt-in via `time_travel_enabled = True`. Beyond Redux DevTools (server-side, no client store) and beyond Phoenix's debug tools (telemetry-only). See `docs/website/guides/time-travel-debugging.md`.

~~**Hot View Replacement**~~ ✅ Shipped v0.6.1 (PR #TBD) — State-preserving Python code reload in dev mode. When a LiveView module changes on disk, the dev server `importlib.reload()`s it and swaps `__class__` in place on every live instance, preserving form input, counter values, and scroll position. React Fast Refresh parity for djust. See `docs/website/guides/hot-view-replacement.md`.

**CSS `@starting-style`** — ~~✅ Documented in v0.6.0 (PR #973)~~ — browser-native feature, no framework work needed. See `docs/website/guides/declarative-ux-attrs.md`.

### Milestone: v0.7.0 — Navigation, Smart Rendering & AI Patterns

*Goal:* Make navigation feel like a SPA and establish djust as the best framework for AI-powered applications. (Auto-generated HTTP API from `@event_handler` was pulled forward to **v0.5.1** — see [ADR-008](docs/adr/008-auto-generated-http-api-from-event-handlers.md).)

**Keep-Alive / `dj-activity` (React 19.2 `<Activity>` parity)** — React 19.2's `<Activity>` component is one of the most significant additions to any framework in 2025: it pre-renders hidden routes in the background and maintains their state when navigating away. Map this to djust: `{% dj_activity "settings-panel" visible=show_settings %}...{% enddj_activity %}` wraps a section that stays mounted (WebSocket alive, state preserved) even when hidden. Hidden activities pause effects and defer updates until visible. Use cases: tab panels where switching tabs preserves form input and scroll position, dashboard widgets that pre-load data before the user clicks, multi-step wizards where going "back" doesn't lose state. Different from `sticky=True` (which keeps a LiveView alive during navigation) — Activity is about *within-page* show/hide with preserved state and background pre-rendering. Implementation: server-side activity registry tracks hidden views, client sends visibility changes, hidden activities skip VDOM patches until shown. ~150 lines Python + ~60 lines JS. *This is how React makes navigations feel instant — the destination is already rendered. Combined with `live_session` shared connections, djust can pre-render the next likely page while the user reads the current one. No other server-rendered framework has this.*

```python
# Target API
class DashboardView(LiveView):
    def mount(self, request, **kwargs):
        self.active_tab = 'overview'

    @event_handler
    def switch_tab(self, tab: str = "", **kwargs):
        self.active_tab = tab
        # Settings panel stays mounted, form state preserved
        # Charts panel pre-renders data in background
```

~~**Django admin LiveView widgets**~~ ✅ **Shipped in v0.7.0** — Per-page widget slots (`change_form_widgets`, `change_list_widgets`) on `DjustModelAdmin` + `@admin_action_with_progress` decorator + `BulkActionProgressWidget` LiveView with cancel / log / progress bar + system checks A072 (non-LiveView slot) and A073 (multi-worker note). Shipped as extensions to the existing `DjustAdminSite` (ADR-007 Phase 4 adoption path) rather than a `DjustAdminMixin` on stock `admin.ModelAdmin` — avoids duplicating 60% of admin_ext infrastructure. See [docs/website/guides/admin-widgets.md](docs/website/guides/admin-widgets.md). Channel-layer backend for multi-worker `_JOBS` deferred to v0.7.1.

**Prefetch on hover/intent** — Pre-load the next page's data when the user hovers over a link or shows navigation intent (mouse movement toward link, touch start). `<a dj-prefetch href="/dashboard">Dashboard</a>` triggers a lightweight prefetch request on hover, so the page loads instantly on click. Different from existing `22-prefetch.js` (which pre-fetches all visible links) — this is intent-based and targeted. Remix, Next.js, and Astro all use hover-prefetch as their primary strategy for fast navigation. Implementation: `mouseenter` listener with 65ms delay (avoids prefetch on fly-over), prefetch via `<link rel="prefetch">` or fetch API with abort on `mouseleave`. ~50 lines JS. *Combined with View Transitions API, this makes navigation feel literally instant — the page is already loaded before the user clicks.*

**Server functions (RPC-style calls, promoted from post-v0.7.0 consideration)** — Call server-side Python functions from client JS and get structured results back, without defining an event handler or managing state. `const result = await djust.call('search_users', {query: 'john'})` invokes a decorated Python function and returns JSON. Different from event handlers (which trigger re-renders) — server functions are pure request/response, ideal for typeahead suggestions, autocomplete, validation checks, and any pattern where you need data but don't want a full re-render. React Server Actions and tRPC popularized this pattern. API: `@server_function` decorator on view methods, client-side `djust.call()` with promise return. ~100 lines Python + ~30 lines JS. **Relationship to the ADR-008 HTTP API (now shipping in v0.5.1):** the two are complementary — server functions target in-browser-to-server RPC for no-re-render use cases, the ADR-008 API targets external consumers (mobile / S2S / AI agents) of the same handler pool. A handler can be either or both (`@server_function @event_handler(expose_api=True)`). The ADR-008 dispatch-view router lands first in v0.5.1; server functions reuse that router plumbing here in v0.7.0.

### Milestone: v0.7.1 — Deployment ergonomics & deferred v0.7.0 items

*Goal:* Ship the smaller-but-compound follow-ups from the v0.7.0 retro
— deployment-ergonomic fixes that unblock sub-path / mounted-app users,
plus the Islands of interactivity scope that slipped from v0.7.0.

| Priority | Item | Status |
| --- | --- | --- |
| **P1** | ~~`FORCE_SCRIPT_NAME` / mounted sub-path support for the in-browser HTTP API client (#987, Action Tracker #123)~~ | ~~Shipped in v0.7.1~~ ✅ |
| **P2** | Islands of interactivity (deferred from v0.7.0) | Not started |

**~~`FORCE_SCRIPT_NAME` / sub-path mount support (#987)~~** ✅ Shipped
in v0.7.1 — new `{% djust_client_config %}` template tag emits
`<meta name="djust-api-prefix" content="...">` whose content is
resolved via Django's `reverse()`, so it automatically honors
`FORCE_SCRIPT_NAME` and any custom `api_patterns(prefix=...)` mount.
The client reads the meta tag at bootstrap and exposes
`window.djust.apiPrefix` + `window.djust.apiUrl(path)`; `djust.call()`
routes through the helper so the last remaining hardcoded
`/djust/api/` reference in the client bundle is gone. Priority:
explicit `window.djust.apiPrefix` > meta tag > compile-time default
`/djust/api/`. 12 new tests (5 Python + 6 JS + 1 regression).
Bundle delta: +148 B gzipped. Docs: "Sub-path deploys" section added
to `docs/website/guides/server-functions.md` +
`docs/website/guides/http-api.md`. Follow-up issue #992 filed for the same
class of bug in `03b-sse.js:44` (SSE fallback transport, v0.7.2
target). Closes Action Tracker #123.

**Islands of interactivity (deferred from v0.7.0 retro)** —
content-heavy sites with small, scattered interactive zones. Lets a
page use `{% live_island %}` to mark a region that upgrades to a
LiveView on hydration while the rest of the page stays fully static.
Deferred from v0.7.0 because the markdown/admin/activity work already
saturated that milestone's scope; reopens here.

### Milestone: v0.7.2 — Production Fixes & DX Polish

*Goal:* Drain the open issue queue after v0.7.1rc1 — two real bugs
(one critical install-time NameError, one Rust renderer semantics
gap), docs + infra tech-debt from the v0.5.7 upload-writer retro,
one small UX feature, and one policy decision to close out the
consolidation arc.

| Priority | Item | Status |
| --- | --- | --- |
| **P1** | NameError on module load — `djust.dev_server` references undefined `FileSystemEventHandler` when `watchdog` is absent (#994) | Not started |
| **P1** | Rust renderer ignores `__str__` key in serialized model dicts (#968) | Not started |
| **P2** | docs: `key_template` UUID-prefix convention for `s3_events` (#964) | Not started |
| **P2** | tooling: weekly real-cloud CI matrix for S3 / GCS / Azure (#963) | Not started |
| **P2** | feat: inline radio buttons (#991) | Not started |
| ~~**P2**~~ | ~~policy: `_*` prefix rename decision (#962)~~ | ~~Closed without code — ADR-012~~ ✅ |

**#994 — NameError on module load when watchdog is not installed.**
`djust/dev_server.py` wraps the `watchdog` import in try/except
`ImportError`, setting `WATCHDOG_AVAILABLE = False`, but the class
`DjustFileChangeHandler(FileSystemEventHandler)` on line 25 references
the symbol unconditionally — crashing the module at import when
watchdog is absent. Since `djust/checks.py::check_hot_view_replacement`
imports from `djust.dev_server`, this breaks `python manage.py check`
in any production install without the `[dev]` extra. Latent since
≥v0.5.4rc1; only surfaces when the env omits watchdog. Fix: guard the
class definition behind `WATCHDOG_AVAILABLE` or define a stub base
class in the except branch. Reporter offered a PR.

**#968 — Rust renderer ignores `__str__` key in serialized model
dicts.** `djust/serialization.py:157` (`_serialize_model_safely`)
sets `"__str__": str(obj)` on every serialized model dict so
`{{ obj }}` can render the instance's string representation. The
Rust renderer doesn't consume the key — instead it emits the literal
`[Object]` placeholder. Asymmetry: Django's template engine calls
`__str__` on any object by default; a plain Python object with a
custom `__str__` renders correctly even through the Rust engine
(`{{ x }}` where `x = Obj()` works). The mismatch breaks FK display
in LiveView templates whenever a view returns a model or a dict with
nested model data. Fix: in the Rust renderer's variable resolution
path, when the value is a dict containing `"__str__"`, emit that
value; fall through to `[Object]` for non-model dicts. Reporter
provided a clear repro.

**#964 — docs: prominent `key_template` convention for `s3_events`
UUID extraction.** From PR #958 retro. `s3_events.parse_s3_event`
extracts `upload_id` via regex match on the first UUID-shaped path
segment; apps must follow the documented `key_template` convention.
If they don't, extraction silently falls back to the full key. Fix:
document the UUID-prefix requirement in the upload-writers guide +
on-page docstring, emit a debug-level warning when a key doesn't
match the expected shape.

**#963 — tooling: weekly real-cloud CI matrix.** From PR #958 retro.
All v0.5.7 upload-writer tests mock the SDKs. Missing: happy-path
integration run against real AWS / GCP / Azure. Add a weekly GitHub
Actions workflow that uploads a 1 MB file, verifies presence, and
deletes it. Credentials via GitHub encrypted secrets. ~30 LOC
workflow + ~50 LOC test.

**#991 — feat: inline radio buttons.** Django's default `RadioSelect`
renders vertically; segmented controls / filter pills / short Yes-No
choices want a horizontal layout. API TBD (form-level `inline_radios`
list vs widget attr vs `{% dj_field field inline=True %}` template
variant). Must: render each choice as inline-block `<label>` with its
`<input type=radio>` inline, preserve a11y + focus ring, be
CSS-framework-agnostic, work with existing form-validation error
styling + `dj-bind`. Phoenix LiveView form helpers support inline
radios out of the box — keeps parity.

**~~#962 — policy: decide breaking rename of framework-internal attrs
to `_*` prefix.~~** ✅ **Closed without code in v0.7.2** — see
[ADR-012](docs/adr/012-framework-internal-attrs-filter-vs-rename.md).
Decision: keep the `_FRAMEWORK_INTERNAL_ATTRS` filter shipped in
#762; do NOT rename. Rename would break every user view that reads
`self.login_required` / `self.template_name` / `self.sync_safe`
(all documented first-class view attributes in our guides, and
`template_name` is Django public API) without a meaningful
defense-in-depth benefit. The filter is the single canonical gate on
the exact point where leakage matters (`get_state()` + downstream
serializers); distributing the "this attr is internal" signal
across 25 attribute sites would not catch new classes of bugs.
Mitigation: the PR review checklist now reminds authors to add new
framework-set attrs to `_FRAMEWORK_INTERNAL_ATTRS` at introduction
time.

### Milestone: v0.7.3 — Check Refinements

*Goal:* Triage the three checks-area issues filed during the v0.7.2
drain. All three are check-refinement bugs / enhancements — drift
between what a check claims to test and what it actually tests, or
signal-to-noise issues. Small-to-medium PRs each.

| Priority | Item | Status |
| --- | --- | --- |
| **P1** | `djust.C011` doesn't catch stale/placeholder `output.css` (#1003) | Not started |
| **P1** | `djust.A070` false positive on `{% verbatim %}`-wrapped `dj_activity` (#1004) | Not started |
| **P2** | `djust_theming.W001` should only contrast-check active pack (#1005) | Not started |

**#1003 — `djust.C011` doesn't catch stale/placeholder `output.css`.**
`djust._check_missing_compiled_css` at `python/djust/checks.py:185`
tests only `os.path.exists(...)` for `static/css/output.css`. A
committed-but-stale `output.css` (e.g. a placeholder
`/* Run tailwindcss ... */`) passes the check — the file "exists" —
so no C011 is emitted. The site then serves with no Tailwind
utilities. Fix: extend the check to detect placeholder content or
suspiciously-small files. Consider a sentinel comment at the top of
generated `output.css` that the check can verify.

**#1004 — `djust.A070` false positive on `{% verbatim %}`-wrapped
examples.** A070 (`dj_activity` missing `name=` argument) scans
template source as raw text. Templates that contain literal examples
of `{% dj_activity %}` inside `{% verbatim %}...{% endverbatim %}`
blocks — common pattern on docs / marketing pages that document the
tag — get flagged as real uninstrumented `dj_activity` calls. Fix:
strip `{% verbatim %}...{% endverbatim %}` regions before scanning
for `{% dj_activity %}` literals.

**#1005 — `djust_theming.W001` only contrast-checks active pack.**
`djust_theming.W001` runs WCAG AA contrast checks on every
registered theme pack × color-preset × mode. With 65+ built-in
packs, this produces hundreds of warnings on every `manage.py
check` / pod start. Most of those packs are never used by the
installing project — they're discovered purely because they ship
with djust. Fix: scope contrast checks to the active pack (per
`DJUST_THEMING_ACTIVE_PACK` setting) instead of iterating all
discovered packs.

### Milestone: v0.7.4 — Retro Follow-ups (process & docs)

*Goal:* Land the five tech-debt items filed by the v0.7.2 + v0.7.3
milestone retros. All five are small (one is test-infra; four are
docs-only). Likely shippable as 2 PRs: one test-infra (#1016) +
one bundled docs PR covering the four checklist/guide additions
(#1017 + #1018 + #1019 + #1020 — all touch
`docs/PULL_REQUEST_CHECKLIST.md` or `docs/dev/check-authoring.md`).

| Priority | Item | Status |
| --- | --- | --- |
| **P2** | py3.14 timing-sensitive CI flake class (#1016) | Not started |
| **P2** | docs: `_FRAMEWORK_INTERNAL_ATTRS` PR-checklist reminder (#1017) | Not started |
| **P2** | docs: "misleading existing tests" pattern note (#1018) | Not started |
| **P2** | docs: whitespace-preserving redaction pattern in check-authoring guide (#1019) | Not started |
| **P2** | docs: scope-decision helper extraction pattern in check-authoring guide (#1020) | Not started |

**#1016 — py3.14 timing-sensitive CI flake class.** From Action
Tracker #133. `test_hotreload_slow_patch_warning` (PR #1001) and
`test_broadcast_latency_scales[10]` (PR #990) both flake on py3.14
only — wall-clock threshold assertions and warning-debounce
timeouts hit the threshold occasionally on the py3.14 CI runner.
Pick one: per-runner tolerance / `@pytest.mark.flaky(reruns=2)` /
move py3.14 to non-required check.

**#1017 — `_FRAMEWORK_INTERNAL_ATTRS` PR-checklist reminder.** From
ADR-012 / Action Tracker #134. One bullet in
`docs/PULL_REQUEST_CHECKLIST.md` reminding reviewers to verify any
new framework-set attribute on `LiveView` / `LiveComponent` was also
added to `_FRAMEWORK_INTERNAL_ATTRS`. Mitigation for ADR-012's
accepted maintenance burden.

**#1018 — "misleading existing tests" pattern note.** From PR #1008
/ Action Tracker #135. One paragraph in
`docs/PULL_REQUEST_CHECKLIST.md` documenting that when fixing a
check or invariant, existing tests whose fixtures exemplify the
broken behavior must be UPDATED, not just augmented with new tests.
A test that passes for the wrong reason is worse than no test.

**#1019 — whitespace-preserving redaction pattern in check-authoring
guide.** From PR #1014 / Action Tracker #136. One section in
`docs/dev/check-authoring.md` (or `docs/CONTRIBUTING.md`) titled
"Ignoring template regions in regex scanners" documenting the
pattern (replace body with whitespace, keep newlines) with
`_strip_verbatim_blocks` as canonical example.

**#1020 — scope-decision helper extraction pattern in check-authoring
guide.** From PR #1015 / Action Tracker #137. One section titled
"Config-driven check scope" documenting the pattern (extract scope
decision into a named helper, safe-default contract) with
`_contrast_check_scope` / `_presets_to_check` as canonical examples.

### Milestone: v0.8.0 — Server Actions, Async Streams & Form Patterns (NEW)

*Goal:* Bridge the gap between Phoenix 1.0's async primitives and React 19's server actions model. Make djust the most ergonomic framework for forms, data mutation, and async data flows.

**Async Streams (Phoenix 1.0 parity)** — Phoenix 1.0 introduced `stream/3` with `:reset` and async enumeration. djust's `StreamsMixin` covers basic append/replace but lacks: async stream sources (wrap an async generator and stream items as they arrive), `:reset` to clear and replace all items in a stream, bulk insert/delete operations, and stream-level error handling. This is the foundation for infinite scroll, real-time feeds, and large dataset rendering without loading everything into memory. Implementation: extend `StreamsMixin` with `stream_async(name, async_generator)`, `stream_reset(name, items)`, `stream_delete(name, item_id)`, `stream_insert_at(name, index, item)`. ~200 lines Python + Rust VDOM support for stream containers.

```python
class FeedView(LiveView):
    def mount(self, request, **kwargs):
        self.assign_async('posts', self._load_posts)

    async def _load_posts(self):
        async for batch in Post.objects.filter(published=True).aiter(chunk_size=50):
            self.stream_insert('feed', batch)
```

**Server Actions (React 19 pattern)** — React 19's `useActionState` and form actions provide a pattern where form submissions automatically handle pending states, error states, and optimistic updates. Map this to djust: `@action` decorator on methods that receive form data, automatically set `action.pending`, `action.error`, `action.result` states accessible in templates. Combined with `@optimistic`, this gives React 19-level form ergonomics without any client JS. Different from `@event_handler` — actions are specifically for mutations that should have standardized pending/error/success states.

```python
from djust.decorators import action

class TodoView(LiveView):
    @action
    def create_todo(self, title: str = "", **kwargs):
        # action.pending is True in template while this runs
        todo = Todo.objects.create(title=title, user=self.request.user)
        self.todos.append(todo)
        return {"created": todo.id}  # Sets action.result in template
        # If this raises, action.error is set automatically
```

**Form status awareness (React 19 `useFormStatus` equivalent)** — Child components inside a form should be able to read whether the parent form is currently submitting, without prop drilling. React 19's `useFormStatus` lets any nested component access `{ pending, data, method, action }` from the nearest `<form>`. djust equivalent: any element with `dj-form-pending` attribute auto-toggles visibility/class based on whether its ancestor form's `dj-submit` event is in-flight. Template: `<button type="submit"><span dj-form-pending="hide">Save</span><span dj-form-pending="show">Saving...</span></button>`. Works with the existing `dj-lock` and `dj-disable-with` but provides a more general-purpose pattern for any element — not just the submit button. ~30 lines JS. *This is how React 19 handles loading states in forms, and it's more composable than per-button solutions.*

| ~~**Streaming initial render**~~ ✅ | Chunked HTTP page shell + progressive content — faster perceived load than full-page wait | ~~**v0.6.1**~~ ✅ Shipped v0.6.1 (Phase 1); lazy-child = v0.6.2 |
| ~~**Time-travel debugging**~~ ✅ | State snapshot recording + replay in debug panel — beyond Phoenix's debug tools | ~~**v0.6.1**~~ ✅ Shipped v0.6.1 |

### Milestone: v0.8.1 — Reconcile drain (15 issues from 2026-04-25 reconcile)

*Goal:* Process the curated djust-repo subset of the 39 tech-debt issues filed during `/pipeline-retro --reconcile` on 2026-04-25. Skill-level work is tracked separately under the `out-of-scope-for-djust-drain` GitHub label and lives in the pipeline-skill repo, not here.

**Quick wins (P2)** — small, focused PRs eligible for `/pipeline-drain --milestone v0.8.1`:

- **#1026** — `dispatch.py:295` vs `observability.py:399` JSON-parse error message consistency. Pure style alignment.
- **#1027** — Replace `inspect.getsource + substring` test with behavior-level test. Test-quality refactor.
- **#1028** — Shared `conftest.py` staff-user fixture for auth-gated view tests. Test-infra DRY.
- **#1029** — `docs/internal/codeql-patterns.md` taint-flow cheat sheet. Internal docs.
- **#1030** — Silent cache-write failures in `03-websocket.js:386` should log under `djustDebug`. Small JS fix.
- **#1033** — `djust[admin]` extra vs `djust.admin_ext` module name divergence. Rename one or the other.
- **#1034** — `TARGET_LIST_UPDATE_S * 20` → named `TARGET_WS_MOUNT_S` constant in perf tests.
- **#1035** — cProfile single-run "not canonical" disclaimer in `docs/performance/v0.6.0-profile.md`.
- **#1036** — `_assert_benchmark_under` move to `tests/benchmarks/conftest.py` for shared scope.
- **#1045** — Shared `_SCRIPT_CLOSE_TOLERANT_RE` constant for HTML5-tolerant `</script>` matching.
- **#1048** — Flaky perf test triage — `test_broadcast_latency_scales[10]` py3.13 budget (paired-class with PR #1021's py3.14 fix).
- **#1057** — `make roadmap-lint` Makefile target — automate ROADMAP-vs-codebase grep. ~30 LOC.
- **#1061** — Pre-push hook for `noqa: F822` in `__all__` patterns. ~15 LOC.

**Medium (P2)** — larger but still v0.8.1-eligible:

- ~~**#1031**~~ ✅ — Version-probe fallback for `mount_batch` — older servers produce generic "unknown msg type"; client should fall back gracefully. **Shipped in PR #1068.**
- ~~**#1032**~~ — Dashboard→Dashboard re-mount limitation in sticky LiveView demo. **Closed as deferred to v0.9.0+ feature item** — requires server-side template-tag intelligence + client preserved-sticky tracking; non-trivial. See v0.9.0 backlog below.

### Milestone: v0.8.2 — Theming Polish & Docs Cleanup (5 issues from docs.djust.org)

*Goal:* Process 5 in-scope GitHub issues surfaced by docs.djust.org's link crawl + theming testing. 4 of 5 are theming-cluster (`djust_theming/` package); 1 is pure docs cleanup. All originally filed as `bug` or `enhancement` (not `tech-debt`) and outside the v0.8.1 reconcile drain scope.

**Group T — Theming polish (P1 bug + P1 bug + P2 enh + P2 enh)** — bundle, single PR:

- **#1011** (bug, P1) — `.card` / `.alert` in `djust_theming/static/djust_theming/css/components.css` should set `overflow: hidden` to keep child borders inside the rounded corners. ~2 LOC.
- **#1012** (bug, P1) — `theme_css_view` `Cache-Control` insufficient: Chrome ignores `Vary: Cookie` and serves stale per-pack CSS. Add `{% theme_css_link %}` helper tag that emits cache-busting URL params (`?p=djust&m=dark`) so different pack/mode = different URL. ~30 LOC.
- **#1009** (enhancement, P2) — Ship `djust_theming/static/djust_theming/css/prose.css` so sites using `@tailwindcss/typography` don't have to re-invent the `--tw-prose-*` ↔ pack bridge. Opt-in via `prose-djust` class. ~95 LOC.
- **#1013** (enhancement, P2) — `ThemeManager.get_state()` cookie priority overrides `LIVEVIEW_CONFIG['theme']`, causing localhost cross-project bleed. Add `enable_client_override` setting (default `True` for back-compat) so sites without a user-facing switcher can opt out of cookie reads. ~20 LOC.

**Solo — Docs link cleanup (P1 bug)**:

- **#1010** (bug, P1) — `docs/components/RUST_COMPONENTS.md` references 3 nonexistent files (`LIVEVIEW.md`, `TEMPLATES.md`, `PYTHONIC_FORMS_IMPLEMENTATION.md`) and 8 dead anchors. Surfaced by docs.djust.org's `scripts/link_check.py`. Pure docs cleanup.

---

### Milestone: v0.8.3 — Docs Sweep + Pre-push Lint (1 issue)

*Goal:* Process #1075, the broader stale-MD ref sweep filed during v0.8.2's #1010 investigation. Solo issue, no `--group` mode needed.

**Solo (P2 tech-debt)**:

- **#1075** — broader stale .md ref sweep across 17 files (~50 broken refs) + new `make docs-lint` Makefile target wrapping a python sweep script (mirrors `make roadmap-lint` from Action #142). Pre-push hook prevents regression. Filed during v0.8.2 PR #1076 follow-up.

**Out of scope for v0.8.3** (deferred for explicit attention):

- ~~**#1081**~~ — `|date` filter on model DateField produces JSON-quoted output in Rust-rendered templates. Real production bug (a downstream consumer). Requires deep Rust template-engine investigation; root cause hypothesis (JIT serializer wraps in `json.dumps`) needs verification before fix. Not a 1-PR drain item — will get a focused session.

---

### Milestone: v0.8.6 — View Transitions PR-B + Open-Issue Drain (13 issues)

*Goal:* Convert the v0.8.5rc1 async-foundation work (PR-A) into a shipped user-facing feature, sweep up the remaining downstream-consumer-arc retro tech-debt, and roll the 7 process-canonicalization tickets into one CLAUDE.md/PR-checklist update. Without v0.8.6, PR-A is a breaking signature change for nothing.

**P0 — View Transitions arc (must finish what v0.8.5rc1 started)**:

- **#1098** — `handleMessage` interleaving across `await` boundaries. Stage 8 security finding from PR #1099. Two adjacent inbound WS frames can interleave their `await handleServerResponse` calls; `_pendingEventRefs.size` check at `03-websocket.js:561-568` is read AFTER an `await`, so an in-flight second message could mutate the set between the check and the flush — buffered tick draining out-of-order or applied twice. **Latent today, made worse by PR-B's wrap.** Suggested fix: per-transport message queue (`await this._inflight` chain). Solo. **PR-B blocker.**

- **PR-B** — View Transitions wrap (ADR-013 Option A complete). On top of PR-A's async `applyPatches` foundation, wrap the patch loop in `document.startViewTransition()` opt-in via `<body dj-view-transitions>`. Honors `prefers-reduced-motion: reduce`. Browser-support gate (Chrome/Edge 111+, Safari 18+; Firefox graceful degrade — no animation). 12 vitest cases per ADR-013 §"Test rewrite", real-browser smoke via MCP `djust-browser`. CHANGELOG `### Added: View Transitions API integration`. Solo. Blocked by #1098.

**P2 — Framework gaps (drain group, ~1 PR)**:

- **#1088** — Django system check for stale `collectstatic` `client.min.js`. When `client.min.js` in `STATIC_ROOT` is older than `python/djust/static/djust/client.min.js`, emit a diagnostic so deployers don't ship stale client code.
- **#1089** — Expand release wheel matrix to cp313 + cp314 explicitly. Currently the GitHub Actions release matrix builds for cp310/311/12; cp313/14 fall through to source build. Closes the source-build trap that surfaced in #1081.
- **#1090** — Debug-log when `|date` / `|time` filter parse fails. Today silent fallback; should debug-log at WARN with the offending value + format string so template authors can diagnose without instrumentation.
- **#1093** — SSE-side test for legacy-view `hasattr` guard in `_flush_deferred_to_sse`. Test gap from PR #1091 Stage 13 review — landed without a test that exercises the SSE-transport drain path with a view that lacks `_pending_deferred`.

**P3 — Process canonicalization (single docs PR)**:

Roll all 7 retro-tracker conventions into one CLAUDE.md / PR-checklist / pipeline-run subagent-prompt update. Each is a 1-3 line addition; bundling avoids 7 trivial PRs.

- **#1100** — completeness-grep for async-migration regex passes. After bulk regex pass adding `await` to migrated functions, run a follow-up grep + visual scan for hits inside `async` test bodies that don't have `await`.
- **#1101** — ADR scope-estimation for async-style migrations. Test-file scope is typically 2-3× production scope; count via `grep -lr` upfront.
- **#1103** — prefer `is None` coalescing over `kwargs.setdefault()` for forwarding mixins. `setdefault` doesn't overwrite caller-passed `None`.
- **#1104** — N similar sites need N tests, not "a representative few". Mechanical-replacement PRs should test all replacement sites.
- **#1106** — CHANGELOG conventions for additions to existing test files. Reference the test CLASS, not "N regression cases in <file>", to avoid the test-count drift hook.
- **#1108** — `Iterable[T]` over `list[T]` for membership-check filter parameters; test at least one non-list shape (tuple OR set).
- **#1109** — dynamic test fixture pattern: `type(name, bases, dict)` over class-level mutation in `__init__`.

**v0.8.6 extension — added 2026-04-26 after the original 4 PRs merged**:

Three downstream-consumer issues filed during the v0.8.6 session, plus async-enabled enhancements that finally cash in PR-A's async refactor beyond View Transitions:

- **#1114 (HIGH severity, P1)** — `DataTableMixin` is incompatible with LiveView JIT serialization + BUG-06 pre-mount lifecycle. Three compounding root causes: (1) `get_context_data()` runs before `mount()`, so `self.table_rows` doesn't exist and `get_table_context()` raises silently → empty VDOM; (2) `table_rows` serializes as a large list, JIT-broken dot-notation access; (3) `on_table_*` methods aren't `@event_handler()`-decorated → unusable under default `event_security=strict`. Downstream blocker: downstream-consumer PR #189 reverted to native handlers. Fixes: class-level `table_rows = []` default, `@event_handler()` decoration on the 5 `on_table_*` methods, doc the LiveView vs Component API boundary explicitly.

- **#1110 (P2)** — `{% data_table %}` link column type. New `link` and `link_class` keys in column dicts render the cell as `<a href="{{ row[link_key] }}">{{ row[col.key] }}</a>` instead of plain text. Currently consumers must render `<tbody>` manually (forfeit the component) or store pre-escaped HTML (fragile). Affects every admin/dashboard use case. ~30 LOC.

- **#1111 (P2)** — `{% data_table %}` row-level navigation. `row_url="key"` and/or `row_click_event="handler"` make the entire `<tr>` clickable. Option B (LiveView event) preferred — integrates with djust's event system without raw JS. ~30 LOC.

- **NEW: Async `dj-mounted` / `dj-updated` hook callbacks (P2, async-enabled)** — currently sync; user hooks can't `await fetch(...)`. Now that the patch path is async-aware (PR-A) and message-ordered (#1098), djust can `await` hook callbacks before continuing. Small API change (~40 LOC in `19-hooks.js` + `09-event-binding.js` + tests). Cashes in PR-A's async refactor beyond View Transitions. Bundle: `await window.djust.applyPatches(...)` documentation as public API + per-element `view-transition-name` example patterns (pure docs add, leverages PR-B).

**Out of scope for v0.8.6** (parked):

- The 26 issues labeled `out-of-scope-for-djust-drain` — pipeline-skill / process improvements; need their own batch session against `~/.claude/skills/`, not the djust repo.
- The 5 v0.9.0 backlog candidates (component time-travel, Redux-DevTools parity, Phase 2 streaming, ADR-006, live_render sticky auto-detect) — feature-scale, deferred.
- **Streaming patches with `scheduler.yield()` between chunks** — speculative; would need an ADR for the patch-loop's 4-phase ordering invariant.
- **`await fetch()` inside a patch (new `FetchAndApply` patch type)** — speculative; needs design surface (cache, retry, error handling).

---

### Milestone: v0.8.7 — v0.8.6 retro followup polish (5 issues)

*Goal:* Close out the 5 followup items from the v0.8.6 milestone retro before they age. Single PR, mostly docs (CLAUDE.md additions) plus one 1-line code fix. Fastest-path-to-1.0-testing logic — sweep loose ends, cut release, then v0.9.0.

**Items (single PR)**:

- **#1118 (P2 bugfix)** — `DataTableMixin.get_table_context()` missing `show_stats` post-mount. Pre-existing inconsistency surfaced by PR #1117's pre-mount/post-mount keyset comparison test. One-line fix: `"show_stats": self.table_show_stats` in the post-mount return dict. New regression test asserts both default + class-override flow.
- **#1122 (P3 docs)** — Split-foundation pattern for high-blast-radius features → CLAUDE.md. Validated 3× across the View Transitions arc.
- **#1123 (P3 docs)** — Pre-mount/post-mount keyset invariant test pattern → CLAUDE.md (testing patterns).
- **#1124 (P3 docs)** — CodeQL `js/tainted-format-string` self-review checkpoint → CLAUDE.md (JS-side patterns + Stage 7 grep target).
- **#1125 (P3 docs)** — Bulk dispatch-site refactor + count-test pattern → CLAUDE.md.

**Out of scope for v0.8.7**:
- All v0.9.0 feature work — deferred to v0.9.0 (shape C: ships all 4 — #1032 + #1041 + #1042 + #1043).
- ADR-006 AI-generated UIs (#1044) — pushed down the road (post-1.0 candidate).

---

### Milestone: v0.9.0 — Full feature wave before 1.0 testing (shape C, ~6 PRs)

*Goal:* Ship all 4 v0.9.0 backlog candidates so 1.0 testing starts from a feature-complete base. ADR-006 #1044 (AI-generated UIs) is the only deferred candidate — pushed down the road to post-1.0 because it needs the AssistantMixin/LLM-provider design work first.

**Status:** ✅ all 6 PRs shipped. #1032, #1041, #1042, #1043 (PR-A/B/C) all closed-completed; #1044 deferred to post-1.0. (Roadmap audit 2026-05-17.)

#### Shipped

- ✅ **#1032 — `{% live_render %}` auto-detect preserved stickies** (PR #1128, ADR-014, merged 2026-04-26). 1.0-blocker P1 cleared. Dashboard→Dashboard re-mount limitation closed.

#### In flight: #1043 split into 3 PRs (ADR-015 draft at `.pipeline-state/feat-streaming-phase2-1043-adr-draft.md`)

The Plan-stage pre-flight pass discovered that Phase 1 streaming (v0.6.1) was a regex-split-after-render — TTFB unchanged, retro #116 already documented this as doc overclaim. So #1043 is **introducing real streaming for the first time**, not "completing" Phase 1. Per retro #1122 split-foundation rule, this needs to ship as 3 PRs:

- [x] **#1043 PR-A — async render path foundation** (P2, ~600 LoC core + 250 tests, ~1.5 days). Branch: `feat/streaming-phase2-1043-pr-a`. Pipeline state already exists at `.pipeline-state/feat-streaming-phase2-1043.json` (Stages 1-4 passed; ready to resume at Stage 5). Add `async def aget()` parallel to `RequestMixin.get()`; new `python/djust/http_streaming.py` with `ChunkEmitter`; `arender_chunks()` async generator in `mixins/template.py`. No new user-facing API. `streaming_render = True` flag actually shell-flushes for the first time. Rewrite `docs/website/guides/streaming-render.md` to close retro #116 doc-claim debt. Standalone ship value: TTFB win for slow `get_context_data()` views; releasable as v0.9.0rc1.

- [x] **#1043 PR-B — `{% live_render lazy=True %}` capability** (P2, ~500 LoC + 550 tests, ~2 days, depends on PR-A). Branch: `feat/streaming-phase2-1043-pr-b`. Tag `live_render` `lazy=` kwarg branch; emit `<dj-lazy-slot>` placeholder + register thunk on `parent._chunk_emitter`; new `static/djust/src/16-lazy-fill.js` for `<template id="djl-fill-X">` + inline-script slot replacement; system check A075 to flag `lazy=True + sticky=True` collision (`TemplateSyntaxError` at tag eval). `lazy="visible"` opts into IntersectionObserver-triggered fill (composes with `dj-lazy` from `13-lazy-hydration.js`). Demo: extend `examples/demo_project` with a `lazy_demo` view exercising 3 children at different render times.

- [x] **#1043 PR-C — `asyncio.as_completed()` parallel render** (P2, ~80 LoC + 200 tests, ~0.5 days, depends on PR-A; can ship before PR-B if scheduling demands). Branch: `feat/streaming-phase2-1043-pr-c`. Replace sequential `await` over thunks with `asyncio.as_completed()`; per-task timeout; sentinel-based cancellation propagates via `request_token` from emitter on ASGI scope `disconnected`. Children render in parallel; chunks emerge in completion order. Closes #1043 (umbrella) on merge.

#### Remaining P3 features (DevTools polish)

- [x] **#1041 — Component-level time-travel** (P3, ~2-3 days). v0.6.1's time-travel ring-buffer records against the parent LiveView. Phase 2 captures component-level state too, so multi-component pages get per-component scrubbing in the debug panel. **Stage-4 first-principles guideline** (canonicalized from #1032 retro): the Plan stage should grep for existing `time_travel`, `state_snapshot`, `ring_buffer` symbols before locking architecture; reuse the existing parent-level recorder if at all possible.

- [x] **#1042 — Forward-replay through branched timeline (Redux DevTools parity)** (P3, ~2 days, depends on #1041). Currently the time-travel debug panel only scrubs back through linear history. Forward-replay through alternative timelines (replay from state X with new event Y) closes the React DevTools / Redux DevTools UX parity gap. Smaller than #1041 but builds on its data model.

#### Deferred to post-1.0

- ~~ADR-006 AI-generated UIs (#1044)~~ — needs AssistantMixin/LLM-provider design first. Reconsider after 1.0 ships.

#### After v0.9.0

- Enter 1.0 testing phase.
- v1.0.0 ships after the bake.

#### Sequencing strategy (locked)

Each item ships as its own PR. Within v0.9.0:

1. ✅ **#1032** (smallest, real 1.0-blocker) — DONE, PR #1128.
2. **#1043 PR-A** (foundation; standalone-shippable, releasable as v0.9.0rc1) — in flight, plan complete.
3. **#1043 PR-B** (lazy capability; rides PR-A foundation) — blocked by PR-A.
4. **#1043 PR-C** (overlap; rides PR-A foundation; can ship before PR-B if cleaner). Closes #1043 umbrella.
5. **#1041** (component time-travel) — independent of streaming work; can ship in parallel with PR-B/PR-C if a fresh session picks it up.
6. **#1042** (forward-replay) — blocked by #1041.

v0.9.0 release cuts after all 6 PRs merge. Earlier rc cuts are fine after each foundation PR (PR-A, #1041) lands.

#### Pipeline runner notes

- `/pipeline-run --milestone v0.9.0` picks the next available unit by priority + dependency.
- `/pipeline-next --milestone v0.9.0 --feature "streaming-phase2-1043-pr-a"` to resume the in-flight PR-A pipeline (state file already exists; Stages 1-4 passed).
- The Plan-stage ADR draft at `.pipeline-state/feat-streaming-phase2-1043-adr-draft.md` is the canonical design for ALL three #1043 PRs.
- Apply Stage-4 first-principles rule: every Plan pass should grep the codebase before committing to architecture (canon from #1032 retro — what looked like "needs new transport" was actually "use the WS pipeline that already carries the data"; analogous traps may lurk in #1041/#1042).

---

### Milestone: v0.9.1 — v0.9.0 follow-up drain (10 issues)

**Status:** ✅ shipped — drain bucket toward release v0.9.1 (under old naming; equivalent to `v0.9.1-1` under the new convention adopted 2026-04-30). All 10 issues closed via PRs #1159, #1161, #1163, #1164, #1166, #1168, #1170. Retro at RETRO.md.

*Goal:* Land the user-reported real bug (#1121), unblock the pre-push hook (#1134), and clear the v0.9.0 retro deferrals (ADR-015 gates + replay defense-in-depth + Rust template parity for `lazy=True`). Bake v0.9.0rc2 → v0.9.0 stable on the back of this drain — no new headline features; the soak window closes the v0.9.0 arc cleanly.

**Status:** v0.9.0rc2 released 2026-04-27. v0.9.1 candidates filed during the v0.9.0 retro + post-rc2 user reports.

#### High-priority unblockers (P1)

- [ ] **#1134 — Bisect 6 flaky tests that fail in full pytest run, pass in isolation** (P1, ~1 day). Pollution comes from another test mutating Django settings / Channels consumer registry / Redis mock state. Bisect first, fix the polluter. Every PR pays a flat 30s skip-marker tax until this is done — biggest ROI item in the milestone. Likely closes the 6 `@pytest.mark.skip(reason='flaky, see #1134')` markers added during v0.9.0.
- [ ] **#1121 — Rust template renderer rejects project-defined `register.filter`** (P1, ~0.5–1 day). User-reported real bug. Custom filters registered via Django's `template.Library().filter` work in the Python engine but not the Rust engine. Same shape as v0.7.2 `__str__` fix (#968) — the Rust path needs to consult the Django filter registry (or be told about user filters at startup). Investigate scope of the registry bridge first.

#### ADR-015 deferred follow-ups (P2)

- [ ] **#1146 — A075 system check (sticky+lazy template scan)** (P2, ~80 LoC + tests, ~0.5 day). Walk template loader's known templates; emit warning on `{% live_render sticky=True lazy=True %}` collision at startup rather than template-render time.
- [ ] **#1147 — CSP-nonce-aware activator for `<dj-lazy-slot>` fills** (P2, ~50 LoC + tests, ~0.5 day). Thread the request CSP nonce through `live_tags.py` + `50-lazy-fill.js` so inline activators match a strict CSP. Required for sites that disallow `unsafe-inline`.
- [ ] **#1145 — Rust template engine `{% live_render %}` lazy=True parity** (P2, ~150 LoC Rust + ~50 LoC tests, ~1.5 days). Port the Django `lazy=True` branch (~210 LoC at `templatetags/live_tags.py:live_render`) into a Rust tag handler in `crates/djust_templates/`. Production users on the Rust path are blocked from streaming today.

#### Server-side polish (P2)

- [ ] **#1148 — Replay handler argument validation (defense-in-depth)** (P2, ~5 LoC + 2 tests, ~0.25 day). Augment `replay_event` (PR #1142) to validate `snapshot.event_name` against `view._djust_event_handlers` rather than the bare underscore-prefix guard. Limits forward-replay to actual handlers.
- [ ] **#1158 — Theming cookie namespace for cross-project isolation on localhost** (P2, ~10–15 LoC + tests, ~0.5 day). Follow-up to closed-as-workaround #1013. Cookies are domain-scoped, not port-scoped, so multiple djust projects on `localhost:80xx` share `djust_theme*` cookies. Add `LIVEVIEW_CONFIG['theme']['cookie_namespace']` (string); read namespaced first, fall back to legacy unprefixed names; write only the namespaced name when set. Touches `manager.py` + `build_themes.py` + theming docs.

#### Test/env hygiene (P3)

- [ ] **#1150 — Descriptor-pattern component time-travel verification test** (P3, ~30 LoC, ~0.25 day). PR #1141 Stage 11 deferral. End-to-end test exercising class-level `LiveComponent.descriptor()` capture+restore. Locks in the `_COMPONENT_INTERNAL_ATTRS` defense layer.
- [ ] **#1149 — `markdown` package missing from default test env** (P3, ~10 LoC, ~0.1 day). Carryover from v0.8.7 retro. Add to dev-deps OR mark dependent tests with `pytest.importorskip("markdown")`.

#### Feat slot (P3)

- [ ] **#1111 — data_table row-level navigation (`row_click_event` / `row_url`)** (P3, ~150 LoC + tests, ~1 day). Common click-to-detail UX. Design choices to lock in the Plan stage: handler attribute on `<tr>` vs URL builder, keyboard support (Enter/Space, role=button), default-prevent for nested controls (links/buttons inside the row). Slips out of v0.9.1 if the unblocker work runs long.

#### Out of scope for v0.9.1

- **#1151 — Debug panel UI for per-component scrubbing + forward-replay** — bigger feature (~300 LoC JS + tests). Build on PRs #1141/#1142 primitives. Park for v0.10.0 or a dedicated devtools milestone.
- **#1152 — Vitest unhandled-rejection in `view-transitions.test.js`** — non-deterministic teardown error; investigate when it next surfaces in CI rather than chasing it speculatively.
- **#1153 — `asyncio.as_completed._wait_for_one` warning suppression** — cosmetic warning under teardown; locally filter or fix `_cancel_pending` lifecycle when it actually blocks something.
- **#1143/#1144 — Stage-4 first-principles canonicalization + branch-name verify check** — skill/CLAUDE.md updates, not framework code. Apply directly to `~/.claude/skills/pipeline-run/SKILL.md` and `CLAUDE.md` independent of any release cycle.

#### Sequencing strategy

1. **#1134 first** — every other PR is faster once the flaky-test tax is gone. Single-session bisect → polluter fix → unskip all 6 markers in one PR.
2. **#1121** in parallel (independent codepath) — can ride a fresh session if a contributor picks it up.
3. **#1158** + **#1148** + **#1149** + **#1150** as a small drain group (each ~0.25–0.5 day) — single autonomous `pipeline-run --milestone v0.9.1 --group --all` pass.
4. **#1146** + **#1147** + **#1145** as the ADR-015 cleanup group — these depend on the streaming code shipped in v0.9.0 PR-B (#1138) and naturally cluster.
5. **#1111** last — feat with a non-trivial API decision; better to ship this on its own with a Stage 4 design pass.

#### After v0.9.1

- v0.9.0 stable promotion (rc2 → final) once v0.9.1 has soaked for one cycle without regressions.
- Then enter the v1.0.0 testing arc — the deferred 1.0-blockers are Dead View / Progressive Enhancement and Accessibility (ARIA/WCAG), per the Priority Matrix.

#### Pipeline runner notes

- `/pipeline-drain --milestone v0.9.1` to triage all 10 candidates into an `--all`-mode run.
- `/pipeline-run --milestone v0.9.1 --priority P1 --all` to ship #1134 + #1121 first.
- `/pipeline-run --milestone v0.9.1 --group --all` to bundle the small P2/P3 drain items per the sequencing strategy above.

---

### Milestone: v0.9.2 — v0.9.1 retro follow-up drain (~7 PRs + 1 skill update)

**Status:** ✅ shipped — drain bucket toward release v0.9.1 (under old naming; equivalent to `v0.9.1-2` under the new convention). 7 PRs (#1176, #1178, #1179, #1181, #1182, #1183, #1184) plus skill update #1172. Retro at RETRO.md.

*Goal:* Land the 10 follow-up issues filed during v0.9.1 Stage 11 reviews. Mostly polish on top of working implementations — no real bugs, no headline features. Locks in the process canonicalizations from v0.9.1's lessons learned (parallel-agent serialization, two-commit shape, "3 clean runs" gate, CSP-strict defaults). Bake v0.9.0 stable on the back of this drain.

**Status (planning):** 0 of 7 PRs shipped. All 10 candidate issues open and triaged into 7 work units (4 grouped + 3 solo) plus 1 skill-only update (#1172) that lands directly without a PR.

#### Process / canonicalization (P2)

- [ ] **Skill update — Serialize implementer agents per checkout (#1172)** — applied directly to `~/.claude/skills/pipeline-run/SKILL.md`, NOT a djust-repo PR. ~20 LoC doc addition. Land first; encodes the lesson that benefits the rest of this drain.
- [ ] **Pipeline template canonicalization (#1173 + #1174)** — `.pipeline-templates/feature-state.json` + `.pipeline-templates/bugfix-state.json` updates: enforce two-commit shape (impl+tests / docs+CHANGELOG, Stage 9 boundary) and add "3 clean full-suite runs" mandatory gate at Stage 6 for pollution-class fixes. ~30 LoC across templates + ~15 LoC skill text. Branch `chore/v0.9.2-pipeline-template-canon`.
- [ ] **CSP-strict defaults canonicalization (#1175)** — CLAUDE.md addition + `docs/PULL_REQUEST_CHECKLIST.md` + `docs/website/guides/security.md` addition. Pattern: external static JS module + auto-bind on marker class as the canonical CSP-friendly shape for new client-side framework code. ~50 LoC docs. Branch `docs/v0.9.2-csp-strict-canon`.

#### Custom filter bridge polish (P2, #1162 → 1 PR, 6 sub-items)

- [ ] **PR: `crates/djust_templates/` polish** — closes #1162. (a) Hot-path Mutex perf: `AtomicBool ANY_CUSTOM_FILTERS_REGISTERED` short-circuit so apps with zero custom filters skip the lock entirely. (b) Hardcoded `autoescape=true` for `needs_autoescape` filters → consult renderer state. (c) Tighten unknown-filter test to assert the specific error message shape. (d) Drop unused `pub fn custom_filter_exists` (or wire to a parser-time use). (e) Test fixture autouse-scope `filter_registry::clear()`. (f) Raise clear error on async filters instead of silently calling them. Branch `fix/1162-custom-filter-bridge-polish`. ~50 LoC core + 4-6 tests.

#### Test / dev-env hygiene (P3, grouped)

- [ ] **PR: hygiene group #1160 + #1165** — closes #1160 (Redis perf bound — tighten via median-based assertion or soften docstring) and #1165 (3 sub-items: caplog assertions for replay rejection logging, document the descriptor auto-promotion gap, optional `scripts/check-dev-env-imports.py` for `markdown`/`nh3` regression coverage). Branch `chore/v0.9.2-hygiene-group`. ~30 LoC core + ~8 tests.

#### Tag-registry isolation + sidecar extension (P3, #1167 → 1 PR, 2 sub-items)

- [ ] **PR: `tag_registry` test isolation + `call_handler_with_py_sidecar` parity** — closes #1167. (a) Tighten `tests/unit/test_tag_registry.py` teardown so the leaked `"broken"` handler doesn't break `tests/unit/test_assign_tag.py` under specific test orderings. (b) Extend `call_handler_with_py_sidecar` (PR #1166) to block-tag and assign-tag handlers for symmetry — currently only `Node::CustomTag` gets the sidecar. ~30 LoC across `crates/djust_templates/src/registry.rs` + `renderer.rs` + tests. Branch `fix/1167-tag-isolation-sidecar`.

#### Cookie namespace polish (P3, #1169 → 1 PR, 4 sub-items)

- [ ] **PR: `python/djust/theming/` polish** — closes #1169. (a) `_read('djust_theme_<ns>')` `or None` defeats the migration fallback when the namespaced cookie is empty-string — switch to explicit `None` check. (b) Validate `cookie_namespace` config value: reject characters illegal in cookie names (whitespace, `=`, `;`). (c) Add JSDOM test asserting `document.cookie` after a theme switch contains the prefixed name. (d) Clean up legacy unprefixed cookie on first namespaced write to avoid indefinite jar persistence. Branch `fix/1169-cookie-namespace-polish`. ~30 LoC + 1-2 JSDOM tests.

#### data_table row navigation polish (P3, #1171 → 1 PR, 3 sub-items)

- [ ] **PR: `python/djust/components/static/djust_components/data-table-row-click.js` polish** — closes #1171. (a) Add `<details>`/`<summary>`/`<option>` to `NESTED_CONTROL_SELECTOR` (currently 6 tags; misses 3 common interactive elements). (b) Refactor the test-hook (`window.__djustRowClickNavigate`) into the existing `window.djustDataTableRowClick` namespace export so tests can `vi.spyOn(djustDataTableRowClick, 'navigate')` without the magic underscored global. (c) Add a Python-side allowlist regression test (cell-rendered HTML doesn't navigate; the JS guard is the actual defense, but a Python test documents the allowed shapes). Branch `fix/1171-data-table-row-nav-polish`. ~30 LoC core + 4-5 tests.

#### Out of scope for v0.9.2

- **#1170 deferred 🟡 R3-R5** — covered by #1171 above.
- **#1166 self-flag #3 (asymmetric sidecar)** — covered by #1167 above.
- **Anything from v0.9.0 retro that wasn't already drained in v0.9.1** — those are now blocked by deeper design work (e.g., #1151 debug panel UI is its own milestone).

#### Sequencing strategy (locked)

1. **#1172 first** (skill file update, no PR) — encodes the parallel-agent serialization rule that the rest of this drain benefits from.
2. **#1173 + #1174 (template PR)** + **#1175 (CSP docs PR)** can run in parallel since they touch disjoint files.
3. **#1162 (custom filter polish)** — sole heavy Rust task; runs solo to avoid Cargo.lock churn collisions.
4. **#1160 + #1165 (hygiene group)** + **#1169 (cookie polish)** + **#1171 (data_table polish)** + **#1167 (tag-registry + sidecar)** — 4 small PRs, can run in any order. Touch disjoint files: `tests/unit/`, `python/djust/theming/`, `python/djust/components/static/djust_components/`, `crates/djust_templates/`.
5. After all 7 PRs land + #1172 skill update applied, **promote v0.9.0rc2 → v0.9.0 stable** as the bake closes.

#### After v0.9.2

- **v0.9.3 test-infra cleanup** (see milestone below) — REQUIRED before `/djust-release 0.9.0rc3` because `make test` exits non-zero with happy-dom + undici unhandled errors (CI is green, but local make-test pre-flight is the canonical release gate).
- v0.9.0 stable promotion (rc3 → final) once v0.9.3 fixes land + soak.
- Then enter the v1.0.0 testing arc — deferred 1.0-blockers are Dead View / Progressive Enhancement and Accessibility (ARIA/WCAG) per the Priority Matrix.

#### Pipeline runner notes

- `/pipeline-drain --milestone v0.9.2` to triage all 7 PR candidates into an `--all`-mode run.
- `/pipeline-run --milestone v0.9.2 --group --all` to bundle the small P3 drain items per the sequencing strategy above.
- Apply the v0.9.1 retro lessons proactively: serial agents (#1172/#180), two-commit shape (#1173/#181), 3-clean-runs gate (#1174/#182). The drain is the right place to dogfood these rules.

---

### Milestone: v0.9.3 — Test-infra cleanup (release-blocker for v0.9.0rc3)

**Status:** ✅ shipped — drain bucket toward release v0.9.1 (under old naming; equivalent to `v0.9.1-3` under the new convention). Test-infra unblocked v0.9.0rc3 → v0.9.0 GA path.

*Goal:* Get `make test` exiting clean so `/djust-release 0.9.0rc3` can proceed. Three sibling unhandled-error / warning issues from JS + Python test environments — same class (test-runtime cross-pollination between real Web-platform implementations and emulated test environments). All three are pre-existing (not introduced by v0.9.1 or v0.9.2 work) but only surfaced as a release-blocker at v0.9.0rc3 pre-flight when CI's vitest config silently swallows them while `make test` doesn't.

**Status (planning):** 0 of 3 PRs shipped. All 3 issues open. Single drain — small, mechanical, no design work.

#### The 3 issues (all P1/P2, test-infra only)

- [ ] **#1186 — happy-dom + undici WebSocket unhandled errors in `tests/js/sw_advanced.test.js`** (P1, release-blocker). 3× `TypeError: Failed to execute 'dispatchEvent' on 'EventTarget'` — undici constructs an Event that happy-dom's `instanceof` check rejects. All actual tests pass; only the unhandled-error count makes vitest exit non-zero. Filed during v0.9.0rc3 pre-flight 2026-04-28. Three fix paths:
  - **(1)** Filter in `vitest.config.ts` `onUnhandledRejection` hook (cheapest, ~5 LoC).
  - **(2)** Stub the WebSocket constructor in `sw_advanced.test.js` setup using happy-dom's Event class (mirrors v0.8.5 retro #1113 microtask-yield-stub pattern).
  - **(3)** Pin happy-dom + undici versions to a known-good combination.
  - Path 1 + a TODO comment is recommended.

- [ ] **#1152 — Vitest unhandled-rejection in `tests/js/view-transitions.test.js`** (P2, sibling). v0.9.0 retro Action Tracker #178. Non-deterministic `EnvironmentTeardownError: Closing rpc while "onUserConsoleLog" was pending` during teardown. Same root-cause class as #1186 — JS test runtime async-callback interop. Audit per CLAUDE.md retro #1113 microtask-yield rule.

- [ ] **#1153 — `asyncio.as_completed._wait_for_one` warning suppression** (P2, Python-side analog). v0.9.0 retro Action Tracker #179. `DeprecationWarning: There is no current event loop` under teardown in `tests/integration/test_chunks_overlap.py`. Filter locally OR fix `_cancel_pending` lifecycle in `arender_chunks` (the latter is a real bug if the cancellation isn't awaited cleanly).

#### Acceptance

- `make test` exits 0 on a clean checkout. All three issues closed (or downgraded to filtered-suppression) before tag.
- No actual test logic regresses (the 1463 JS + ~6729 Python tests still pass).
- `/djust-release 0.9.0rc3` pre-flight `make test` passes, unblocking the release.

#### Sequencing strategy

1. **#1186 first** — release-blocker. Path 1 (vitest.config filter) is the cheapest unblock; Path 2 (stub) is the cleaner fix. Pick by judgment during the Plan stage.
2. **#1152 next** — same class; the fix-pattern from #1186 likely applies.
3. **#1153 last** — Python-side; small. Determine whether it's a real \`_cancel_pending\` lifecycle bug (fix forward) or a benign teardown warning (filter).

All three can ship as ONE PR titled `chore(test-infra): suppress unhandled errors in JS + Python test runtimes` if the fixes align (likely cheapest path); OR as 3 small PRs if the diagnoses diverge. Plan stage decides.

#### After v0.9.3

- `/djust-release 0.9.0rc3` retry. Soak. Promote rc3 → v0.9.0 stable.
- Then v1.0.0 testing arc.

#### Pipeline runner notes

- `/pipeline-drain --milestone v0.9.3` to triage. Likely results in 1-PR drain (combine all 3 fixes) since the issues are mechanically similar and all touch test-infrastructure files.
- v0.9.1 retro lessons still apply: single-agent-per-checkout, two-commit shape, 3-clean-runs gate (the latter relevant if any of the 3 turns out to be pollution-class rather than runtime-interop).

---

### Milestone: v0.9.4 — Debug Panel UI + post-rc3 polish

**Status:** ✅ shipped 2026-04-28 — drain bucket toward release v0.9.1 (under old naming; equivalent to `v0.9.1-4` under the new convention). 5 PRs (#1190, #1191, #1192, #1193, #1194). Retro at RETRO.md.

*Goal:* Build the user-facing **Debug Panel UI** on top of the v0.9.0 time-travel + forward-replay primitives (#1041 + #1042), plus a small batch of test-infra polish and process canon items that have been accumulating in the Action Tracker.

Headlined by #1151 (real user-visible feature). Test-infra polish bundles cleanly alongside since both touch the dev-experience surface. Process canon items batch into a single ROADMAP/CLAUDE.md PR at the end.

**Status (planning):** 0 of ~3 PRs shipped. 8 issues identified.

#### Headliner — Debug Panel UI for time-travel + forward-replay

- [ ] **#1151 — Debug panel UI for per-component scrubbing + forward-replay** (P1, feature). The v0.9.0 milestone shipped the *capability*: per-component time-travel (#1041) and Redux-DevTools-parity forward-replay through branched timelines (#1042). The Python/JS plumbing exists. What's missing: the user-facing UI in the existing debug panel. Concrete asks:
  - Per-component scrubber widget (timeline slider per LiveComponent, not just the whole-view ring buffer).
  - Forward-replay button — "fast-forward through this branched timeline" — once you've rewound and you want to re-run from the current state.
  - Branch indicator — visualize that the current cursor is on a branch (not the main timeline) so users don't lose work.
  - Wire the existing `time_travel_max_events` config knob into the panel as a settings dropdown.
  - Stage 4 plan should grep `python/djust/static/djust/src/14-debug-panel.js` for the existing panel scaffold; this is an additive feature inside an existing module, not a new one.
  - Test plan: vitest cases for the new UI components; one Playwright case that scrubs back N steps + forward-replays and asserts state recovery; add a `tests/js/debug-panel-time-travel.test.js`.
  - Likely a single PR; bigger if the Python-side `branch_id` exposure needs work.

#### Test-infra polish (P3 batch)

- [ ] **#1189 — `test_large_template` wall-clock perf bound flakes under heavy suite load** (P3). Same class as the v0.9.0 wall-clock flake noted at v0.9.0rc3 retry. Two fix paths:
  - **(1)** Bump the perf bound + add explanatory comment (cheapest).
  - **(2)** Mark with `@pytest.mark.benchmark` so it only runs in dedicated benchmark sessions, not the regular suite.
  - Path 1 is fine if the wall-clock variance is bounded; Path 2 is correct if the test is fundamentally a benchmark masquerading as a regression.
- [ ] **#1188 — PR #1187 follow-ups** (P3). Vitest filter narrowing (the `onUnhandledError` hook from v0.9.3 currently matches a broad message+stack pattern; tighten to the specific undici/happy-dom shape) + regression test using `gc.collect()` to verify no resource leaks across the filtered errors.

#### Process canon (P3 batch)

Single PR titled `docs(process): canonicalize 4 retro patterns from v0.8.x + v0.9.x arc`. Each adds a section to CLAUDE.md and (if applicable) the PR-checklist. No code changes.

- [ ] **#1185 — PR-checklist canon: each `Closes #N` on its own body line** (P3). Parenthesized comma-list form silently fails GitHub's auto-close parser. v0.9.2 retro tracker #184.
- [ ] **#1144 — Branch-name verify check in pipeline-run skill** (P3). Twice in v0.9.0 a commit landed on the wrong branch. Add a pre-commit `git symbolic-ref --short HEAD` match against the active state file's `branch_name`. v0.9.0 retro tracker #169. (Skill change, not a framework change — bundle here for atomicity.)
- [ ] **#1143 — Stage-4 first-principles canonicalization in CLAUDE.md** (P3). Plan stage's grep-before-architecting pass paid off in #1128, #1041, #1135. v0.9.0 retro tracker #168.
- [ ] **#1180 — PR #1179 follow-ups: filter polish + test strength** (P3). Lightweight, mechanical.

Three v0.8.6 retro patterns (#1125, #1124, #1123) are also still open as canon items. Optional addition to the same canon PR if scope allows; otherwise defer to v0.9.5.

#### Acceptance

- #1151 ships with vitest + at least one Playwright case; debug panel scrubbing + forward-replay demonstrably work in a browser.
- `make test` still exits 0 after #1189 + #1188 land (no perf regressions, no over-eager filter swallowing real errors).
- The 4 process canon items become CLAUDE.md / PR-checklist rules anyone can grep for.

#### Sequencing strategy

1. **#1151 first** — biggest feature, most uncertainty in Stage 4 design (panel module surgery). Land it standalone with full Stage 11.
2. **#1189 + #1188 together** — sibling test-infra polish. One PR titled `chore(test-infra): tighten v0.9.3 vitest filter + suppress test_large_template flake`.
3. **Process canon PR last** — `docs(process): canonicalize 4 retro patterns from v0.8.x + v0.9.x arc`. Closes #1185, #1144, #1143, #1180.

#### After v0.9.4

- v0.9.5 candidates (post-release-tag):
  - **docs.djust.org Makefile migration** — drop `watchfiles` wrapper, use plain `uvicorn`. Needs djust submodule bumped to a release containing PR #1190 (HVR auto-enable). Filed as PR #1190 retro follow-up.
  - **docs.djust.org green-theming experiment** — apply djust.org's green accent palette to docs.djust.org. User-flagged 2026-04-28; needs a brief design pass first.
  - Remaining canon items: #1125, #1124, #1123 (v0.8.6 patterns) if not bundled into v0.9.4 canon PR.

#### Pipeline runner notes

- `/pipeline-drain --milestone v0.9.4` to triage. Likely 3 PRs (feature + test-infra + canon).
- v0.9.x retro lessons all apply: single-agent-per-checkout (#1172), two-commit shape (#1173), 3-clean-runs gate for any pollution-class fix (#1174), CSP-strict defaults for new client-side code (#1175 — relevant for #1151 since the debug panel UI emits HTML).

---

### ~~Milestone: v0.9.0 — Backlog (deferred features from v0.8.1 reconcile)~~ — superseded

*Superseded by the shape C v0.9.0 milestone above (4 features ship; ADR-006 #1044 deferred post-1.0). Original block kept here for audit-trail only.*

~~Five tech-debt issues from the 2026-04-25 reconcile pass were closed-as-relocated because they're real feature work, not 1-PR drain items. Filing them as v0.9.0+ planning candidates so they aren't lost:~~

- ~~**Component-level time-travel** (was #1041)~~ — promoted into v0.9.0 shape C
- ~~**Forward-replay through branched timeline** (was #1042)~~ — promoted into v0.9.0 shape C
- ~~**Phase 2 streaming** (was #1043)~~ — promoted into v0.9.0 shape C
- ~~**ADR-006 AI-generated UIs** (was #1044)~~ — still deferred (post-1.0)
- ~~**`{% live_render %}` auto-detect preserved stickies** (was #1032)~~ — promoted into v0.9.0 shape C as P1

---

### Milestone: v0.9.5 — Process polish wave from v0.9.5 retro

*Goal:* Ship the small process-improvement issues surfaced by the v0.9.5 milestone retrospective. All quick wins; each unblocks future-PR efficiency or future-investigator clarity. No framework code changes — only CLAUDE.md, pipeline templates, skill files, and test strengthening. The heavier issues from the same retro (#1207 list[Model] shape coverage, #1212 retro-gate audit, #1214 CodeQL sanitizer model) deferred to a later milestone where their design choices warrant their own planning passes.

**Status:** ✅ 5 of 5 PRs shipped (PRs #1216, #1217, #1218, #1219, #1220) — milestone complete 2026-04-30. **Final drain bucket toward release v0.9.1** (equivalent to `v0.9.1-5` under the convention adopted post-this-bucket). Release cut tracked at [#1221](https://github.com/djust-org/djust/issues/1221).

#### Process canon (P2 batch)

- ✅ **#1210 — plan-template Stage 4 must require reproducer/artifact before plan finalization** (P2, tech-debt). Shipped in PR #1218.
- ✅ **#1211 — reviewer-prompt budget guidelines for pipeline-run Stage 11** (P2, tech-debt). Shipped in PR #1219.
- ✅ **#1213 — Bug-report triage section in CLAUDE.md citing PR #1206 as case study** (P2, docs). Shipped in PR #1216.

#### Tooling (P2)

- ✅ **#1209 — vulture-based pre-push check for unused private methods** (P2, tooling). Shipped in PR #1220 as `scripts/check-no-dead-private-methods.py` (pure-Python; no new dependency).

#### Test strengthening (P3)

- ✅ **#1208 — strengthen idempotency test for normalize pass with explicit zero-patch assertion** (P3, test). Shipped in PR #1217. Also added new public test API `LiveViewTestClient.render_with_patches()`.

#### Acceptance

- All 5 issues close via merged PRs.
- `.pipeline-templates/{feature,bugfix}-state.json` Stage 4 has the reproducer-first mandatory item.
- `CLAUDE.md` contains a "Bug-report triage" section.
- Vulture (or equivalent) runs in pre-push and flags unused private methods.
- Idempotency test asserts both no-exception AND zero-patches.

#### Deferred to later milestone

- **#1207** — heterogeneous + nested `list[Model]` shapes in normalize pass. Needs a design pass on whether to scan-full-list, recurse-bounded, or document-as-unsupported.
- **#1212** — audit pipeline-bypass merges + harden retro-gate. Larger effort: audit script + scheduled CI check + tune false-positive thresholds.
- **#1214** — CodeQL sanitizer model for `sanitize_for_log`. Requires investigation into CodeQL custom-query authoring; potentially 1-2 hours just to determine tractability.
- **#1215** — `.pxd` line-ending cleanup. Small chore; can ship anytime, no blocker.

#### Sequencing strategy

1. **#1213 first** — pure docs, no code dependencies, ~20 min.
2. **#1208 + #1210 + #1211 in parallel** — small standalone changes, no shared files. Could ship as 3 PRs or batched as one "v0.9.5 process polish" PR.
3. **#1209 last** — needs the most investigation (vulture configuration, whitelist tuning). May expose pre-existing dead methods to triage.

#### Pipeline runner notes

- `/pipeline-drain --milestone v0.9.5 --label tech-debt` to triage. Will pick up issues already added to this milestone.
- v0.9.5 retro lessons apply: reproducer-first (the issues being shipped here MAKE this discipline structural — meta-applicable), reviewer-prompt budget, two-commit shape per v0.9.1 retro #181.

---

### Milestone: v0.10.0 — Rust Polish (next minor after v0.9.0 stable)

*Goal:* Three sub-week, low-risk Rust additions that compound the existing Rust-side wins (template engine, VDOM, fragment cache). Each is Django-compatible — no surface change for user code; just faster + safer plumbing underneath.

**Status (planning):** 0 of 3 PRs shipped. Targeted to ship as the next minor after v0.9.0 stable cuts. If 1.0 has cut by then, this becomes v1.1.

**Why ship as v0.10 not v1.0:** the 1.0 quality gates (accessibility / WCAG, Dead View / progressive enhancement, soak) are the 1.0 blocker. These three Rust items are pure-perf / pure-safety wins — they don't move the 1.0 release-readiness needle. Better to land them in a focused minor where soak is bounded.

#### Items

- [ ] **#1 — WebSocket payload validation in Rust** (P1, security + perf double-win, ~1 week). Every inbound WS frame today goes through Python: type whitelist, `ref` is int, `params` is dict, `event` name is allowed. djust_core can pre-validate before any Python touches it. Drops malformed/malicious frames before Python overhead; tightens the security surface (rate-limit, message-size cap, schema validation in one hot Rust path). First-PR shape: `crates/djust_core/src/wire.rs` — `validate_inbound_frame(json: &str) -> Result<ValidatedFrame, FrameError>`. `LiveViewConsumer.receive()` calls it, dispatches based on the validated shape.

- [ ] **#2 — Patch coalescing buffer** (P1, smoother high-frequency UIs, ~1 week). When multiple events fire within ~16ms (cursor moves, slider drags, animations), djust currently sends N patch frames; the browser applies them sequentially — wasted work. Rust adds a 16ms windowed buffer that merges patches targeting the same node before flushing. Cursor-tracking demos that fire 60 events/sec become ~6 frames/sec on the wire with no UI difference. First-PR shape: `crates/djust_vdom/src/coalesce.rs`. Activated by config: `LIVEVIEW_CONFIG = {"patch_coalesce_window_ms": 16}`. Default off until v0.10 soak.

- [ ] **#3 — Settings/config validator at startup** (P2, catches prod misconfig early, ~3 days). `LIVEVIEW_CONFIG` is a Python dict. Mistypes (`"hot_reload_auto_enable": "True"` instead of `True`) only surface at the first relevant code path. Rust-side validator at `django.setup()` time can check shape + types up front. Misconfig → loud error at boot, not silent broken behavior in prod. First-PR shape: `crates/djust_core/src/config_schema.rs` with serde-style schema. Reuses existing `LIVEVIEW_CONFIG` defaults from `python/djust/config.py`. Wired into `DjustConfig.ready()` (alongside the existing observability handler + HVR auto-enable blocks).

#### Acceptance

- All 3 PRs ship without breaking the existing wire protocol (additive only).
- Bench: WS payload validation in Rust beats the Python equivalent by ≥3× on the standard event-dispatch benchmark.
- Bench: patch coalescing reduces the 60-event/sec cursor demo's wire frames by ≥80%.
- Misconfig validator catches the 5 most common `LIVEVIEW_CONFIG` typos with a clear actionable error message.
- No regression in `make test` (4047 Python + 1486+ JS).

#### Out of scope (post-1.0)

- **Form validation hybrid** (Rust does mechanical validators; Python does `clean_*`) — needs careful soak because every Django form touches it. Logged in "Investigate & Decide" / Rust gap-closing.
- **Pre-render cache for static-ish routes** — bigger surface area, deserves its own milestone.
- **Rust + WASM client patcher** — biggest architectural Rust play but ~2-3 months and high risk; v1.x or v2.x.

---

### Milestone: v1.0.0rc14 — open-issue drain (#1635–1645)

*Goal:* Drain the post-rc13 open-issue bucket (reported against djust 1.0.0rc13, several from MAX Companion + downstream consumers). Bug-fixes and small tech-debt; each < 1 day.

**Priority Matrix**

| Priority | Issue | Summary | Milestone |
|---|---|---|---|
| **P0** | ~~check_object_permission async-wrap asymmetry (#1638)~~ ✅ | Per-event path calls sync `check_object_permission` from `async def` while mount wraps in `sync_to_async`; every URL-bound LiveView with sync ORM in `get_object()` reports "Access denied" on the first event | Shipped (PR #1646) |
| **P1** | ~~client.js re-eval SyntaxError on live_redirect/bfcache (#1635)~~ ✅ | `_TEXT_INPUT_TYPES has already been declared` when client.js re-evaluates on bfcache restore / live_redirect | Shipped (PR #1650) |
| **P1** | ~~`djust new` demo tables missing on deploy (#1637)~~ ✅ | Scaffold uses run-syncdb instead of makemigrations and ships no `migrations/__init__.py` | Shipped (PR #1651) |
| **P1** | ~~VDOM comment-filter mismatch (#1640)~~ ✅ | `getSignificantChildren` counts ALL comments but `getNodeByPath` counts only dj-if comments → index mismatch with regular HTML comments | Shipped (PR #1649) |
| **P2** | ~~Fold per-turn invariants into send/flush helpers (#1645)~~ ✅ | `_recovery_html` arming is hand-copied across send sites (drift risk, cf. #1639/#1644) | Shipped (PR #1652) |
| **P2** | ~~HTTP→WS dj-id parity test harness (#1642)~~ ✅ | Test-infra: assert HTTP-GET-render and WS-mount-render assign matching dj-ids (would test the #1641 hypothesis) | Shipped (PR #1653) |

**Not in this bucket:** #1636 (production half fixed in PR #1639; remainder tracked by #1641), #1641 (blocked on reporter's minimal repo).

**Shipped:** all six PRs (#1646/#1649/#1650/#1651/#1652/#1653) merged; released in **v1.0.0rc14**. A follow-up drain (#1647/#1648/#1654/#1655 → PRs #1656/#1657/#1658/#1659) landed post-rc14 and ships in the next RC.

---

### Milestone: v1.0.0rc17 — post-rc16 production-bug drain

*Goal:* Three production bugs reported against rc15/rc16 (post-release). Drain
to a single RC. P0 first.

**Priority Matrix**

| Priority | Issue | Summary | Notes |
|---|---|---|---|
| **P0** | ~~`client.min.js` `ReferenceError: ie is not defined` (#1676)~~ ✅ | terser `--mangle` × #1635 IIFE wrap renamed cross-module `applyPatches`→`ie` out of scope; crashes the minified client in prod + WS reconnect loop. | Shipped |
| **P1** | ~~`{% kanban_board %}` emits no `dj-id` anchors (#1678)~~ ✅ | Cards/columns rendered as positional HTML; a card move shifts child counts → VDOM patches against stale paths → failed patches + `html_recovery` on every drag. | Shipped (PR #1682) |
| **P1** | ~~VDOM version-mismatch recovery storm (#1677)~~ ✅ | Rapid events + `push_to_view` self-broadcast → non-sequential versions → strict sequential check treats each gap as corruption → `request_html` storm + intermittent reconnect. | Shipped |

---

### Milestone: v1.0.1 — first post-1.0 patch (13 issues, two drain waves)

*Goal:* The single 1.0.1 patch release. All work below ships together as 1.0.1
(one version bump, one tag). Design-gated features (#1562, #1561, #1557) stay in
v1.1.0. Drained 2026-06-04/05 via two `/pipeline-drain` passes — wave 1
(production bug + small fixes) and wave 2 (the durable-cure + review follow-ups
wave 1 surfaced). The wave split is process history only; it is **one release**.

**STATUS: COMPLETE (13/13 merged 2026-06-05).**
Wave 1 — PRs #1690 (#1688), #1691 (#1672), #1693 (#1683), #1694 (#1662),
#1695 (#1687), #1697 (#1602), #1698 (#1559).
Wave 2 — PRs #1709 (#1692), #1710 (#1699), #1711 (#1696), #1712 (#1708),
#1714 (#1707), #1715 (#1706).
New P0 surfaced + closed as dup of #1688: #1689. Follow-ups deferred to a later
milestone: #1713 (promote dogfood to blocking), #1716 (generalize cross-IIFE guard).

**Priority Matrix — wave 1 (production bug + small fixes)**

| Priority | Issue | Summary | Notes |
|---|---|---|---|
| **P0** | ~~`client.min.js` `ReferenceError: applyPatches is not defined` (#1688)~~ ✅ | Recurrence of #1676 class (terser mangle × IIFE wrap): sticky/embedded module references bare `applyPatches` cross-IIFE; throws only in minified prod bundle. Non-fatal but alarms every prod console + aborts `emitChildMountedEvents` tail. | Shipped (PR #1690) |
| **P2** | ~~SafeString over-escaped in `{% firstof %}`/`{% cycle %}` (#1672)~~ ✅ | Runtime-`SafeString` from a custom filter is double-escaped through the `get_value` pipe path in firstof/cycle tags. | Shipped (PR #1691) |
| **P2** | ~~Demo templates use dead `@click` (#1683)~~ ✅ | Example/demo templates use deprecated, non-functional `@click` → dead buttons; migrate to `dj-click`. | Shipped (PR #1693) |
| **P2** | ~~theming registry↔packs/manifest import SCC (#1662)~~ ✅ | Latent CodeQL cyclic-import in `djust.theming` (registry↔theme_packs / registry↔manifest). | Shipped (PR #1694) |
| **P2** | ~~Dedicated LISTEN DSN for `db.notifications` (#1687)~~ ✅ | Allow a dedicated LISTEN DSN separate from `DATABASES['default']`. | Shipped (PR #1695) |
| **P2** | ~~System check for legacy `data-djust-root`/`data-djust-view` attrs (#1602)~~ ✅ | DX: detect pre-1.0 attribute names during upgrade. *(moved from v1.1.0)* | Shipped (PR #1697) |
| **P2** | ~~Multi-tenant migration guide (#1559)~~ ✅ | Docs: django-tenants → djust.tenants. *(moved from v1.1.0)* | Shipped (PR #1698) |

**Priority Matrix — wave 2 (durable cures + review follow-ups from wave 1)**

| Priority | Issue | Summary | Notes |
|---|---|---|---|
| **P2** | ~~`{% firstof %}`/`{% cycle %}` ignore name-based `safe_output_filters` (#1692)~~ ✅ | `get_value_safe` doesn't honor the name-based safe-filter whitelist (e.g. `x\|safe`) the Variable arm uses. Closes the #1672/#1660 lineage. | Shipped (PR #1709) |
| **P2** | ~~`multi-tenant.md` cites non-existent `self.tenant_queryset()` (#1699)~~ ✅ | Pre-existing doc inaccuracy (real: `get_tenant_queryset`); also `DJUST_TENANT_RESOLVER`/`mixins` plural. | Shipped (PR #1710) |
| **P2** | ~~`DJUST_NOTIFY_DATABASE_URL` drops query params (#1696)~~ ✅ | Pass through known-safe libpq query items (sslmode, unix-socket host) for the direct-to-Postgres LISTEN use case. | Shipped (PR #1711) |
| **P2** | ~~CI dogfood `djust_check` against the demo project (#1708)~~ ✅ | Run `djust_check`/`djust_audit` over `examples/demo_project` in CI; would have caught #1683's dead buttons + the new T015. | Shipped (PR #1712) |
| **P2** | ~~Extend `check-doc-snippets.py` to `docs/website/guides/*.md` (#1707)~~ ✅ | Symbol/import-resolvability guard on guide prose; gate-off should fail on #1699's bug pre-fix. | Shipped (PR #1714) |
| **P2** | ~~Whole-class guard against the #1676 cross-IIFE class (#1706)~~ ✅ | Static lint for bare cross-IIFE refs; the class recurred 3× (#1676→#1688→#1689) and the guard found 2 more live instances (dialog, keyboard). | Shipped (PR #1715) |

---

### Milestone: v1.0.2-3 — nav-arc retro follow-ups (test-pollution + demo dogfood) (drain bucket → ships in 1.0.2)

**STATUS: COMPLETE (2/2 merged 2026-06-06) — PR #1743 (#1741), PR #1744 (#1742).** Accumulates into the 1.0.2 release.

*Goal:* Close the loop on the two tech-debt items the v1.0.2 navigation-arc retro
surfaced (Action Tracker #289/#290) before cutting 1.0.2 stable. Drain bucket:
accumulates into the **1.0.2** release. Drained 2026-06-06 via `/pipeline-drain`.

**Priority Matrix**

| Priority | Issue | Summary | Notes |
|---|---|---|---|
| **P2** | ~~Fix 2 `test_checks.py` pollution failures + audit module-level caches (#1741)~~ ✅ | `TestC003DaphneOrdering::test_c003_daphne_missing_info` (test_checks.py:286) + `TestSuppressChecks::test_no_suppress_by_default` (:4279) fail only under cross-test ordering (polluted check-registry/global state). Same class as #1733's `_route_map_cache` (routing.py:27). Find the polluting test, add an autouse reset, and audit module-level caches/registries for test-reset fixtures so the class stops recurring. | Shipped (PR #1743) |
| **P2** | ~~Dogfood `dj-navigate` + a client-hook in the demo (#1742)~~ ✅ | Add a `dj-navigate` cross-view flow + a `dj-hook` third-party-lib widget to `examples/demo_project`, with a playwright/demo-checks assertion, so nav-foundation (#1733) / hydration-flash (#1737) / hooks (#1738) regressions red-bar CI in-house instead of surfacing downstream. | Shipped (PR #1744) |

---

### Milestone: v1.0.2-2 — hydration-flash parity + client-hooks docs (drain bucket → ships in 1.0.2)

**STATUS: COMPLETE (2/2 merged 2026-06-06) — PR #1739 (#1737), PR #1740 (#1738).** Accumulates into the 1.0.2 release (re-cut 1.0.2rc3).

*Goal:* Finish the first-hydration flash story #1724 started, at the source, and
document the client-hook pattern for third-party JS libs. Both surfaced from the
same downstream integration (rent app, 1.0.2rc2). Drain bucket: accumulates into
the **1.0.2** release (re-cut 1.0.2rc3). Drained 2026-06-06 via `/pipeline-drain`.

**Priority Matrix**

| Priority | Issue | Summary | Notes |
|---|---|---|---|
| **P1** | ~~SSR render normalization parity (#1737)~~ ✅ | `render_with_diff()` normalizes via `_strip_comments_and_whitespace()` (template.py:154) but the initial render path (`render()` / `render_full_template`, :196/:832) does NOT — so SSR HTML and the first WS frame differ structurally (comments preserved + whitespace as-authored vs stripped/normalized), triggering a wholesale `morphChildren` re-render ("flash") on connect even with #1724. Fix at the source: apply the same normalization to the initial dj-root render so SSR is byte-equivalent to the first `render_with_diff()` output → first-hydration morph is a no-op. | Shipped (PR #1739) |
| **P2** | ~~Client-hooks docs for third-party libs (#1738)~~ ✅ | Extend `docs/website/guides/hooks.md`: document the `DjustHooks`/`dj-hook` pattern (register once in the persistent shell; `mounted`/`updated`/`destroyed`) for initializing Chart.js/Leaflet/editors so they survive `dj-navigate` SPA nav — and warn about the inline-`<script>`-in-reactive-root trap ("works on reload, silently blank on dj-navigate"). | Shipped (PR #1740) |

---

### Milestone: v1.0.2-1 — navigation foundation (drain bucket → ships in 1.0.2)

**STATUS: COMPLETE (1/1 merged 2026-06-05) — PR #1736 (#1733).** Accumulates into the 1.0.2 release (re-cut 1.0.2rc2 on top of the 7 PRs in 1.0.2rc1).

*Goal:* Make `dj-navigate` work with **zero wiring** — the foundation cluster of
the auto-navigation strategy (`/pipeline-strategy` 2026-06-05, Path 2; ADR-021).
`dj-navigate` is documented as SPA-over-WebSocket but silently full-reloads
without a manually-wired route map; this bucket auto-derives + auto-emits the
map so the documented behavior is real. Drain bucket: accumulates into the
**1.0.2** release (re-cut as 1.0.2rc2 on top of the 7 PRs already in 1.0.2rc1).
The opt-in `auto_navigate` capability (#1734) + nav-story reconciliation (#1735)
ride on top in v1.1.0 after this soaks.

**Priority Matrix**

| Priority | Issue | Summary | Notes |
|---|---|---|---|
| **P1** | ~~Auto-wire `dj-navigate` route map (#1733)~~ ✅ | Auto-derive the URL→view route map from the URLconf (no `live_session` required) and auto-emit it via `{% djust_client_config %}`; fix the `get_route_map_script` docstring (phantom `{% djust_route_map %}` tag) + navigation.md; add a system check; fold in #1361 route-map access tightening. | Shipped (PR #1736) |

---

### Milestone: v1.0.2 — second post-1.0 patch (7 issues: theming/hydration bugs + v1.0.1 review follow-ups + perf follow-up)

*Goal:* The single 1.0.2 patch release. Three production bugs surfaced
integrating djust 1.0.1rc1 into a real app (SSR→hydration child replacement
destroying client widgets; theming context-processor vars missing in includes;
the documented `{% theme_panel %}` tag rejected by the Rust engine), plus the
three tech-debt follow-ups the v1.0.1 drain explicitly deferred (#1713, #1716)
or filed (#1719), plus the perf follow-up (#1727) the #1722 fix surfaced — all
ship together as 1.0.2 (one version bump, one tag; not yet released). Design-gated
features (#1562, #1561, #1557) stay in v1.1.0. Drained 2026-06-05 via
`/pipeline-drain`.

**STATUS: COMPLETE (7/7 merged 2026-06-05).**
PRs #1725 (#1724), #1726 (#1722), #1728 (#1721), #1729 (#1716),
#1730 (#1713), #1731 (#1719), #1732 (#1727).

**Priority Matrix**

| Priority | Issue | Summary | Notes |
|---|---|---|---|
| **P1** | ~~SSR→hydration replaces dj-view top-level children wholesale (#1724)~~ ✅ | First WS hydration removes+re-adds the `dj-view` root's direct children instead of morphing in place — full-page re-render on every navigation (~150-250ms "double load") and destroys client-side widget state (Chart.js `<canvas>` goes blank). SSR HTML carries zero `dj-id`s; server sends hydrated HTML for ID-based patching but client replaces rather than morphs. | Shipped (PR #1725) |
| **P1** | ~~Context-processor theme vars empty in nested `{% include %}` (#1722)~~ ✅ | `theme_context` vars (`{{ theme_panel }}`/`{{ theme_head }}`) render at the top level of a LiveView template but are empty inside a nested `{% include %}` partial. View-instance attrs DO reach the includes; only context-processor vars don't. Incomplete #233. | Shipped (PR #1726) |
| **P1** | ~~Rust engine rejects `{% theme_panel %}` tag the docs recommend (#1721)~~ ✅ | The theming guide documents `{% theme_panel %}` (with `{% load theme_tags %}`) but the Rust template engine raises `RuntimeError: Unsupported template tag '{% theme_panel %}'`. Docs ↔ engine disagree (cf. #1452). Either support the tag in the Rust engine or update the docs to the `{{ theme_panel }}` context-string form. | Shipped (PR #1728) |
| **P2** | ~~Generalize cross-IIFE guard to top-level modules (#1716)~~ ✅ | `check-cross-iife-refs.mjs` only flags `decl.inGuard && !refInGuard`; a bare cross-IIFE ref between two top-level modules (22-51) is NOT flagged. 10/58 published fns are gap-exposed to the same ReferenceError-under-minify class. *(deferred follow-up from v1.0.1 #1706)* | Shipped (PR #1729) |
| **P2** | ~~Promote demo `djust_check` dogfood to blocking gate (#1713)~~ ✅ | #1708's dogfood step is `continue-on-error: true`; it has now shipped green on the runner. Flip to enforcing — extract a dedicated `demo-checks` job (decoupled from playwright flakiness) without `continue-on-error`. Add a unit test feeding the wrapper a synthetic error-severity payload so both gate arms are covered. *(deferred follow-up from v1.0.1 #1708)* | Shipped (PR #1730) |
| **P2** | ~~Ratchet down 33 tolerated eslint warnings (#1719)~~ ✅ | #1717 changed eslint policy to gate on errors, tolerate warnings — leaving ~33 project-wide warnings with no ceiling. Drive the count down (`catch (error)`→`catch (_error)` or `catch {}`; `no-var`→`const`/`let`; targeted `eslint-disable-next-line` for genuine FPs) then re-add `--max-warnings <N>` as a ratchet. *(filed from v1.0.1 #1718 review)* | Shipped (PR #1731) |
| **P2** | ~~Request-scope memoize `theme_context` (#1727)~~ ✅ | The #1722 fix applies context processors in `_sync_state_to_rust`, which runs on every WS event; `theme_context`'s four `_safe_render` tag bodies (`theme_head`/`theme_panel`/`theme_mode_toggle`/`theme_preset_selector`) are uncached. Add request-scoped memoization keyed on resolved theme state so the per-event re-run is cheap when theme state is unchanged but still reflects a switch when it changes. Must NOT first-sync-gate (breaks dynamic theme switching). | Shipped (PR #1732) |

---

### Milestone: v1.0.3 — dj-root boundary + nav-guard hardening (post-1.0.2 patch)

*Goal:* The 1.0.3 patch. A production-bug family surfaced integrating djust into
djust.org's marketing site: `render_full_template` mis-locating the `dj-root`
region boundary so page content rendered OUTSIDE `[dj-root]` and leaked across
`dj-navigate`. Plus CI hardening of the v1.0.2 nav/hooks guard. Drained
2026-06-07 via `/pipeline-drain`. Design-gated features (#1734, #1735, #1562,
#1561, #1557) stay in v1.1.0.

**STATUS: IN PROGRESS.**
Merged toward 1.0.3: #1747 (#1746 substring mis-detect, shipped in 1.0.3rc1),
#1750 (#1749 multi-line `<div>` open under-count), #1748 (nav/hooks guard
hardening, #1745), #1753 (#1752 item 1 — maturin build in nav-hooks-guard).

**Priority Matrix**

| Priority | Issue | Summary | Notes |
|---|---|---|---|
| **P1** | ~~Close-side `</div>` tolerance + consolidate dj-root scanners (#1751)~~ ✅ | `render_full_template`'s hand-rolled div-depth loop (open side fixed in #1750) and `_find_closing_div_pos` both hardcode the close tag as `</div>`, missing `</div >`/`</div\n>`. Add `</div\s*>` tolerance in `_find_closing_div_pos` (benefits all 6 call sites) and replace the duplicate hand-rolled loop with a `_find_closing_div_pos` call (multi-line-safe open + if/else handling). | Shipped (PR #1754) |
| **P2** | ~~Harden nav-hooks-guard: blocking-soak + CI dedup (#1752 items 2–3)~~ ✅ | Item 1 (maturin build) shipped in #1753. Remaining: (2) decide blocking-vs-`continue-on-error` soak for the Playwright guard; (3) extract a reusable workflow to de-duplicate the ~80% shared server harness between `nav-hooks-guard` and `playwright-tests`. | Shipped (PR #1753) |

---

### Milestone: v1.0.4-1 — deploy DX drain (doctor preflight + rollout status) (drain bucket → ships in 1.0.4)

*Goal:* Two small, drain-mechanical `djust deploy` CLI improvements in the same
deploy-DX theme as the just-shipped #1759 (`.gitignore`-respecting tarball + size
warning). Both consume signals/contracts the platform side already provides;
client-side changes only. Drained 2026-06-13 via `/pipeline-drain`.

**STATUS: ✅ COMPLETE.** Both #1760 + #1761 shipped in grouped PR #1767 (merged
`d1b42385`). Stage-11 deferred a 🟡 (doctor DATABASES env-read heuristic too
narrow) → follow-up #1768.

**Priority Matrix**

| Priority | Issue | Summary | Notes |
|---|---|---|---|
| **P2** | ~~`djust deploy` preflight "doctor" warning for platform-env-contract violations (#1760)~~ ✅ PR #1767 | Static preflight in `djust deploy` that **warns** (not hard-errors) when the resolved settings module hardcodes `SECRET_KEY`, doesn't read `ALLOWED_HOSTS` from env, doesn't consult `DATABASE_URL`, or resolves a sqlite `NAME` under the (read-only) project dir. Grep-level static checks + one-line "the platform injects these — read them from env" pointer. | Feature; complements #1759. Prevents the silent "successful deploy, 500s at runtime" chain that cost a multi-hour `max-companion` prod debug (2026-06-11). |
| **P2** | ~~Consume djustlive `serving_current` → print "rolling out" vs "active" (#1761)~~ ✅ PR #1767 | The deploy poll should read the additive `serving_current` boolean (server signal shipped in djustlive #517) and print "rolling out" instead of "active"/the URL until it's `True`, so users stop re-testing against stale rootfs during blue/green. Thin client-side change in `python/djust/deploy_cli.py`. | Feature; authoritative server signal already shipped. |

**#1760 — `djust deploy` preflight "doctor"** — `djust deploy` ships an app whose
Django settings can't work on the platform with no warning; a foreign (non-scaffold)
app silently violates the env-injection contract and only fails at runtime in prod.
Add a static preflight that warns on hardcoded `SECRET_KEY`, literal `ALLOWED_HOSTS`,
`DATABASES` not reading `DATABASE_URL`, and sqlite `NAME` on a read-only path.

**#1761 — consume `serving_current`** — djustlive's `deployment_status` now returns
an additive `serving_current` boolean (False while a new rootfs is built+current but
the old placement still serves during blue/green). `djust deploy` should print
"rolling out" until it's `True` so users stop re-testing stale rootfs.

---

### Milestone: v1.1.0-1 — parse-phase loop render cache (the #1967 follow-up lever) (drain bucket → ships in 1.1.0)

> NOTE: originally mislabeled `v1.0.8-3`/`ships in 1.0.8`; 1.0.8 was already shipped/frozen, so this is a v1.1.0 bucket (the work develops on the v1.1 line).

*Goal:* Drain the one tractable open issue left after the #1967/#1969 render-cache
arc — #1970, the **parse-phase** half of the same optimization. The render cache
(#1969) is Amdahl-bounded because html5ever parse + VDOM build are ~60% of
`render_with_diff`; #1970 caches the parsed VNode subtree per item so an unchanged
item skips BOTH render AND parse. Builds directly on
`crates/djust_templates/src/loop_cache.rs` under the SAME `loop_render_cache_enabled`
flag + the SAME two cacheability gates (position-independent + item-only body). The
new hazard vs #1969 is **dj-id re-assignment**: #1969's cached fragment is pre-dj-id
(safe), but a cached *parsed* subtree carries dj-ids assigned at a specific position
and must be re-keyed per the item's current position so the keyed VDOM diff
(#1678/#1682) stays correct — this is a hot-path VDOM-correctness change, NOT a
mechanical drain. Mandatory worktree-isolated adversarial review (as #1969 — it
caught the #1969 🔴 outer-context-staleness bug). The two `priority:low` bug-capture
feature epics (#1561 iter C, #1562 iter B) remain held for v1.1.0 (design-gated,
security surface — replay XSS / Redis auth / PII scrub).

**Priority Matrix**

| Priority | Issue | Summary | Target |
|---|---|---|---|
| **P2** | ~~cache PARSED VNode subtrees for unchanged loop items (#1970)~~ ✅ | Extend the #1969 per-item render cache to also cache the parsed VNode subtree (skip html5ever re-parse on reorder of unchanged items); same flag + gates; re-assign dj-ids per current position to keep the keyed diff correct. | Shipped (PR #1973) |

**#1970 — parse-phase loop render cache** — #1969 added a flag-gated per-item RENDER
cache (~1.6–1.7× render-phase on a reorder), but the render phase is only ~40% of
`render_with_diff`; the html5ever parse + VDOM build phases are ~60% — the bigger
lever. Cache the parsed VNode subtree per item (keyed by the same content-hash the
#1969 render cache uses) so an unchanged item skips both render and parse. Same two
cacheability gates; the new hazard is dj-id re-assignment on reuse. Adversarial
hot-path review mandatory; output must stay byte-identical cache on-vs-off incl.
dj-key reorder round-trip.

---

### Milestone: v1.0.8-2 — post-prevention open-issue drain (render-path bugs + check/test hygiene) (drain bucket → ships in 1.0.8)

*Goal:* Drain the five actionable open issues left after the v1.0.8-1 prevention
program — two render-path correctness regressions (both 1.0.7) plus three
check/test/serialization hygiene follow-ups surfaced by the prevention work. Two
of the five are **#1646 parallel-path twins** (the recurring class), so each fix
must converge the shared invariant, not patch one site. Public, post-disclosure.

**WU1 — `url_change`/`dj-patch` wire-version drift (P1, bug) [#1858].** `mount`
and `event` frames stamp the consumer-owned `_next_version()` counter (#1788), but
`url_change` (dj-patch clicks + popstate) is delegated to `ViewRuntime`
(`handle_url_change` → `dispatch_url_change` `runtime.py:679`; `_emit_event_render`
`runtime.py:885`), which stamps the **Rust render counter** instead — so the first
`url_change` version disagrees with the mount baseline, the
`clientVdomVersion === version - 1` check fails, and the client force-reloads.
`dj-click` works, `dj-patch` doesn't — the fingerprint. **#1788 parallel-path twin**
(#1646): #1788 wired the consumer counter into `handle_event` but not the runtime
delegate paths. Fix: route the runtime render-send paths through one shared
monotonic version source (give `Transport`/`ViewRuntime` a `next_version()` the
WS + SSE paths share, or have `WSConsumerTransport.send` rewrite `version` for
client-checked frame types). Carry the `_next_version_armed` recovery-arming
discipline (#1817). Reproduce-first with a real `WebsocketCommunicator` capturing
mount + url_change versions. Touches `runtime.py`, `websocket.py`.

**WU2 — inline `<script>` in dj-root not executed after the #1610 mount morph
(P1, bug) [#1848].** morphdom does not execute `<script>` it re-creates, so an
inline script inside dj-root (the morphdom-managed region) silently never runs on
mount — page handlers never register, no console error. 1.0.7 regression. djust
already re-executes classic `<script>` on the `live_redirect`/navigation morph
(#1635/#1650) — **parallel-path twin** (#1646): apply the same re-execution to the
initial mount morph (#1610) so mount and navigation behave consistently. Reproduce
with two real `<script>` elements through the mount-morph path (NOT `eval`×2 — see
the #1650 reproduction-fidelity rule). Optionally also a system-check warning.
Touches the client morph path (`static/djust/src/`). Downstream workaround already
applied (djust.org moved JS outside dj-root, v0.9.32).

**WU3 — allowlist re-exposes the serialization floor (P1, security/DX) [#1868].**
`serialization.py:362 _field_is_serializable` checks the per-model `allowed`
allowlist BEFORE the `_ALWAYS_EXCLUDED_FIELDS` floor, so
`djust_serializable_fields=['password']` re-exposes a floor field
(`password`/`is_superuser`/`is_staff`). Surfaced writing `docs/SECURE_DEFAULTS.md`.
Decide + implement the secure-by-default shape: make the floor unconditional
(allowlist can only narrow, never re-expose floor fields) with a documented opt-out
for the genuine edge case, OR keep current behavior + a loud system-check warning.
Plan stage resolves the design question; reproduce-first + gate-off. Touches
`serialization.py`, `docs/SECURE_DEFAULTS.md`.

**WU4 — test-ordering pollution in `test_demo_views` (P2, tech-debt) [#1862].**
`tests/unit/test_demo_views.py::TestDemoRegistration` — 4 urlconf-resolution
failures under full `-n auto`; passes in isolation. Find the polluter (urlconf
state leak). **Pollution-class fix → the 3-clean-runs verification gate applies**
(#1174). Touches the offending test setup/teardown.

**WU5 — `_get_project_app_dirs()` blind from inside the repo tree (P2, tech-debt)
[#1865].** Returns 0 dirs when `manage.py check` runs from inside the djust repo
tree (the `/djust/` path filter), blinding S009/S011 dogfooding from the repo
itself (the demo project was used instead). Fix the path filter so in-repo
dogfooding sees app dirs. Touches the check-discovery helper.

*Sequencing:* All five are largely file-disjoint → parallel-safe (one
worktree-isolated implementer per issue, #180). WU1/WU2 (render-path bugs) are the
highest value; WU3 is security-sensitive (planning resolves the design question);
WU4 needs the 3-clean-runs gate; WU5 is small. Bugs ship as individual PRs (never
grouped). Each closes with reproduce-first + gate-off (#1468) + the #1646
parallel-path audit where applicable.

---

### Milestone: v1.0.8-1 — Security-drift prevention (post-F1–F29 audit) (drain bucket → ships in 1.0.8)

*Goal:* Stop recurrence of the two root-cause classes the F1–F29 audit found —
**parallel-path drift** (a control on one transport, missing on a parallel one) and
**secure-by-default failures** — by **(Tier 1)** converging the residual duplicated
dispatch so drift is structurally impossible, **(Tier 2)** extending the WU1
anti-drift nets + system checks + CI to detect it pre-merge, and **(Tier 3)**
codifying the secure-default patterns. The event path is ALREADY converged on
`_validate_event_security` (do NOT re-plumb it); the residual drift is the duplicated
mount orchestration + the custom WS frame router. Public, post-disclosure — normal
hardening work. Full leverage analysis in the approved prevention plan.

*Sequencing:* T2-B + T2-A first (the nets de-risk Tier 1) → T1-B → T1-A (now
protected) → T1-C → T2-C / T2-D → T3.

**T2-B — Pin the mount-orchestration AST net (P1) [#1850]. LAND BEFORE T1-A.** Extend
`tests/test_mount_chokepoint_structural.py` to assert WS `handle_mount` carries no
mount orchestration beyond delegating to `runtime.dispatch_mount`. Effort M.

**T2-A — Extend the transport parity net (P1) [#1851].** Add auth / object-perm /
rate-limit / origin parity axes to `tests/test_transport_parity_security.py`
(identical verdict across `{ws, runtime, sse}`). Effort M.

**T1-B — Route WS `receive()` through `ViewRuntime.dispatch_message` (P1) [#1852].**
Replace the bespoke ~15-way switch for runtime-owned verbs (mount/event/url_change);
keep genuinely WS-only frames as an explicit documented extension set. Effort M.

**T1-A — Migrate `handle_mount` to a thin shim over `dispatch_mount` (P1) [#1853].**
Highest leverage — removes the duplicated mount orchestration (the drift root cause).
Gated behind T2-B. Effort L, high blast radius (sticky / actors / signed snapshot).

**T1-C — Object-permission on the HTTP-API path (P2) [#1857].** Verify whether any
`@expose_api` / `@server_function` handler is object-scoped → add
`enforce_object_permission` or document by-design N/A. Effort S.

**T2-C — System checks S009 (event-handler-needs-auth) + S011 (CSP/inline-script) (P2) [#1854].**
S010 rate-limit-presence advisory/opt-in only. Reuse the S001–S008 AST scaffold. Effort M.

**T2-D — Make bandit blocking + a tiny browser-smoke (P2) [#1855] (closes #1849).**
Block on new high-severity bandit findings; add a 2–3 page Playwright canary for the
runtime-break class (#1848/#1849) the pytest suite can't see. Effort S–M.

**T3 — Codify secure defaults (P3) [#1856].** `docs/SECURE_DEFAULTS.md` (denylist /
signed-snapshot / fail-closed-gate / safe_setattr catalog), PR-checklist "Secure
defaults" subsection, lightweight quarterly audit cadence. Effort S. *(Related: the
#1848 morph inline-`<script>` regression fix — re-execute classic scripts on the
mount morph like the `live_redirect` path — rides T1-B or lands standalone.)*

---

### Milestone: v1.0.7-4 — transport/API hardening drain (drain bucket → ships in 1.0.7)

> ⚠️ **SECURITY — COORDINATE DISCLOSURE BEFORE PUSHING PUBLIC.** Same posture as
> v1.0.7-3: detailed specs live in the PRIVATE `scratch/sec-audit/FINDING-*.md`
> docs + will be filed as private GHSAs. Non-disclosing; do NOT enrich with
> exploit detail in this public-tracked file ahead of a coordinated fix/release.
> Finding tags (`[F26]`…`[F29]`) map to the private docs.

*Goal:* Close the four open transport/API-layer findings surfaced after the
v1.0.7-3 wave. Same root family as v1.0.7-3 (the live transports diverging from
the request/auth model the HTTP path assumes), plus an API-exposure default.

**WU1 — Reconstructed-request Host propagation (P1) [F26].** The WS `handle_mount`
and runtime `_build_request` rebuild a synthetic `RequestFactory` request with no
`HTTP_HOST` (defaults to `testserver`), so host/subdomain `TenantResolver`s
misresolve the tenant on the live path (cross-tenant exposure under
`STRICT_MODE=False`, broken tenancy under the default). Fix: extract the client
Host from the WS scope, validate against `ALLOWED_HOSTS` (reuse the CSWSH
`_is_allowed_origin`/`validate_host` logic), and pass it (plus scheme/secure) into
the reconstructed request so resolution matches the HTTP path. Parity test
HTTP==WS tenant. Touches `websocket.py`, `runtime.py`.

**WU2 — Per-caller shared rate-limit bucket (P1) [F27][F28] (the ADR-008 refactor).**
The per-handler `@rate_limit` is enforced via the per-CONNECTION
`ConnectionRateLimiter` (N connections → N× allowance), and the HTTP-API limiter
keys on raw `REMOTE_ADDR` (shared/mis-keyed behind a proxy; spoofable if
`REMOTE_ADDR` is XFF-derived). Fix: move the per-handler `@rate_limit` to a SHARED
process-level bucket keyed by `(caller, handler)` where `caller` = `user:<pk>`
else `ip:<resolve_client_ip(...)>` (the #5/#28 helper honoring
`DJUST_TRUSTED_PROXY_COUNT`), used by WS + SSE + the HTTP API so the budget is
per-caller and uniform across transports and connections. Keep the per-connection
`ConnectionRateLimiter` ONLY for the global per-message abuse-disconnect (#17).
Touches `rate_limit.py`, `websocket_utils.py`, `api/dispatch.py`, `sse.py`.

**WU3 — Gate the OpenAPI schema endpoint (P2) [F29].** `OpenAPISchemaView`
(`/djust/api/openapi.json`) is served unauthenticated, enumerating every
`expose_api` handler's URL, view-class/handler names, params, and docstrings.
Fix: gate it (require auth, or DEBUG-only, or opt-in `DJUST_API_OPENAPI_PUBLIC`
default off) with a non-disclosing 404 when gated — mirroring the #9 observability
gate. Touches `api/openapi.py`, `api/urls.py`.

*Sequencing:* WU1/WU2/WU3 are largely file-disjoint → run in parallel; WU2 is the
larger refactor. Each closes with an HTTP↔WS (or anonymous-vs-authed) parity test
extending the WU1 enforcement harness from v1.0.7-3. (Code-hygiene rider, NOT a
security finding: a boundary-less `startswith` in the dev-only `seed_fixtures` MCP
tool — fold into a #22 `startswith`-sweep, no GHSA.)

---

### Milestone: v1.0.7-3 — transport-path consolidation + secure-by-default hardening (drain bucket → ships in 1.0.7)

> ⚠️ **SECURITY — COORDINATE DISCLOSURE BEFORE PUSHING PUBLIC.** The detailed
> specs, reproductions, and CWE classifications for the items below live in the
> **private** `scratch/sec-audit/FINDING-*.md` docs (gitignored) and will be
> filed as **private GitHub Security Advisories**. This milestone entry is
> deliberately written at the *remediation/architecture* level and must **not**
> be enriched with exploit detail in this public-tracked file (origin =
> `djust-org/djust`) ahead of a coordinated fix/release. Land the fixes on the
> private staging remote, publish the GHSAs, then push to public origin + cut the
> patch release together. Finding tags below (`[F16]`…`[F25]`) map to the private
> docs and are opaque to outside readers — implementers/pipeline read the spec
> from `scratch/sec-audit/`.

*Goal:* Close a cluster of audit findings whose **root cause is parallel-path
drift** (Action #1646): the framework grew its security controls on the
WebSocket transport one pentest at a time (#653 CSWSH, #1819 mount-URL traversal,
#107 rate-limit, the WS-mount auth fixes), then added the SSE/runtime transport
as a *second* dispatch path that re-implemented the happy path but **did not
inherit the accumulated hardening**. `ViewRuntime` (`runtime.py`) already exists
as the transport-agnostic chokepoint and is ~30% adopted (WS `handle_url_change`
and the SSE message endpoint route through it; WS mount/event and the SSE
GET/event endpoints do NOT). This milestone **finishes that migration** so every
security-relevant operation happens exactly once, inside `ViewRuntime`, with a
**transport-parity test that makes future drift mechanically detectable** — then
fixes the handful of findings that are genuinely single-path secure-by-default
gaps (which consolidation alone would NOT fix).

*Architectural principle to enforce:* a transport may only `send` and expose
`session_id` / `client_ip` / **authenticated principal**; it may NOT mount,
dispatch, validate, or apply state. Transports become structurally incapable of
skipping a control, so a future transport (or a refactor) cannot re-open the
class. (See the design analysis captured in this session.)

*Finding → work-unit map (specifics PRIVATE):*

| Finding (private) | Class | Closed by |
|---|---|---|
| [F19] | secure-by-default (single path) | WU6 |
| [F24] | transport control missing on SSE | WU5 |
| [F22] | duplicated gate + insecure default | WU2 |
| [F23] | parallel-path drift (validator) | WU2/WU4 |
| [F25] | transport control missing on SSE | WU5 |
| [F21] | divergence from `safe_setattr` discipline | WU2 |
| [F20] | secure-by-default (single path) | WU7 |
| [F18] | divergence from central error path | WU8 |
| [F17] | single gate skipped on one path | WU5 |
| [F16] | parallel-path drift (client nav) | WU9 |

**WU1 — Transport-parity enforcement net (P0, test-infra; build FIRST).** Before
refactoring, add the guard that makes drift detectable (the second half of
#1646). (a) A parity suite that drives identical payloads through **both** WS
(`WebsocketCommunicator`) and SSE (async HTTP client) and asserts identical
security *outcomes* (mount-URL traversal neutralised, cross-origin/`javascript:`
redirect rejected, view-resolution allowlist enforced + fail-closed, auth
required at mount, cross-principal event rejected, abuse rate-limit fires). (b) A
single-chokepoint **structural test** (mirrors the count-test pattern #1125):
assert no `__import__(client_input)` / raw `setattr(view, client_key)` /
`factory.get(client_url)` exists outside `runtime.py` + `security/`. (c)
Stage-4/Stage-11 checklist rule: "new transport or message handler MUST route
through `ViewRuntime`; new security control MUST live in the runtime/`security/`,
never a transport" — operationalizes #1646 as a gate.

**WU2 — Finish the `ViewRuntime` chokepoint (P0, foundation; split-foundation
#1122 — ship + soak before WU3/WU4 stack on it).** Move the controls that today
live only in `websocket.py`'s inline handlers down into
`ViewRuntime.dispatch_mount`/`dispatch_event`, extracting shared validators into a
`security/` module both transports import: mount-URL validation (one shared
`_validate_mount_url`); **registry-based view resolution** (build a registry of
mountable `LiveView`s at startup; look up `view_path` — never `__import__` a
client string) with a single **fail-closed-when-unset, module-boundary-matched**
allowlist; a shared `safe_setattr`-based state-apply helper. [F21][F22][F23]

**WU3 — Migrate WS handlers to thin runtime shims (P1, large; incremental).**
Rewrite `handle_mount` → `handle_event` → `handle_mount_batch` →
`handle_live_redirect_mount` as shims over `runtime.dispatch_*`, exactly like
`handle_url_change` already is (the #1237 pattern). WS-only concerns (channel
groups, presence, actors, time-travel, pre-render optimisation) stay in the
consumer but wrap the runtime call. Do **mount first** (smaller), then **event**
(`handle_event` is ~1000 LOC — the riskiest; WU1's parity suite + existing WS
tests are the safety net). `server_push` (channel-layer) routes its state-apply
through the WU2 shared helper. [F21]

**WU4 — Migrate SSE direct paths to the runtime (P1, smaller, high-value).**
Replace `_sse_mount_view` → `session.runtime.dispatch_mount` and
`_sse_handle_event` → `session.runtime.dispatch_event` (SSE already holds a
`ViewRuntime` and its message endpoint already uses it — mostly deletion).
Auto-aligns SSE mount/event with the hardened chokepoint. [F23]

**WU5 — SSE/transport-edge security controls (P0/P1).** The controls WS gets
implicitly that SSE lacks: (a) **principal-binding** — add an
`authenticated_principal` to the transport abstraction; the runtime verifies it
on every dispatch; WS fills it from Channels `scope["user"]`, SSE binds the
owner at mount + **server-issues** the session token (no client-chosen id);
(b) per-IP/global **session caps + creation rate-limit + register-after-mount**
for SSE, mirroring the WS connection rate-limiter/abuse-disconnect; (c) route WS
**binary frames through rate accounting** (separate upload bucket) so the gate
isn't bypassed. [F24][F25][F17]

**WU6 — Serializer secure-by-default field exposure (P0, single-path,
INDEPENDENT — can ship first as the highest-severity quick win).** Add a
sensitive-field denylist (always-exclude `password` + configurable
`DJUST_SENSITIVE_FIELDS`) and a per-model allowlist opt-in to the model
serializer; make the JIT serializer's no-template-path fallback emit only the
safe identity subset (`pk`/`__str__`/`__model__`), not every field. (Consolidation
does NOT fix this — the single path is itself the gap.) [F19]

**WU7 — Upload content-validation fail-closed + active-content handling (P1,
single-path).** Flip the magic-byte validator's unknown-type default to
fail-closed (or an explicit `allow_unsignatured` opt-in); stop treating SVG as a
default-benign image (explicit opt-in + sanitise on the active-content path);
document upload serving hygiene. [F20]

**WU8 — Central-path error rendering for embedded children (P1).** Route the
embedded-child render-error path through the existing
`handle_exception`/`create_safe_error_response` (generic in prod) + `escape()`,
instead of its own raw error string. [F18]

**WU9 — Shared client navigation-target validation (P1, client JS).** One
`safeNavigationTarget()` helper (allow same-origin path + http(s) absolute;
reject `javascript:`/`data:`/protocol-relative/opaque-origin) applied at every
`location.href` navigation sink on both transports; refactor the existing WS
inline guard to use it so the two can't drift again. [F16]

*Sequencing:* WU1 (enforcement net) first — everything after is verified against
it. **WU6 in parallel/immediately** (worst finding, single-path, no dependency).
Then WU2 (foundation, soaks) → WU3 → WU4 (consolidation auto-aligns the drift
cluster) → WU5 (transport-edge controls) → WU7/WU8/WU9 (independent secure-default
+ client fixes). Do NOT bundle the consolidation into one PR (split-foundation
#1122). Net: ~7 of 10 findings close as a side-effect of finishing a migration
that's already 30% done, and can't recur (parity suite + structural gate +
"transports do I/O only" boundary).

---

### Milestone: v1.0.7-2 — retro follow-up drain (DX check + actor-path arming) ✅ DRAINED (drain bucket → ships in 1.0.7)

*Goal:* Drain the two tracked tech-debt follow-ups the v1.0.7-1 retro filed (#1837, #1840). The two `priority:low` bug-capture feature epics (#1561, #1562) remain held for v1.1.0.

*Outcome:* #1837 ✅ PR #1841 (new system check T017 — warns on `dj-view`/`dj-root` on a table-section element; empirical-canary validated). #1840 ✅ closed-investigation (arming the actor path with its already-extracted `result['html']` would double-strip on recovery → worse than the LOW drift; proper fix deferred until `use_actors` graduates; bare site pinned).

**#1837 — system check: warn when `dj-view`/`dj-root` is on a table-section element (Action #307, P2, tech-debt)** — ✅ SHIPPED (PR #1841, T017). A LiveView whose root element is `<tbody>`/`<thead>`/`<tfoot>`/`<tr>`/`<td>`/`<th>`/`<caption>`/`<col>`/`<colgroup>` renders to silent garbage: html5ever foster-parents the table elements at render time, so `<tbody dj-view>{% for %}<tr>…` renders as `<html><body>text</body></html>` (all rows dropped) with no error. Surfaced closing #1827. Add a new T-series template-scan check (WARNING) flagging `dj-view`/`dj-root` on a table-section tag, fix-hint "put the attribute on a wrapping element (the `<table>` or a surrounding `<div>`)". Lives in `python/djust/checks/templates.py` (next free `djust.T0xx` after T016). Honor `_is_check_suppressed`. Empirical canary (#1459): a `<tbody dj-view>` template fires it; a `<div dj-view><table>…` does not.

**#1840 — arm recovery on the actor event path (`use_actors=True`) once its html shape is verified (Action #308, P2/low, tech-debt — investigate first)** — PR #1838 routed every render-send path through `_next_version_armed(html)` EXCEPT the actor event path (`websocket.py:3100`, bare `_next_version()`), because its `result['html']` (Rust actor output) shape isn't guaranteed to be the pre-strip render the recovery path expects. **Investigate first:** verify the actor `result['html']` shape. If it is (or can be normalized to) the pre-strip full render → route through `_next_version_armed(html)` + add a `use_actors=True` `WebsocketCommunicator` recovery-version test (mirror `test_time_travel_jump_recovery_version_is_current`). If it's already-extracted content that the recovery path can't strip → document why it must stay bare (and adjust the recovery path or leave as accepted-LOW). Severity low (experimental opt-in path; extra round-trip, not data loss).

### Milestone: v1.0.7-1 — post-1.0.6 open-issue drain (tech-debt + VDOM follow-up) ✅ DRAINED (drain bucket → ships in 1.0.7)

*Outcome:* #1817 ✅ PR #1838 (structural `_next_version_armed` helper — recovery armed on all render-send paths); #1830 ✅ PR #1839 (deterministic rAF-controlled dj-transition test); #1827 ✅ closed-without-code (no prod repro; DX follow-up #1837 filed). #1561/#1562 held for v1.1.0.

*Goal:* Drain the three tractable open issues remaining after 1.0.6 shipped — two tech-debt items + one VDOM `diff_html` follow-up. The two `priority:low` bug-capture feature epics (#1561 iter C, #1562 iter B) are held for v1.1.0 (multi-component features with security surface — replay XSS / Redis auth / PII scrub — that need design, not a mechanical drain).

**#1830 — flaky `dj_transition` 'active/end on next frame' test under full `make test` (P2, tech-debt)** — ✅ SHIPPED (PR #1839). `tests/js/dj_transition.test.js` intermittently fails under the parallel JS run (`expected false to be true`) but passes 3/3 in isolation. It's a `requestAnimationFrame`-timing assertion sensitive to event-loop scheduling under load — the same outlier-sensitivity class as #1795 (and the rc1 perf-benchmark mean→median fix). Fix: drive the rAF stub deterministically (resolve a microtask / fake-timer the frame) and assert the class transition by **event ordering**, not by real-frame timing. Pair with a gate-off sibling so the assertion still distinguishes the real transition (#1200/#1468).

**#1817 — `_recovery_version` can go stale vs `_last_sent_version` across non-arming send paths (P2, tech-debt)** — ✅ SHIPPED (PR #1838). After #1816 (#1788), every client-checked frame stamps `_last_sent_version` and `_arm_recovery` captures `_recovery_version = _last_sent_version` at arm time, but some send paths advance the counter WITHOUT arming: the deferred-activity render (`websocket.py:1358/1382`) and the time-travel paths (jump/component_jump/forward_replay). If one interleaves between an arming frame and a later `request_html`, `_recovery_version` is older than the client's `clientVdomVersion` → the `html_recovery` resets to a stale version → another `data.version - 1` mismatch → an extra recovery round-trip. Severity low (an extra round-trip, not data loss, post-#1785). Fix: arm/refresh recovery on those paths too — the structural cure is to funnel version-advancing sends through one helper that keeps `_recovery_version` consistent (parallel-path-drift #1646). Reproduce-first against a real `WebsocketCommunicator`.

**#1827 — `diff_html` bare table-fragment rows foster-parented to `#text` (#1826 Defect-1 remainder) (P2, bugfix)** — ~~CLOSED without code (investigation outcome)~~: the synthetic repro reproduces, but **no real djust render path produces a bare table-section fragment** — a `<tbody dj-view>` template is foster-parented at *render* time (renders as `<html><body>a<!--dj-if…--></body></html>`), so `diff_html` never receives the problematic input from a real view. The actionable finding (table-section-rooted views render to silent garbage) is filed as **#1837** (system check to warn on `dj-view`/`dj-root` on a table-section element).

### Milestone: v1.0.6-5 — VDOM dj-if duplicate marker id in `{% for %}` loops (#1832) ✅ SHIPPED (PR #1834) (P0, drops rows; drain bucket → ships in 1.0.6)

*Goal:* Fix `{% if %}` inside `{% for %}` reusing ONE compile-time-ordinal `dj-if` marker id across all iterations → duplicate ids → unpairable `MoveSubtree` (`close marker not found`) → most patches fail → recovery morph drops a row per toggle. Distinct from #1826/#1828 (relative-vs-absolute move decision); this is duplicate *marker ids within a loop*.

**#1832 — dj-if marker ids must be unique per rendered loop iteration (P0, bugfix)** — Root cause: `crates/djust_templates/src/renderer.rs:556` emits `<!--dj-if id="if-<hash>-N"-->` where `N` is the parser's compile-time ordinal; the `For` node (renderer.rs:564) renders the same `If` node once per iteration, duplicating the id. Fix: thread a loop-index path through the render `Context` (mirroring the existing `__djust_cycle_counter` save/restore in the For loop) and append it to the marker id at emission so it is unique per iteration AND stable across re-renders that don't change the loop (diff still pairs when only sibling state toggles). Close marker has no id; strip-regex + VDOM differ treat ids as opaque. Reproduced server-side via `render_with_diff()` (the issue's repro: 16 rows → `if-<hash>-0/-1` each ×16, toggling table class → 15 unpairable MoveSubtree).

### Milestone: v1.0.6-4 — `checks.py` modularization (#1822) ✅ SHIPPED (PR #1833) (drain bucket → ships in 1.0.6)

*Goal:* Split the 4,268-LOC `python/djust/checks.py` monolith into a `checks/` package (submodules per check family) for navigability/contributor-experience. Pure refactor — preserve every check ID (S001–S007, C/V/T/A/Q/Y/D series) and Django `AppConfig.checks` discovery. Now unblocked: #1821 (S007) has landed.

*Outcome (PR #1833):* Split into 8 family submodules (utils/configuration/integrations/components/security/templates/accessibility/quality); `__init__.py` fires every `@register` + re-exports all public+private symbols. Zero behavior change (deterministic invariant snapshot vs git monolith: 13 checks / 112 symbols / 8 messages identical), full suite 5765 passed with **zero test edits** — the 6 monkeypatched-by-path helpers are referenced via `_root` so `patch("djust.checks.X")` still works. Three split-specific traps surfaced + handled: (1) monkeypatch audit must grep all 3 idioms (`patch("mod.X")` / `patch.object(alias,"X")` / `monkeypatch.setattr(alias,"X")`) — found 6 helpers, not 2; (2) in-body `from .X` resolves one level deeper in a submodule (rewrite to absolute); (3) a behavior-invariant snapshot of order-dependent checks must fix the run order. Adversarial review PASS; 35-case regression guard added.

**#1822 — Modularize `checks.py` (4,268 LOC) into submodules (LOW, refactor)** — Convert `checks.py` → a `checks/` package via single-script transformation (#1312). **Load-bearing constraint surfaced at plan time:** the issue's premise "`__init__.py` re-exports maintain compatibility" is *incomplete* — re-exports preserve `from djust.checks import X` but NOT the ~50 `patch("djust.checks._get_project_app_dirs")` / `_has_multiple_permission_groups` monkeypatch-by-path sites (a moved check resolves bare names in its own module globals, not the patched `djust.checks` namespace). Zero-test-change design: keep the two monkeypatched helpers defined in `checks/__init__.py` and have moved checks reference them through the root module (`import djust.checks as _root; _root._get_project_app_dirs()`) so the patch still takes effect at call time; re-export every public+private symbol the tests import (`_strip_verbatim_blocks`, `_DJ_ACTIVITY_NAME_RE`, `_CLIENT_NAME_SAFE_RE`, `_PII_NAME_PATTERN`, `_parse_psycopg_version`, `_routed_liveview_classes`, the three `_check_*`/`_build_*` mount helpers, `_DOC_DJUST_EVENT_RE`, `_DOC_DISPATCHED_DJUST_EVENTS`, exceptions). Invariant gate: registered-check-ID set + `manage.py check` output identical before/after; full `test_checks*` suite green untouched.

### Milestone: v1.0.6-3 — VDOM dj-if MoveSubtree latent bug (P0, drops rows; since v1.0.0) (drain bucket → ships in 1.0.6)

*Goal:* Fix the P0 VDOM-engine regression #1826 — `diff_html` emits unpairable `MoveSubtree` + flattens inserted elements to `#text` for `{% if %}`-wrapped rows in a loop, dropping a table row per toggle. Warrants 1.0.6rc2.

**#1826 — `diff_html` MoveSubtree of dj-if boundary fails on client + element flattened to `#text` (P0, bug, latent since v1.0.0 — introduced with the MoveSubtree feature #1666, commit 912e630c; NOT new in 1.0.6rc1, just reported on it)** — A server-rendered `{% if show %}` wrapping a sibling `<tr>` inside a `{% for %}` loop drops a row per toggle. Root cause in `crates/djust_vdom/src/diff.rs` (MoveSubtree emission ~304-310): for dj-if boundaries matched in both old/new, it emits `MoveSubtree` when `old_open_abs != new_open_abs` — but absolute offsets shift when an *earlier* empty dj-if fills, so later boundaries (`if-b-0`, `if-c-0`) get spurious moves the client can't pair (`close marker not found`) → 15/22 patches fail → `html_recovery` morph drops a row. Separately, the `<tr>` inserted into the newly-non-empty dj-if body is emitted as a flattened `#text` node (tag/attrs dropped). Reporter handed a dependency-light `diff_html` reproducer (drops in as a Rust/`djust._rust` test): 1 failing (the bug) + 1 passing control (the class-toggle workaround). Reproduce-FIRST with it; the MoveSubtree fix must compare *relative* significant position (not raw absolute offset) and the body-insert must preserve the element. Same family as #1666/#559/#1678 (nested-conditional VDOM-patch boundaries). Workaround documented: toggle a CSS class, not structural add/remove (matches the existing dj-if-conditional canon).

### Milestone: v1.0.6-2 — security + DX drain (drain bucket → ships in 1.0.6)

*Goal:* Drain two security hardening items + a lint, all from `SECURITY_AUDIT.md`. The `checks.py` modularization (#1822) is tracked here but handled as a SEPARATE PR after #1821 (it interacts with S007 placement; LOW pri, 4,221-LOC pure refactor — not bundled with the security work).

**#1819 — Validate URL parameter in `handle_mount()` to prevent path traversal / CRLF injection (P0, security)** — `handle_mount` uses `data.get("url", "/")` in `RequestFactory.get()` without validation (TWO sites: `websocket.py:1955` AND `:4691` — parallel-path #1646). A crafted WS mount `url` with `../../admin/` or `\r\n` could set request context to an admin path (auth-bypass risk if a view inspects `request.path`), inject CRLF, or pollute logs. Fix: validate the url (must start with `/`, no `\r`/`\n`, reject absolute URLs) at BOTH sites — prefer a shared helper. Reproduce-first: verify what `RequestFactory.get()` actually does with each malicious input (the issue says "needs verification") before asserting the fix is load-bearing. Regression tests per the issue (`../../admin/`, CRLF, absolute URL).

**#1820 — Audit type-coercion edge cases in `validate_handler_params()` (P0, security)** — handler params coerce by default (`coerce=True`). Audit all coercion paths (str→int/float/bool) for malformed inputs (`"999 OR 1=1"`, `"true; DROP TABLE"`, `"1e308"`, `"0x41"`). Likely already safe (Python `int("999 OR 1=1")` RAISES, not truncates) — but VERIFY empirically, document the behavior, add security regression tests proving malformed inputs raise (not silently coerce), and consider a `@strict_types` option. May be investigation + test-hardening rather than a behavior change — let the audit determine.

**#1821 — Add S007 static check for `upload_entry.client_name|safe` patterns (P2, lint)** — client-supplied upload filenames are auto-escaped by default, but `{{ upload_entry.client_name|safe }}` bypasses escaping → stored XSS. Add check `S007` (WARNING) flagging `client_name|safe` in templates. Empirical canary (#1459): construct a synthetic `client_name|safe` template + confirm S007 fires; confirm a non-`|safe` use does not. Honor `_is_check_suppressed("djust.S007")`. New IDs after the existing S001–S005.

**#1822 — Modularize `checks.py` (4,221 LOC) into submodules (LOW, refactor — SEPARATE PR)** — pure refactor; preserve all check IDs + Django `AppConfig.checks` discovery via `__init__.py` re-exports. Single-script transformation (#1312). Handle AFTER #1821 lands (so S007 modularizes with the rest). Not part of the security drain wave.

### Milestone: v1.0.6-1 — consumer-owned VDOM send-version (drain bucket → ships in 1.0.6)

*Goal:* Land the deferred #1788 (Action Tracker #299) — the wire-version optimization that removes the recovery round-trip on `html_update` baseline-loss. Ships in the next patch (1.0.6).

**#1788 — Consumer-owned monotonic VDOM send-version so `html_update` fallback is accepted without a recovery round-trip (P2, optimization, drift-risk)** — The wire `version` is currently the Rust view's `self.version` (`crates/djust_live/src/lib.rs:582`), coupled to the Rust-view object lifetime, not the connection. On a baseline loss `render_with_diff` returns `patches=None` + a `version` that fails the client's `clientVdomVersion === data.version - 1` check (`static/djust/src/02-response-handler.js:58`) → `request_html` → recovery round-trip (harmless since #1785, but avoidable). Fix (Option 2): track `self._last_sent_version` on the consumer and stamp every outbound frame with `_last_sent_version + 1`, the single source of truth across ALL ~7 send paths (`handle_event`, `server_push`, `_run_async_work`, `handle_request_html`, hvr). **Drift caveat (the load-bearing risk, why this was deferred #299):** the client checks `data.version - 1` on EVERY frame, so the counter must stay consistent across every send path or the NEXT successful diff is rejected → recovery storm. Mirror the existing `_hvr_version` consumer-owned-counter precedent (`websocket.py:4239`). Reproduce-first against a real `WebsocketCommunicator`: baseline-loss → assert `html_update` accepted directly (no `request_html`) AND the next successful diff's version is still accepted (drift guard).

### Milestone: v1.0.5-5 — sticky-child recovery state-loss (P0 data loss) (drain bucket → ships in 1.0.5)

*Goal:* Fix the P0 data-loss bug #1813 — an `html_recovery` on a live connection wipes an embedded sticky child's user-interacted state back to `mount()` defaults. Ships in 1.0.5 (warrants a 1.0.5rc5).

**#1813 — Prerender + embedded sticky child: first parent patch misses `dj-id` → `html_recovery` → sticky-child state reset (P0, bug, DATA LOSS)** — On an HTTP-prerendered page embedding `{% live_render "Child" sticky=True %}`, the first parent patch carries a `SetAttr data-djust-embedded` on the child wrapper addressed by **path** (the prerender `skipMountHtml` morph, #1610, never stamps a `dj-id` on that wrapper — fix (a), same class as #1678). If the child's subtree drifted (user interacted), the path no longer resolves → patch fails → `html_recovery`. The recovery re-renders the parent, re-running `{% live_render sticky=True %}` → the child re-mounts to `mount()` defaults → **the user's interactions are silently discarded** (fix (b), the fundamental fix — *any* recovery cause wipes sticky state; #1471 covered WS-reconnect but not live-connection recovery). Reproduce-first against a real WebsocketCommunicator (drift child → trigger recovery → assert child state preserved, not mount defaults). Prefer fix (b) (data-loss cure for all recovery causes); add (a) if it cleanly removes the avoidable trigger.

### Milestone: v1.0.5-4 — system-check DX + worktree tooling drain (drain bucket → ships in 1.0.5)

*Goal:* Drain two post-rc4 DX/tech-debt issues: a misleading + unsuppressible T004 system check, and the worktree pre-push gap left after #1798. Ships in 1.0.5.

**#1809 — T004 false positive for document-dispatched `djust:` events + ignores `suppress_checks` (P1, bug)** — T004 (`_DOC_DJUST_EVENT_RE`, `python/djust/checks.py`) flags `document.addEventListener('djust:navigate-end' | 'hvr-*' | 'layout-changed' | …)` as "should be window", but djust itself dispatches that family on `document` (`client.js`: `document.dispatchEvent(new CustomEvent('djust:navigate-end'))`), so the `fix_hint` would break correct listeners. Separately, the T004 emission site (`checks.py:3237`) doesn't call `_is_check_suppressed("djust.T004")` (contrast the V004 gate), so `DJUST_CONFIG["suppress_checks"]=["T004"]` is a no-op. Fix BOTH: scope T004 to the window-dispatched event family (allowlist; exclude navigate-*/hvr-*/layout-changed/ws-reconnected/time-travel-*) AND add the suppress guard. Scope to T004 only — the broader ~30-site sweep is #1607; file a follow-up if more sites are found (#1079).

**#1810 — worktree pre-push tests the MAIN source tree, not the linked worktree (P2, tech-debt)** — #1798 fixed interpreter resolution from any worktree, but editable `djust` still imports from the main checkout, so a worktree pre-push runs the suite against the wrong tree → subagents still `--no-verify`. Evaluate PYTHONPATH-shadowing the worktree `python/` in the hook vs accept-and-document. Low priority (CI authoritative).

### Milestone: v1.0.5-3 — sticky-child interactivity + DX drain (drain bucket → ships in 1.0.5)

*Goal:* Drain the post-rc3 sticky-child findings from the LLM eval harness (siblings of #1784/#1801) + a code-review nit. Ships in 1.0.5.

**#1802 — embedded sticky-child events return `noop` (P1, bug)** — a `{% live_render "Child" sticky=True %}` widget's `dj-click` routes to the child handler and the handler runs, but the consumer returns a bare `noop` (no patch produced/sent), so the DOM never updates — sticky widgets are render-only/non-interactive. Adjacent to the #1467 sticky-child event-routing investigation (events route via `view_id` at `websocket.py:2689`). Reproduce-first: a sticky child with a state-mutating `@event_handler`, click → assert a patch is sent.

**#1803 — sticky-child with its own `dj-view` → nested view binding (P2, DX/check)** — the sticky wrapper already emits `<div dj-view dj-sticky-view=…>` (`static/djust/src/45-child-view.js:24-26`); if the child template ALSO puts `dj-view` on its root, the output nests a duplicate `dj-view` and the child's client mount breaks (events silently don't bind). Only warned in an example-template comment today. Add a system check (and document on the `dj-sticky-view` reference).

**#1805 — `.exists()` vs `.is_dir()` collector nit (P2, tech-debt)** — from #1804 review: `utils._get_template_dirs_cached` guards the app `templates/` dir with `.exists()` while `DjustTemplateBackend._get_template_dirs` (`template/backend.py:69`) uses `.is_dir()`; the two parallel collectors should agree. Switch the cached helper to `is_dir()`.

### Milestone: v1.0.5-2 — render-path + cleanup drain (drain bucket → ships in 1.0.5)

*Goal:* Post-rc2 follow-ups. Cleanups #1791/#1794/#1795/#1796 already merged (in 1.0.5rc3); this entry tracks the render-path bug #1801. Ships in 1.0.5.

**#1801 — `{% extends %}` pages render without the base `<head>` on initial HTTP GET (P1, bug)** — every template-inheritance page (incl. the scaffold) renders unstyled on first paint: the served GET is the dj-root fragment only, no `<!doctype>`/`<head>`. Root cause (triaged symptom-up): `get_template`'s broad `except` (`python/djust/mixins/template.py:193`) swallows a post-resolution error → `_full_template = None` → `_render_full_template_inner`'s `else` (`:1022`) returns `self.render()` (fragment only). Fix: surface + fix the swallowed error so `_full_template` = the resolved full doc, AND narrow/log the `except` so a render-path error can never again silently degrade to fragment-only. Reproduce-first to capture what is swallowed.

### Milestone: v1.0.5-1 — WS recovery + render-path hardening drain (drain bucket → ships in 1.0.5)

*Goal:* Drain post-1.0.4 open bugs surfaced by the djust.org `/insights/` production
incident (WS recovery/version handshake) plus two render-path bugs and two
state/serialization tech-debt items. Ships as 1.0.5.

**#1785 — WS `request_html` recovery forces full page reload (P1, VERIFIED)** — On the
DJE-053 `html_update` fallback, `handle_event` (`python/djust/websocket.py:3740-3816`) sends
full HTML but never calls `_arm_recovery`, so a follow-up `request_html` returns "Recovery
HTML unavailable" → page reload. Reproduced locally with a gate-off self-test. Fix: arm
recovery on the `html_update` branch (mirror `:3726`). Breaks djust.org `/insights/` on 1.0.4.

**#1784 — embedded `{% live_render %}` 500s on initial HTTP render** — sticky-view pages
cannot be served on the first GET. Render-path bug.

**#1787 — `djust new` scaffold does not boot** — the generated asgi misuses `live_session`
and the scaffold trips its own system checks. New-user first-run blocker.

**#1786 — context/request leak into persisted LiveView state** — context-processor outputs
(`PermWrapper`, `FallbackStorage`, the request) get serialized into the Redis state backend,
producing a per-render warning flood + state bloat + `_prev_context_refs` fingerprint overflow.

**#1788 — consumer-owned monotonic VDOM send-version (follow-up to #1785)** — the VDOM version
is coupled to the Rust-view lifetime; a baseline loss resets it and the client rejects the
`html_update` (extra recovery round-trip). Track a connection-owned send-version across all
outbound frame paths.

---

### Milestone: v1.1.0 — post-1.0 backlog

*Goal:* Designed/deferred work that needs more than a drain-mechanical fix.

**Priority Matrix**

| Priority | Issue | Summary | Notes |
|---|---|---|---|
| **P2** | ~~System check for legacy `data-djust-root`/`data-djust-view` attrs (#1602)~~ → moved to v1.0.1 | DX: detect pre-1.0 attribute names during upgrade. | Moved into the v1.0.1 drain. |
| **P2** | ~~Multi-tenant migration guide (#1559)~~ → moved to v1.0.1 | Docs: django-tenants → djust.tenants. | Moved into the v1.0.1 drain. |
| **P2** | ~~bug-capture iter B — replay viewer (#1562)~~ ✅ | `/__djust__/replay/<blob>` read-only viewer. | Shipped (PR #2083) |
| **P2** | bug-capture iter C — Redis store + CLI + PII scrub (#1561) | Persistent capture store + `djust replay` CLI. | Feature; multi-day. |
| **P2** | ~~Cache tenant per WS session (#1557)~~ ✅ | Multi-tenant ASGI hot-path perf. | Shipped |
| **P1** | ~~`auto_navigate` — Turbo-Drive `<a>` interception, opt-in (#1734)~~ ✅ | Delegated click listener: SPA-navigate plain `<a href>` when the path resolves in the route map (opt-outs: modifier/middle-click, target/download, external, hash, `data-no-navigate`); same-view query-only → `live_patch`, else `live_redirect`. Config flag `auto_navigate`, **default OFF**. | Shipped (PR #1776) |
| **P2** | ~~Reconcile native dj-navigate vs external TurboNav (#1735)~~ ✅ | Position native `dj-navigate` as canonical; reframe `turbonav-integration.md` as interop (per-nav WS reconnect tradeoff). Docs/stance only. | Shipped |
| **P3** | ~~Route map & dj-navigation — reconsider client exposure (#1758)~~ ✅ | Investigation: what the route map exposes to the client; whether route-resolution logic should move into template render. No proposed design yet. | Shipped (PR #1775) |
| **P3** | ~~Deploy doctor: widen DATABASES env-read heuristic (#1768)~~ ✅ | The `_deploy_doctor_warnings` DATABASES check false-positives when the DB is built from individual `os.environ["DB_*"]` vars (not `DATABASE_URL`). Advisory-only today; widen before the doctor graduates beyond advisory. | Shipped (PR #1773) |
| **P3** | ~~VDOM compounding-reorder residual tail (#1669, **closed not-planned** — recorded here so the analysis isn't lost if revisited)~~ ✅ | ~6 / 6000 adversarial-corpus re-renders mis-patch when several keyed reorders + a `dj-if` boundary move compound in one parent; ~0 production incidence. Accepted after #1666 (`MoveSubtree`) / #1667 (`InsertChild.ref_d=None`) / #1668 drove the client-faithful-harness residual from ~40 → ~6. | Shipped |

---

## Investigate & Decide

Open questions that inform future direction:

- **Session/state storage** — Can template context be reconstructed from DB rather than stored in memory/Redis? Can any state move client-side (signed cookies, JWT)? What is typical session size at scale?
- **Debug toolbar completeness** — State size visualization is done (v0.3.7). Remaining: panel state persistence across TurboNav navigation (30s sessionStorage window implemented but edge cases remain).
- **VDOM edge cases** — Investigate remaining edge cases surfaced by proptest fuzzing.
- **Rust-side WASM compilation** — Could the VDOM diffing run client-side via WASM for even faster patches? Tradeoffs: larger JS bundle vs eliminating server round-trip for pure UI changes. Investigate feasibility and performance impact.
- **Django Ninja / DRF interop** — Some teams use djust for UI but need REST/GraphQL APIs alongside. Document recommended patterns; evaluate whether djust views can expose API endpoints without duplication.
- **Navigation API** — The Navigation API (`navigation.navigate()`) is the modern replacement for `pushState`/`popstate`, with better interception, transition tracking, and abort support. Chrome ships it; Safari/Firefox are implementing. Evaluate whether djust's `live_patch`/`live_redirect` should use it where available for cleaner SPA navigation and better integration with View Transitions API.
- **WebTransport** — Next-generation transport after WebSocket: lower latency, supports unreliable delivery (useful for cursor positions where dropped updates are fine), and multiplexing built-in. Chrome supports it. Evaluate as a third transport option alongside WebSocket and SSE for low-latency use cases.
- **Content-Visibility CSS property** — `content-visibility: auto` lets the browser skip rendering of off-screen content entirely. For djust pages with long lists or many components, this is free performance — the browser handles "virtual scrolling" natively. Evaluate documenting this pattern and ensuring VDOM patching doesn't interfere with content-visibility optimizations.
- **Popover API** — The HTML `popover` attribute provides browser-native popovers with light dismiss, top-layer rendering, and accessibility built-in. Evaluate integrating with `djust-components` dropdown/tooltip components as a progressive enhancement.
- **React Compiler-style auto-memoization (post-1.0)** — React 19's compiler automatically inserts `useMemo`/`useCallback` equivalents. Concrete plan: extend the Rust template parser (`crates/djust_templates`) with a dataflow pass that, for every subtree, computes the set of template variables it depends on (`Map<NodeId, Set<VarPath>>`). At render time, compare each subtree's depended-on vars against the previous render's values; unchanged → return cached HTML, skip re-rendering. Default ON; opt-out via `{% no_cache %}` for subtrees with hidden side effects. Closes the gap to React Compiler **structurally** — Rust at parse time has more AST visibility than React Compiler's JS-level inference. Profile target: a 1000-row table benchmark on a single-row mutation; measure render % skipped. ~2 weeks. Subsumes the existing manual `{% fragment %}` cache by making it default.

- **React Server Components analog: client-side islands story (post-1.0)** — RSC's user-facing value is "opt INTO client-side stateful islands inside an otherwise server-rendered page." djust already has the primitive — `react_components` / `register_react_component` / `ReactMixin` (see `python/djust/react.py`) — but undocumented as the RSC story and missing Astro-style hydration directives. Concrete plan, ~1 week:
  - Audit + harden the existing React component host. Make props serialization symmetric with the LiveView wire protocol so the same Python view can pass values into either a server-rendered subtree OR a client-side React island.
  - Add hydration directives: `{% react_component "Chart" hydrate="visible" %}` (Astro `client:visible`/`idle`/`load`/`media` equivalents). Browser doesn't load the React bundle until the island scrolls into view / browser idles / media query matches.
  - Generic component-host abstraction so the same surface works for Vue/Solid/Preact.
  - Document with 3 patterns: animation-heavy island (Framer Motion), third-party-React-only library (react-pdf, react-flow), gradual-migration island (existing React app embedded in a djust shell).
  - Closes the RSC gap **fully** for the user-visible pattern. The thing it doesn't give — RSC's `'use client'` import-graph parser — isn't useful in a Python framework; the boundary is at the template tag, not the import statement.
- **Speculation Rules API** — Chrome's Speculation Rules API (`<script type="speculationrules">`) enables browser-native prefetching and prerendering of likely navigation targets. More powerful than `<link rel="prefetch">` — the browser actually pre-renders the entire page in a hidden tab. Evaluate generating speculation rules from `live_session` route maps so the browser pre-renders likely next pages automatically.
- **Cross-document View Transitions (Level 2)** — View Transitions API Level 2 supports cross-document transitions (MPA, not just SPA). This means djust's full-HTTP navigations (not just `live_redirect`) can animate smoothly. Evaluate whether djust should inject `@view-transition` CSS and `pagereveal`/`pageswap` event handlers automatically for `live_redirect` targets.
- **Shared Element Transitions** — Chrome's shared element transitions allow specific elements (images, cards, headers) to animate smoothly between pages/states. Combined with View Transitions API, this creates native-app-quality navigation. Evaluate generating `view-transition-name` from `dj-key` attributes so keyed elements animate between renders automatically.
- **WebGPU compute for VDOM diffing** — WebGPU is shipping in all major browsers. Evaluate whether large VDOM tree diffs (1000+ nodes) could benefit from GPU-accelerated parallel comparison. Speculative — the overhead of GPU dispatch may exceed the diff cost for typical tree sizes.
- **Django async views integration** — Django 4.1+ supports `async def` views natively. Evaluate deeper integration: `async def mount()`, `async def handle_event()`, native `await` in event handlers without `start_async` wrapper. Could simplify the async story significantly for Django 5.0+ projects.
- **Trusted Types API** — Chrome enforces Trusted Types to prevent DOM XSS. Evaluate ensuring all djust client-side DOM writes (`innerHTML` in morph, streaming HTML injection) go through Trusted Types policies. This would make djust the first LiveView framework with Trusted Types compliance — a selling point for enterprise/security-conscious teams.
- **Federated LiveView (cross-origin embedding)** — Evaluate a protocol for embedding a LiveView from one Django app inside another app's page, with cross-origin WebSocket communication. Use case: microservices architecture where each team owns a LiveView widget. Related to the WebComponent export idea but more dynamic.

### Phoenix LiveView gap-closing (post-1.0)

Items below close concrete Phoenix LiveView features that djust doesn't have. Ordered by leverage.

- **`djust-native` (mobile, post-1.0)** — Phoenix LiveView Native renders the same LiveView class via SwiftUI / Jetpack Compose / Web. Biggest single Phoenix advantage today; teams building web + mobile from one codebase currently have to choose Phoenix. Concrete plan, ~2-3 month project as a separate `djust-native` package:
  - Same `LiveView` Python class, same WebSocket transport, but native renderer emits SwiftUI/Compose widget commands instead of HTML patches.
  - Reuses the existing wire protocol (mount/event/patch frames). New: a `render_native()` method that emits widget JSON instead of HTML.
  - Templates need a native-equivalent format. Phoenix uses `.heex` for HTML and `.swiftui.heex` for native; djust would use `.html` + `.native.json` (or DSL).
  - Worth a dedicated maintainer or contributor since it's its own platform-team-ish effort. Doesn't block 1.0 of djust core.

- **`used_input?` server-side input-touched tracking (post-1.0)** — Phoenix's `Phoenix.Component.used_input?/2` tracks whether a form input was edited so error messages don't show on un-touched fields. djust doesn't have this; the matrix below at "**`used_input?` (server-side)**" is currently "Not started." Concrete plan, ~1 week:
  - Track per-input dirty state in the form mixin (`python/djust/forms.py` / `mixins/form.py`).
  - Expose `used_input(field_name) -> bool` for templates.
  - Wire automatically into `LiveViewForm` so existing form-validation views opt in for free.

- **OpenTelemetry event taxonomy (post-1.0)** — Phoenix emits standardized `[:phoenix, :live_view, :mount]` Telemetry events that DataDog / New Relic / Honeycomb integrations key off. djust has observability but with djust-specific event shapes, so off-the-shelf APM dashboards don't work. Concrete plan, ~2 weeks:
  - Emit OpenTelemetry spans with conventional names: `djust.live_view.mount`, `djust.live_view.event`, `djust.live_view.render`, `djust.live_view.patch`, `djust.streaming.chunk`.
  - Span attributes follow OTel semantic conventions (`http.route`, `user.id`, `code.namespace`).
  - Subsumes the existing observability log handler; the OTel-aware backends (Honeycomb, DataDog) get rich traces out of the box.

- **`djust.pubsub.broadcast` first-class abstraction (post-1.0)** — djust has Channel groups + `push_to_view` + PostgreSQL NOTIFY but it's not as composable as `Phoenix.PubSub.broadcast(MyApp.PubSub, "topic", msg)`. Concrete plan, ~1 week:
  - Wrap the existing primitives in `djust.pubsub.broadcast(topic: str, payload: dict, *, backend: str = "channels")`.
  - Backends: `channels` (default), `redis`, `pg_notify`. Pluggable.
  - Subscribe via `@subscribe_to("topic")` decorator on `handle_info` methods.
  - The composition gain: handlers fan out via the same primitive regardless of backend; tests substitute in-memory.

### Rust expansion (post-1.0)

Items below expand Rust's footprint beyond the existing template-engine / VDOM / fragment-cache surface, while preserving Django compatibility (no user-code surface change). Smaller / lower-risk Rust polish items live in the v0.10.0 milestone above; items here are bigger surface area or higher risk and want post-1.0 soak.

- **Form validation hybrid (post-1.0)** — Django form validation is all Python; Rust can handle the mechanical layer (type coercion, regex match, length/range bounds) without touching user-defined `clean_X` methods. Concrete plan, ~2 weeks:
  - User-written `clean_email()` / `clean()` Python methods unchanged. Rust runs FIRST for built-in validators (`MinLengthValidator`, `EmailValidator`, `RegexValidator`, `URLValidator`); Python `clean_*` runs on the already-coerced output.
  - `EmailValidator` regex in Rust is ~30× faster than Django's Python-regex equivalent; aggregate matters for big admin forms.
  - First-PR shape: `crates/djust_forms/src/validators.rs`. `LiveViewForm` opt-in via `class Meta: rust_validators = True`.
  - Why post-1.0: every Django form touches it. Needs careful soak.

- **Pre-render cache for static-ish routes (post-1.0)** — Marketing pages (homepage, docs landing) re-render on every WebSocket mount. They almost never change. A Rust process at deploy-time pre-renders initial HTML for top-N routes into a CDN-friendly cache; the WebSocket only sends patches if state diverges. Concrete plan, ~3 weeks:
  - Reuses the existing Rust template engine (already shipped) to bake initial HTML into static files at deploy time.
  - `manage.py djust_prerender` command emits `staticfiles/djust-prerender/<route_hash>.html`. Middleware serves from cache when present.
  - WebSocket subscription pulls from the cache, then takes over for live patches.
  - Win: TTI on marketing pages drops from "WebSocket connect + initial render" to "static HTML + WebSocket upgrade." Real meaningful for SEO / first-paint perception.

- **Rust + WASM client patcher (post-1.0, v1.x or v2.x ambitious bet)** — The biggest single Rust opportunity djust hasn't taken yet: replace the shipped client (`client.min.js.gz`, ~103 KB gz — run `make sizes`) with a Rust-compiled WASM patcher. Wire protocol unchanged — just a different patcher implementation on the client side. ~2-3 month project. Wins:
  - **Bundle size**: ~50% reduction (target ~30-40 KB gzipped).
  - **Apply perf**: VDOM apply in Rust > VDOM apply in JS, especially for large diffs (1000+ node tables).
  - **Code sharing**: client and server share the same VDOM types from `crates/djust_vdom` — eliminates "the JS patcher and Rust differ on edge case X" failure class.
  - Risks: WASM has different lazy-loading semantics; some browsers throttle WASM compile. Need careful soak. Bench target: VDOM apply on 1000-row table change in <2ms.
  - Why post-1.0 (v1.x or v2.x): too risky for the 1.0 stability bar. Subsumes the existing "Rust-side WASM compilation" entry above.

### JS/React ecosystem strategy (post-1.0)

Three ship items + one explicit non-goal. Together they define how djust relates to the JS ecosystem without becoming JS-flavored.

- **`@djust/react` bridge — TanStack Query replacement (post-1.0, biggest external lever)** — Separate package; doesn't touch djust core. Ships a `useDjust(path)` React hook that subscribes to a LiveView's state stream over WebSocket and exposes it as React state. Concrete plan, ~2-3 months for v1:
  - **Server-side**: a "state-mode" WebSocket variant emits JSON state diffs instead of DOM patches. Additive — existing morph mode untouched. Reuses the wire protocol's existing assigns-on-patch shape; only the client interpreter differs.
  - **Client-side**: `@djust/react` npm package with hooks: `useDjust(path)` (subscribe + read state), `useDjustEvent(name)` (send events), `useDjustOptimistic()` (matches React 19 `useOptimistic` shape), `useDjustAction()` (matches `useActionState`).
  - **TypeScript types** generated from view classes (similar to existing `djust_typecheck`); `useDjust<TodoListView>("/todos/")` is fully typed.
  - **Marketing positioning: "TanStack Query, but real-time. And free, because djust does it server-side."** TanStack Query's 5M weekly downloads solve four problems (cache-fetched-data, auto-revalidate, mutate-with-rollback, cross-tab-sync); djust's bridge solves all four BETTER, structurally — server pushes when state changes, no polling, no manual cache invalidation, optimistic updates first-class, cross-tab sync free via shared WebSocket. The 5-line `useDjust()` example beats the 20-line TanStack Query equivalent on every metric.
  - **Why this matters**: React has the largest dev mind-share. djust is invisible to that audience today. The bridge is the lever. Far bigger top-of-funnel than the Django community by itself.
  - **Lives in a separate repo / npm package** (`djust-org/djust-react`); doesn't pollute djust core. Reuses the React-islands hosting infrastructure from the RSC analog item above (compounding value).

- **"djust hooks starter" — reference patterns for `dj-hook` (post-1.0, sharpens existing primitive)** — djust already has the JS-component primitive: `{% colocated_hook %}` + `dj-hook` element bindings. What's missing is curation. Concrete plan, ~2 weeks of focused docs work, no new infrastructure:
  - 10 reference patterns in `docs.djust.org/content/website/guides/`: chart wrapper (Chart.js), autocomplete dropdown, file dropzone with preview, drag/drop reorder, infinite scroll, keyboard shortcut handler, modal manager, copy-to-clipboard, virtualized list, observable scroll position. Each ~50 LoC.
  - Each pattern is plain JS — no React, no build pipeline, no node_modules. Just `dj-hook` + the colocated_hook tag.
  - Closes the gap users hit when they need <16ms response time (animation, drag/drop) or third-party DOM-API libraries.
  - Frames the existing primitive as the canonical answer to "how do I write a custom widget in djust?" so users stop reaching for React/Vue/Stimulus by default.

- **RSC-style islands (cross-reference)** — already captured above as a separate entry. Note: the React bridge above and the islands story compound — same React-hosting infrastructure serves both "embed a React island for animation" (islands) and "drive a React tree from a djust LiveView" (bridge). One implementation, two product narratives.

- **Explicit NON-GOAL: our own React component library** — djust will NOT ship `@djust/components-react` competing with shadcn/ui, Radix, MUI, Chakra, Mantine, NextUI. Reasons:
  - Saturated market. Each competitor has years of polish, design-system consistency, accessibility audits, dark-mode/RTL/i18n support.
  - Wrong shape. djust's value is "Python framework + reactivity"; React component libraries are a 5-year, 10-person-company effort with zero defensible moat.
  - Better strategy: make existing React libraries embeddable via the islands story. djust serves the data; React serves the components. Drop in shadcn/ui, drop in Recharts, drop in TanStack Table — all work because of the bridge + islands infrastructure.
  - The existing `djust-components` package ships *server-rendered* components — that's the right shape for djust core. React component libraries belong in the React ecosystem.

### Moonshots — post-1.0 candidates

Bare technical sketches. Each item lists what it does and which files/crates it touches; sequencing, effort estimates, and competitive framing are tracked privately.

- **M1. Time-travel-driven test generation.** Export the time-travel ring buffer as a runnable pytest file with state-shape assertions. Touches: `python/djust/time_travel.py`, `python/djust/testing.py`, new `python/djust/management/commands/djust_gentest.py`.
- **M2. Production time-travel debugging.** Field-level redaction (`@redact` decorator) + safe encrypted export + admin import-into-sandbox tool, on top of the existing dev-only ring buffer. Touches: `python/djust/time_travel.py`, new `python/djust/admin/replay.py`.
- **M3. Native CRDT primitives `assign_crdt()`.** Conflict-free real-time collaborative state, server-side fan-out + client-side ops applier. Touches: new crate `crates/djust_crdt/` (port Automerge or Yrs), new `python/djust/mixins/crdt.py`, new `python/djust/static/djust/src/30-crdt-applier.js`.
- **M4. AI-native components `{% chat %}` / `{% rag_search %}` / `{% agent_workflow %}`.** Template tags wiring up streaming LLM, tool dispatch, conversation state, retry, error UI. Touches: new `python/djust/contrib/ai/templatetags/ai.py`, new optional `djust-ai` extras package + provider plugins.
- **M5. Declarative real-time queryset subscriptions `subscribe(queryset)`.** ORM dependency-tracking + filter-aware fan-out + coalescing on top of the shipped `@notify_on_save` LISTEN/NOTIFY bridge. Touches: `python/djust/db.py`, new `python/djust/mixins/realtime_query.py`, Rust dataflow integration with v0.10 auto-memoization.
- **M6. Schema-first scaffolding.** `djust generate <Model>` emits model + LiveView (CRUD) + template + form + admin + REST + GraphQL + OpenAPI + tests. Every output respects existing canon (CSP-strict, CSRF, ARIA).
- **M7. Live state migration across versions.** Extend HVR (currently dev-only) to PROD via `__migrate_state__` classmethod that maps v1 state shape → v2 shape; WebSocket stays connected through the deploy.
- **M8. Generative UI from natural language.** `djust generate "<description>"` calls a configurable LLM with introspected schema + auth context, emits LiveView + template + queries + tests. Depends on M4 + M6.
- **M9. Built-in observability dashboard.** Self-hosted dashboard at `/admin/djust/observability/`: active sessions, P50/P95/P99 per handler, error rates, time-travel buffer occupancy, slow-query/N+1. Builds on v0.10 OTel taxonomy.
- **M10. Edge runtime target.** `djust deploy edge --provider cloudflare`. Compiles djust runtime to Pyodide/RustPython on Cloudflare Workers / Deno Deploy. Subsumes the existing "Rust-side WASM compilation" entry. Feasibility prototype required before committing.
- **M11. Component marketplace ("djust hub") with state-aware live previews.** Browse community-built `LiveComponent`s; click "preview" → component runs in a sandbox iframe with real interactive state (not screenshots).

(Sequencing, effort estimates, competitive framing, and the strategic-bets analysis are tracked in a private strategy doc.)

---

### Phoenix LiveView gaps that are NOT closable

Documented for honesty — these are architectural impossibilities given Python, not roadmap items:

- **BEAM/GenServer crash isolation** — Phoenix LiveViews are supervised processes; a crash restarts cleanly without affecting siblings. Python uses async tasks. Mitigation is best-effort try/except wrappers (already in djust); no equivalent to "the supervisor restarts your view."
- **Distribution** — Phoenix can run LiveViews on different BEAM nodes via Erlang Distribution; clients don't know. djust's cross-process story is Channel-layer Redis fan-out, which works but is nowhere near `:rpc.call` ergonomics.
- **Hot code upgrade in production** — Phoenix can swap GenServer modules at runtime, preserving in-flight state across deploys. djust HVR is dev-only and view-class-only; production deploys spin up new workers. Probably not closable in any practical Python way.
| ~~**Lock (prevent double-fire)**~~ | ~~**Event ack protocol**~~ | — | ✅ **Shipped** — `dj-lock` (event-binding.js, response-handler.js) | **v0.4.0** |
| ~~**Auto-recover (custom)**~~ | ~~**`phx-auto-recover`**~~ | — | ✅ **Shipped** — `dj-auto-recover` reconnect handler (event-binding.js:1414, websocket.js:126,358,421) | **v0.4.0** |
| ~~**Cloak (FOUC prevention)**~~ | — | ~~**`v-cloak` (Vue)**~~ | ✅ **Shipped** — `dj-cloak` (websocket.js + namespace.js) | **v0.4.0** |
| ~~**`on_mount` hooks**~~ | ~~**`on_mount/1`**~~ | — | ✅ **Shipped** — `python/djust/hooks.py` + `live_view.py` | **v0.4.0** |
| ~~**Flash messages**~~ | ~~**`put_flash/3`**~~ | ~~**Toast libraries**~~ | ✅ **Shipped** — `FlashMixin` + `static/djust/src/23-flash.js` | **v0.4.0** |
| ~~Latency simulator~~ | Built-in | — | ✅ **Done** | v0.4.0 |
| ~~Keyboard shortcuts~~ | — | ~~`react-hotkeys-hook`~~ | ✅ **Done** | v0.4.0 |
| ~~Copy to clipboard~~ | — | ~~`navigator.clipboard`~~ | ✅ **Shipped** — `dj-copy` (event-binding.js) | **v0.4.0** |
| ~~**JS Commands from hooks**~~ | ~~**Programmable JS API**~~ | — | ✅ **Shipped** — `static/djust/src/26-js-commands.js` (fluent chain API) + `python/djust/js.py` Python builder | **v0.4.1** |
| ~~**Scoped JS selectors**~~ | ~~**`to: {:closest}`**~~ | — | ✅ **Shipped** — `python/djust/js.py` + client.js (closest/scoped selector support) | **v0.4.1** |
| ~~**`page_loading` on push**~~ | ~~**`page_loading: true`**~~ | — | ✅ **Shipped** — `static/djust/src/24-page-loading.js` | **v0.4.1** |
| ~~`assign_async` / `AsyncResult`~~ | ~~`assign_async/3`~~ | ~~`<Suspense>`~~ | ✅ **Shipped** — `python/djust/async_result.py` + `mixins/async_work.py:121` + `components/suspense.py` | **v0.5.0** |
| ~~**`handle_async` callback**~~ | ~~**`handle_async/3`**~~ | — | ✅ **Shipped** — `LiveView.handle_async_result(name, result, error)` (live_view.py:236) dispatched from `websocket.py:819,869` | **v0.5.0** |
| ~~Component `update` callback~~ | ~~`update/2`~~ | ~~`getDerivedStateFromProps`~~ | ✅ **Shipped** — `Component.update(**kwargs)` (components/base.py:206) | v0.5.0 |
| View Transitions API | — | View Transitions | **Not started** *(no `startViewTransition` / `viewTransition` references in JS modules)* | v0.5.0 |
| ~~Nested components~~ | ~~`LiveComponent`~~ | ~~Component tree~~ | ✅ **Shipped** — `LiveComponent` class (components/base.py) + registry | v0.5.0 |
| ~~Targeted events (`@myself`)~~ | ~~`phx-target`~~ | — | ✅ **Shipped** — `dj-target` attribute (event-binding.js:527,668,886; schema.py:141) for scoped updates | v0.5.0 |
| ~~Named slots~~ | ~~`slot/3` macro~~ | ~~`children` / slots~~ | ✅ **Shipped** — function components with declarative `Assign` slot attrs (`components/function_component.py` + `assigns.py`) | v0.5.0 |
| ~~Direct-to-S3 uploads~~ | ~~`presign_upload`~~ | — | ✅ **Shipped** — `python/djust/contrib/uploads/s3_presigned.py` + `s3_events.py` (v0.5.7 — closes #820) | v0.5.0 |
| ~~Stream limits + viewport~~ ✅ | ~~`:limit`, viewport events~~ | ~~Virtualization~~ | ~~Not started~~ **Shipped** | v0.5.0 |
| ~~**Viewport top/bottom (streams)**~~ ✅ | ~~**`phx-viewport-top/bottom`**~~ | — | ~~**Not started**~~ **Shipped** | **v0.5.0** |
| ~~`handle_info`~~ | ~~`handle_info/2`~~ | — | ✅ **Shipped** — `handle_info` (mixins/activity.py + mixins/notifications.py + websocket.py dispatch) | v0.5.0 |
| ~~Template fragments~~ | ~~HEEx static tracking~~ | — | ✅ **Shipped** — Rust-side static-subtree fingerprinting (`crates/djust_live` `clear_fragment_cache` + `build_fragment_text_map`) | v0.5.0 |
| **`used_input?` (server-side)** | **`used_input?/2`** | — | **Not started** *(no `used_input` / `_used_inputs` references in tree)* | **v0.5.0** |
| ~~**Declarative assigns**~~ | ~~**`attr/3`, `slot/3`**~~ | ~~**PropTypes/TS**~~ | ✅ **Shipped** — `components/assigns.py` `Assign` class (type-checked attrs + defaults + validation) used by `function_component.py` | **v0.5.0** |
| ~~**Function components**~~ | ~~**`Phoenix.Component`**~~ | ~~**Function components**~~ | ✅ **Shipped** — `python/djust/components/function_component.py` (`@component` decorator + `{% call %}` tag) | **v0.5.0** |
| Selective re-rendering | Per-component diff | Reconciliation | ✅ **Shipped** — VDOM partial render path (`crates/djust_templates` `render_nodes_partial`) re-renders only nodes whose deps intersect changed keys | v0.5.0 |
| Attribute spread (`@rest`) | `{@rest}` | `...props` | **Not started** *(no `rest_attrs` / `attr_spread` references in components/)* | v0.5.0 |
| ~~**Ignore attributes (client-owned)**~~ ✅ | `JS.ignore_attributes` | — | **Shipped v0.5.0** | v0.5.0 |
| ~~**Colocated JS hooks + namespacing**~~ ✅ | `ColocatedHook` | — | **Shipped v0.5.0** | v0.5.0 |
| ~~**`UploadWriter` (stream upload)**~~ | ~~**`UploadWriter`**~~ | — | ✅ **Shipped in v0.5.0** | v0.5.0 |
| ~~**Keyed for-loop change tracking**~~ | ~~**Auto in comprehensions**~~ | — | ✅ **Shipped** — `crates/djust_vdom/src/parser.rs` per-item change detection in `{% for %}` loops (via `dj-key`) | **v0.5.0** |
| ~~**`self.defer()` (post-render)**~~ | ~~**`send(self(), ...)`**~~ | ~~`useEffect` (post-render)~~ | ✅ **Shipped (v0.8.5)** — `python/djust/mixins/async_work.py` `defer()` + `_drain_deferred()` + `LiveViewConsumer._flush_deferred()` (10 post-render-flush sites in `websocket.py`) — Phoenix-parity post-render callback scheduling | **v0.5.0** |
| **Testing utilities** | **`LiveViewTest`** | **Testing Library** | **Basic** (`LiveViewTestClient`) | **v0.5.1** |
| **Error overlay (dev)** | Error page | **Next.js overlay** | ✅ Shipped (v0.5.1) | v0.5.1 |
| Computed/derived state | — | `useMemo` | ✅ Shipped (v0.5.1) | v0.5.1 |
| Lazy component loading | — | `React.lazy()` | ✅ Shipped (LiveView-level, PR #54) | v0.5.1 |
| Component context sharing | — | `useContext` | ✅ Shipped (v0.5.1) | v0.5.1 |
| Trigger form action | `phx-trigger-action` | — | ✅ Shipped (v0.5.1) | v0.5.1 |
| Nested forms | `inputs_for/4` | Formik nested | ✅ Shipped (v0.5.1) | v0.5.1 |
| Scoped loading states | `phx-loading` | Suspense per-query | ✅ Shipped (v0.5.1) | v0.5.1 |
| Error boundaries | — | `<ErrorBoundary>` | ✅ Shipped (PR #773) | v0.5.1 |
| **Native `<dialog>`** | — | — | ✅ Shipped (v0.5.1) | v0.5.1 |
| **Stable component IDs** | — | **`useId`** | ✅ Shipped (v0.5.1) | v0.5.1 |
| **Form status awareness** | — | **`useFormStatus`** | **Partial** — `@action` decorator (decorators.py:233) provides `_action_state[name] = {pending, error, result}` for mutation handlers; `useFormStatus`-style template-level read of "any in-flight action on this form" not specifically wired | **v0.8.0** |
| **Dirty tracking** | — | — | ✅ Shipped (v0.5.1) | v0.5.1 |
| ~~Animations / transitions~~ | ~~`JS.transition`~~ | ~~`<AnimatePresence>`~~ | ✅ **Shipped** — `dj-transition` attribute (parsing + transitionend + fallback timer) | v0.6.0 |
| ~~Transition groups (lists)~~ | — | ~~`<TransitionGroup>`~~ | ✅ **Shipped** — `dj-transition-group` (FLIP-style list transitions) | v0.6.0 |
| ~~Exit animations~~ | ~~`phx-remove`~~ | ~~`<AnimatePresence>`~~ | ✅ **Shipped** — `dj-remove` (`static/djust/src/42-dj-remove.js` + `12-vdom-patch.js` integration) | v0.6.0 |
| ~~Streaming initial render~~ ✅ | — | `renderToPipeableStream` | ✅ Shipped v0.6.1 (Phase 1); lazy-child Phase 2 v0.6.2 | **v0.6.1** |
| ~~Time-travel debugging~~ ✅ | — | Redux DevTools | ✅ Shipped v0.6.1 | **v0.6.1** |
| ~~Sticky LiveViews~~ ✅ | `sticky: true` | — | Shipped v0.6.0 | v0.6.0 |
| ~~DOM mutation events~~ | — | ~~MutationObserver~~ | ✅ **Shipped** — `dj-mutation` (`static/djust/src/37-dj-mutation.js`) + observer drain follow-ups #879/#880/#881/#882 | v0.6.0 |
| ~~Sticky scroll~~ | — | ~~Chat/log UX~~ | ✅ **Shipped** — `dj-sticky-scroll` (`static/djust/src/38-dj-sticky-scroll.js`) | v0.6.0 |
| ~~CSP nonce~~ | ~~Built-in~~ | — | ✅ **Shipped** — `python/djust/utils.py` `get_csp_nonce` (django-csp integration; nonce attribute on injected scripts — see #655) | v0.6.0 |
| ~~Viewport events~~ | — | ~~`IntersectionObserver`~~ | ✅ **Shipped** — `dj-viewport-top/bottom` (`30-infinite-scroll.js`) + lazy hydration (`13-lazy-hydration.js`) | v0.6.0 |
| Multi-tab sync | — | BroadcastChannel | **Not started** *(no `BroadcastChannel` / `multi_tab` references in tree)* | v0.6.0 |
| Offline mutation queue | — | Service Worker | **Not started** *(`pwa/service_worker.py` ships SW registration but no offline-mutation-queue replay pattern)* | v0.6.0 |
| Element resize events | — | ResizeObserver | **Partial** — `ResizeObserver` is used internally by `29-virtual-list.js` for variable-row-height tracking; a public `dj-resize` user-facing event-binding is not exposed | v0.6.0 |
| State undo/redo | — | `use-undo` | **Not started** *(no `UndoMixin` / undo-redo ring-buffer pattern in tree)* | v0.6.0 |
| Connection multiplexing | Channel multiplexer | — | **Not started** *(verified: no `multiplex` / `MultiplexedSocket` references in tree)* | v0.6.0 |
| ~~**CSS `@starting-style`**~~ ✅ | — | Framer Motion | ~~**Not started**~~ **Documented v0.6.0 (PR #973)** — browser-native enter animations work unmodified with djust's VDOM insert path; docs/website/guides/declarative-ux-attrs.md has a comparison section vs `dj-transition`. | **v0.6.0** |
| ~~**Hot View Replacement**~~ ✅ | Code reloading | Fast Refresh | ~~**Not started**~~ **✅ Shipped v0.6.1** — state-preserving `__class__` swap + VDOM re-render on .py save; see `docs/website/guides/hot-view-replacement.md`. | **v0.6.1** |
| Stale-while-revalidate | — | SWR / React Query | **Partial** — service-worker uses SWR cache strategy (`pwa/service_worker.py`); LiveView-level stale-while-revalidate (`assign_async`-style with cached-then-fresh) not specifically implemented | v0.7.0 |
| `live_session` enhancements | `live_session/3` | — | Basic done | v0.7.0 |
| ~~Push navigate (SPA nav)~~ | ~~`push_navigate`~~ | — | ✅ **Shipped** — `live_view.py` + `routing.py` (`live_redirect` / `push_navigate` SPA nav with `live_session`) | v0.7.0 |
| Portal rendering | **`<.portal>`** (1.1) | `createPortal` | **Not started** *(no `dj-portal` / `live_portal` references in tree)* | v0.7.0 |
| ~~Back/forward restoration~~ | ~~`push_patch` state~~ | ~~Loader cache~~ | ✅ **Shipped** — `static/djust/src/18-navigation.js` (history.pushState + popstate with state-snapshot lookup, line 135,189-202) | v0.7.0 |
| Server-only components | — | Server Components | **Not started** *(no `ServerComponent` / `@server_component` references in tree)* | v0.7.0 |
| Islands of interactivity | — | Astro islands | Not started (deferred from v0.7.0 retro) | v0.7.1 |
| ~~AI streaming primitives~~ | — | — | ✅ **Shipped** — `python/djust/streaming.py` `StreamingMixin` (token-by-token DOM updates via `stream_to(...)`) | v0.7.0 |
| ~~Server functions (RPC)~~ | — | ~~Server Actions~~ | ✅ **Shipped** — `@server_function` decorator (`python/djust/decorators.py:401`) | v0.7.0 |
| ~~Django admin LiveView widgets~~ | — | — | ✅ Shipped (v0.7.0) | v0.7.0 |
| ~~Prefetch on hover/intent~~ | — | ~~Remix prefetch~~ | ✅ **Shipped** — `static/djust/src/22-prefetch.js` + `dj-prefetch` template tag | v0.7.0 |
| ~~**Keep-Alive / Activity**~~ | — | ~~**`<Activity>`** (19.2)~~ | ✅ **Shipped** — `static/djust/src/49-activity.js` + `templatetags/live_tags.py` `{% dj_activity %}` (server-canonical visibility) | **v0.7.0** |
| ~~**Document metadata**~~ | ~~`live_title`~~ | ~~**Native** (React 19)~~ | ✅ **Done** | v0.4.0 |
| **Type-safe template validation** | — | TypeScript | ✅ Shipped (v0.5.1) | v0.5.1 |
| ~~**Streaming markdown renderer**~~ | — | — | ✅ **Shipped (v0.7.0)** | **v0.7.0** |
| ~~**DB change notifications**~~ ✅ | ~~**PubSub + Ecto**~~ | — | **Shipped** | **v0.5.0** |
| ~~**Virtual/windowed lists**~~ ✅ | — | ~~**`react-window`**~~ | ~~**Not started**~~ **Shipped** | **v0.5.0** |
| **Multi-step wizard** | — | **`react-hook-form`** | ✅ **Shipped (PR #632)** | **v0.5.1** |
| ~~**Paste event handling**~~ | — | ~~**`onPaste`**~~ | ✅ **Shipped** — `dj-paste` (event-binding.js:760 `pasteHandler` + uploads.js:750 clipboard upload pipeline) | **v0.4.1** |
| ~~**Standalone `{% live_input %}` template tag**~~ | — | — | ✅ **Shipped (#650, PR #668)** | v0.4.1 |
| ~~**WebSocket Origin validation (CSWSH fix)**~~ | ~~`check_origin/2`~~ | — | ✅ **Shipped (#653, PR #658)** | v0.4.1 |
| ~~**Gate `timing`/`performance` on DEBUG**~~ | — | — | ✅ **Shipped (#654, PR #663)** | v0.4.1 |
| ~~**Nonce-based CSP support**~~ | — | ~~React nonce~~ | ✅ **Shipped (#655, PR #664)** | v0.4.1 |
| ~~**`djust_audit` declarative permissions (`--permissions`)**~~ | — | — | ✅ **Shipped (#657, PR #665)** | v0.4.1 |
| ~~**`djust_audit` ASGI stack + config static checks**~~ | — | — | ✅ **Shipped (#659, PR #666)** | v0.4.1 |
| ~~**`djust_audit` AST-based anti-pattern scanner**~~ | — | — | ✅ **Shipped (#660, PR #670)** | v0.4.1 |
| ~~**`djust_audit --live` runtime header probe**~~ | — | — | ✅ **Shipped (#661, PR #667)** | v0.4.1 |
| ~~**Scroll into view**~~ | — | ~~**`scrollIntoView`**~~ | ✅ **Shipped** — `dj-scroll-into-view` (Quick Wins #14a) | **v0.4.0** |
| ~~**WS compression**~~ | ~~**Built-in (Cowboy)**~~ | — | ✅ **Shipped** — `config.py:65` `websocket_compression: True` default + `mixins/post_processing.py:245` propagation (`window.DJUST_WS_COMPRESSION` + ASGI server permessage-deflate) | **v0.6.0** |
| ~~**Runtime layout switching**~~ ✅ | Runtime layouts (1.1) | — | **Shipped v0.6.0** | **v0.6.0** |
| **i18n live switching** | — | — | **Not started** *(no `set_language` / `live_translation` references in tree)* | **v0.7.0** |

---

## Contributing

Want to help? See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines.

High-impact areas for contributions:

#### Quick Wins (< 1 day, great first contributions)
1. ~~**`dj-value-*` static params**~~ ✅
2. ~~**`_target` param in change events**~~ ✅
3. ~~**`dj-disable-with`**~~ ✅
4. ~~**Connection state CSS classes**~~ ✅
5. ~~**`dj-copy`**~~ ✅
6. ~~**`dj-cloak`**~~ ✅
7. ~~**`live_title`**~~ ✅
8. ~~**`dj-click-away`**~~ ✅
9. ~~**`dj-lock`**~~ ✅
10. ~~**`dj-page-loading`**~~ ✅
11. ~~**Native `<dialog>` integration**~~ ✅ **Shipped in v0.5.1** — `dj-dialog="open|close"` with MutationObserver sync.
12. ~~**`dj-no-submit`**~~ ✅ Shipped — `static/djust/src/34-form-polish.js` (Enter-key swallow with mode parsing)
13. ~~**`page_loading` on `dj.push`**~~ ✅ Shipped — `static/djust/src/24-page-loading.js` (loading bar during heavy events)
14. ~~**`dj-scroll-into-view`**~~ ✅

#### Medium Effort (1-3 days)
14. ~~**`self.defer(callback)`**~~ ✅ **Shipped (v0.8.5)** — `mixins/async_work.py` `defer()` + `_drain_deferred()` (Phoenix-parity post-render scheduling)
15. ~~**`dj-shortcut`**~~ ✅
15. ~~**`dj-debounce`/`dj-throttle` HTML attributes**~~ ✅
16. ~~**`on_mount` hooks**~~ ✅ Shipped — `python/djust/hooks.py` + `live_view.py` integration
17. ~~**Flash messages**~~ ✅ Shipped — `FlashMixin` (live_view.py:41,142) + `static/djust/src/23-flash.js` auto-dismiss
18. ~~**`handle_params` callback**~~ ✅ Shipped — `LiveView.handle_params(params, uri)` (live_view.pyi:60, schema-tracked)
19. ~~**`dj-mounted`**~~ ✅
20. ~~**`dj-sticky-scroll`**~~ ✅ Shipped — `static/djust/src/38-dj-sticky-scroll.js` (auto-scroll chat/log containers)
21. ~~**`dj-lazy` viewport loading**~~ ✅ **Shipped (PR #54)** — lazy LiveView hydration (viewport/click/hover/idle) in `13-lazy-hydration.js`
22. **Multi-tab sync** — BroadcastChannel API integration, ~60 lines JS *(genuinely pending — no `BroadcastChannel` / `multi_tab` references in tree)*
23. **View Transitions API** — Animated page transitions, ~60 lines JS *(genuinely pending — no `startViewTransition` / `viewTransition` references in JS modules)*
24a. ~~**`dj-paste`**~~ ✅ Shipped — `static/djust/src/09-event-binding.js:760` (`pasteHandler`) + `15-uploads.js:750` (clipboard upload pipeline)
24. ~~**`dj-viewport-top`/`dj-viewport-bottom`**~~ ✅ Shipped in v0.5.0 — Bidirectional infinite scroll (`30-infinite-scroll.js` + stream `limit` kwarg)
25. **`used_input?` (server-side feedback)** — Server-side field touched tracking, ~40 lines Python + ~10 lines JS *(genuinely pending — no `used_input` / `_used_inputs` references in tree)*
26. **Programmable JS Commands from hooks** — Expose DJ command API to dj-hook callbacks *(JS Commands core shipped via `26-js-commands.js`; "expose to hook callbacks" surface unverified — leave open until specifically audited)*
27. ~~**Stable component IDs**~~ ✅ Shipped (v0.5.1) — see Phoenix LiveView Parity Tracker row "Stable component IDs"
28. ~~**Dirty tracking**~~ ✅ Shipped (v0.5.1) — see Phoenix LiveView Parity Tracker row "Dirty tracking"
29. ~~**`dj-ignore-attrs`**~~ ✅ Shipped — `static/djust/src/31-ignore-attrs.js` + `12-vdom-patch.js` integration

#### Major Features
30. ~~**JS Commands**~~ ✅ Shipped — `static/djust/src/26-js-commands.js` (fluent chain API: `dj.push`, `dj.show`, `dj.hide`, `dj.add_class`, etc.) + `27-exec-listener.js` + `python/djust/js.py` Python builder
30. ~~**VDOM structural patching** (#559)~~ ✅ Fixed in PR #563
31. ~~**Function components**~~ ✅ Shipped — `python/djust/components/function_component.py` (`@component` decorator + `{% call %}` tag) + `components/rust_handlers.py` Rust engine integration
32. ~~**`assign_async`/`AsyncResult`**~~ ✅ Shipped — `python/djust/async_result.py` (`AsyncResult` class) + `mixins/async_work.py:121` (`assign_async()` method)
33. ~~**`handle_async` callback**~~ ✅ Shipped — `LiveView.handle_async_result(name, result, error)` (live_view.py:236) dispatched from `websocket.py:819,869` on success+error paths
34. ~~**Declarative component assigns**~~ ✅ Shipped — `components/assigns.py` (`Assign` class with type-checked attrs/defaults/validation) used by `function_component.py`
35. ~~**LiveView testing utilities**~~ ✅ **Shipped in v0.5.1** — 7 methods + 21 tests; see guide at `docs/website/guides/testing.md`.
36. ~~**Error overlay (dev mode)**~~ ✅ **Shipped in v0.5.1** — `36-error-overlay.js` dev panel + `docs/website/guides/error-overlay.md` guide + 10 JSDOM tests.
37. ~~**Template fragments**~~ ✅ Shipped — `crates/djust_live/src/lib.rs` `clear_fragment_cache` + `build_fragment_text_map` (Rust-side static subtree fingerprinting)
38. **Connection multiplexing** — Share one WS across multiple LiveViews, ~200 lines JS + Python *(genuinely pending — no `multiplex` / `MultiplexedSocket` references in tree)*
39. ~~**Rust template engine parity**~~ ✅ — Closed in v0.5.0: getattr fallback, attr-context escape, assign-tag handler
40. ~~**AI streaming primitives**~~ ✅ Shipped — `python/djust/streaming.py` `StreamingMixin` (token-by-token DOM updates via `stream_to(...)`, ~16ms throttle, LLM-friendly async iteration pattern)
41. **Streaming initial render** — Chunked HTTP response with progressive content loading
42. ~~**Django admin LiveView widgets**~~ ✅ **Shipped in v0.7.0** — `change_form_widgets`/`change_list_widgets` slots + `@admin_action_with_progress` + `BulkActionProgressWidget` + A072/A073 checks. See `docs/website/guides/admin-widgets.md`.
43. ~~**Hot View Replacement**~~ ✅ Shipped (v0.6.1) — see Phoenix LiveView Parity Tracker; state-preserving `__class__` swap + VDOM re-render on .py save; `docs/website/guides/hot-view-replacement.md`
44. ~~**Server Actions (`@action`)**~~ ✅ Shipped (v0.8.0) — `python/djust/decorators.py:233` (`@action` with auto-tracked `_action_state[name] = {pending, error, result}`)
45. ~~**Keyed for-loop change tracking**~~ ✅ Shipped — `crates/djust_vdom/src/parser.rs` (per-item change detection in `{% for %}` loops via `dj-key`)
46. ~~**Type-safe template validation**~~ ✅ **Shipped in v0.5.1** — `manage.py djust_typecheck` static analysis + `docs/website/guides/typecheck.md` guide + 14 tests.
47. ~~**Streaming markdown renderer**~~ ✅ **Shipped in v0.7.0** — `{% djust_markdown %}` + `djust.render_markdown` backed by pulldown-cmark 0.12, raw-HTML escaping enforced in the event-filter layer, `javascript:` URLs neutralised, provisional-line splitter for flicker-free streaming. See `docs/website/guides/streaming-markdown.md`.
48. ~~**Keep-Alive / `dj-activity`**~~ ✅ Shipped (v0.7.0) — `static/djust/src/49-activity.js` + `templatetags/live_tags.py` `{% dj_activity %}` (server-canonical visibility tracking; React 19.2 `<Activity>` parity)
49. ~~**Database change notifications**~~ ✅ Shipped in v0.5.0 — PostgreSQL LISTEN/NOTIFY → LiveView push (`@notify_on_save`, `self.listen`, `handle_info`). See `docs/website/guides/database-notifications.md`.
50. ~~**Virtual/windowed lists**~~ ✅ Shipped in v0.5.0 — DOM virtualization for large lists (`29-virtual-list.js`, fixed-height v0.5.0; variable-height v0.5.1)
51. ~~**Multi-step wizard (`WizardMixin`)**~~ ✅ **Shipped (PR #632)** — per-step validation, URL sync, progress (`python/djust/wizard.py`)
52. **i18n live language switching** — Switch locale without page reload, ~60 lines Python *(genuinely pending — no `set_language` / `live_translation` references in tree)*

#### Always Welcome
45. **Starter templates** — Build example apps that showcase djust patterns
46. **Documentation** — Improve guides, fix gaps, add cookbook recipes
47. **Test coverage** — Edge cases in VDOM diffing, WebSocket reconnection, state backends

Open an issue or discussion to propose features or ask questions.
