---
title: "Scaling djust"
slug: scaling
section: guides
order: 13.4
level: advanced
description: "Decide how to scale a djust app: cut the cost per frame, use more cores in one process, bound memory, or run several processes or pods with Redis. Covers the settings multi-pod deployments need, failover and rolling deploys, measured capacity and a troubleshooting checklist."
---

# Scaling djust

By default one djust process does its LiveView work on about **one CPU core**. There are four ways past that, and they combine:

1. **Do less work per frame.** Often the cheapest gain.
2. **Use more cores in one process.** Free-threaded CPython plus djust's opt-in settings. In-process state such as game rooms keeps working.
3. **Bound memory**, so a process that holds more clients stays up.
4. **Run more processes or pods.** Redis carries messages, presence and sessions between them.

This guide is organised by decision. The in-depth reference for one process is [Scaling a djust Process Across Cores](scaling-across-cores.md); this guide links into it rather than repeating it.

Every number below comes from a specific app on specific hardware, and each one is given with its conditions. Treat them as the shape to expect, not as a promise for your app. Measure your own before sizing anything (see [Measuring your own](#measuring-your-own)).

## Start from the symptom

| Symptom | Usual cause | Go to |
|---|---|---|
| One core at 100 %, the others idle | the shared sync thread, the GIL or the event loop | [One process across cores](#one-process-across-cores) |
| High CPU per frame even with few clients | too much rendered or diffed per frame | [Cost per frame](#before-adding-cores-cost-per-frame) |
| High latency, low CPU | distance to users, database or other I/O waits | [Latency that is not CPU](#latency-that-is-not-cpu) |
| RSS climbs and never falls | state TTL, per-thread heaps, garbage collection, the allocator | [Memory](#memory) |
| You need more than one host, or high availability | more processes or pods | [More than one process or pod](#more-than-one-process-or-pod), [Failover and deploys](#failover-and-deploys) |

## Before adding cores: cost per frame

### Measure CPU per delivered frame

The number that predicts capacity is **server CPU time per frame delivered to a client**. To measure it:

- read the process's CPU time (`ps -o cputime= -p <pid>`, or the cgroup's `cpu.stat` in a container) at the start and end of a fixed window of steady load;
- divide by the frames your clients received in that window;
- compare variants A/B with a fresh server process per run, interleave the runs, and do at least three of each. On a shared machine, record the load average with every run.

Be careful with profilers:

- **Deterministic profilers** (cProfile, yappi) over-attribute time to code made of many tiny calls. In one investigation yappi put most of the WebSocket dispatch time in state snapshots and fingerprints, while a stack sampler put about 5 % on fingerprinting.
- **py-spy** needs root on macOS and has no `--native` mode there. Without it, threads waiting for the GIL are sampled in the frame they wait in, so waiting shows up as work. One py-spy run put about 14 % on WebSocket compression and 7 % on a per-event import; A/B timing of both found no measurable CPU change. On Linux, `py-spy dump` and `top -H -p <pid>` show per-thread CPU.
- **On free-threaded 3.14t,** walking another thread's frames through `sys._current_frames()` can crash the interpreter. Sample the main thread with a `SIGALRM` handler instead.

### Render less

- **Large repetitive grids** (game boards, heat maps): render one data attribute that carries the state, and draw it on the client with a [`dj-hook`](hooks.md) on a `<canvas>`. In a multiplayer game this took the server's CPU per frame from 8.16 ms to 3.45–3.59 ms, and a steady frame became one attribute patch of about 140 bytes. Conditions: a shared dev machine (12-core Apple Silicon), CPython 3.12, djust 1.2.1, 16 clients, three interleaved runs per variant. The work moves to the browser: the client now paints the board.
- **Collapsed UI** (closed panels, hidden tabs): don't render its contents until it opens.

### The loop render cache

On djust 1.3 you don't need to tune it. A view whose `{% for %}` render cache hits less than 20 % of the time over 8 renders turns the cache off for that view instance (#3167). On a high-churn loop the cache had cost about 20 % at p50 and 32 % at p95 of render time in 1.2.1 (#3071). `DJUST_CONFIG["loop_render_cache_enabled"]` still turns it off globally.

### Latency that is not CPU

If p95 latency is high while the process is far from a full core, the time is going elsewhere:

- **Distance.** Measure TCP connect time from where your users are. One app moved from a host with a best TCP connect of 115 ms (typically 160–270 ms) to one at 40 ms (typically 100–125 ms) from the same client.
- **Database and I/O.** A slow query in a handler holds up every session that shares its thread. See [Database Connection Pooling](deployment.md#database-connection-pooling) and the worker pool below.

## One process across cores

### Standard CPython (3.12, 3.13)

Expect about one core per process, whatever the host has. What helps:

- **Scoped push** helps most. Set `self.push_scope` and call `push_to_view(..., scope=room)` so a room's broadcast wakes only that room. Without it, one profile found 57,120 server pushes for 3,727 real renders. See [Scoped Push](../advanced/server-push.md#scoped-push-one-room-not-every-room).
- **The GIL-releasing render** is automatic. It gave about 15 % more frames on 3.12.
- **The worker pool** (`DJUST_CONFIG["worker_threads"]`) helps when handlers wait on I/O. For a CPU-bound app on 3.12 it measured no gain.
- **`djust.layers.InMemoryChannelLayer`**, for one process only. It avoids Channels' per-message expiry sweep.

When one process is not enough, use free-threaded Python (next section) or [more processes](#more-than-one-process-or-pod).

### Free-threaded CPython (3.14t)

The full recipe, with each setting explained, is in [The recipe](scaling-across-cores.md#the-recipe). In short: `DJUST_CONFIG["worker_threads"]`, scoped push, `djust.layers.InMemoryChannelLayer` and `djust.worker_pool.PooledHTTP`. Points that matter in production:

- **Keep the GIL off.** An extension without free-threading support re-enables it and only prints a warning. Check at build time, by importing everything your server loads (including lazily imported URLconfs) with `python -W error::RuntimeWarning`. At startup, refuse to run if `sys._is_gil_enabled()` is true.
- **Dependencies.** Some packages have no `cp314t` wheel and build from source, such as autobahn (the multiplayer game's image builds it with `AUTOBAHN_USE_NVX=0`) and cbor2 on macOS x86_64.
- **Size the pool explicitly in containers.** `worker_threads = True` uses the CPUs the process may run on, which in a container with a CPU *limit* is usually the node's core count. Set an integer: the CPU limit minus about one core per event loop. The multiplayer game uses 5 threads under a 6-CPU limit with one loop, and 6 under 8 CPUs with two loops.
- **App code must be thread-safe.** Module-level state that handlers change needs a `threading.Lock`; each pool thread holds its own database connection; sessions pinned to the same thread wait on each other.
- **Wrap HTTP in `PooledHTTP`**, sized on its own (`PooledHTTP(app, threads=3)` in the game). Without it, every concurrent page load gets its own thread, and on 3.14t each thread's heap stays resident. See [Memory under overload](scaling-across-cores.md#memory-under-overload).
- **Answer probes on the event loop**, ahead of the HTTP pool, so a burst of page loads cannot fail them. Give the probe a timeout of at least 5 s; an example follows this list.
- **Serve static files off the thread pools**, from a CDN or an async static handler on the event loop. In the game's container test (12,000 requests, 3.14t), serving through Django's handler grew the process from 6 to 19 threads and 136 MB, and WhiteNoise's middleware to 263 MB; an async handler on the loop stayed flat at 111 MB.

A probe answered on the event loop, ahead of Django and the HTTP pool:

```python
# asgi.py: serve myproject.asgi:app, which wraps the ProtocolTypeRouter `application`
async def app(scope, receive, send):
    if scope["type"] == "http" and scope["path"] == "/healthz":
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"ok"})
        return
    await application(scope, receive, send)
```

### Several event loops

Once the pool spreads the sync work, the asyncio event loop becomes the limit at about one core. `djust serve --loops N` runs several loops in one free-threaded process, with `djust.layers.MultiLoopInMemoryChannelLayer` as the channel layer (`djust serve` refuses `djust.layers.InMemoryChannelLayer` with more than one loop). Add loops only when the loop thread runs at about 0.9 of a core while the process has cores to spare, start with 2, and leave a core per loop outside the pool. The rules for app code (no asyncio objects shared between sessions, one background task per room) are in [More than one event loop per process](scaling-across-cores.md#more-than-one-event-loop-per-process), and the measurements are in [How many loops](scaling-across-cores.md#how-many-loops).

A stuck loop stops accepting connections while the others still answer probes. If you run several loops, have each loop update a heartbeat and make liveness fail when one goes stale.

### Verify

- Per-thread CPU: `py-spy dump`, or `top -H -p <pid>` on Linux. djust names its threads `djust-loop-N`, `djust-worker-N` and `djust-http-N`.
- A loop thread near 1.0 core is the loop limit; pool threads near 1.0 each with the pod below its limit means grow `worker_threads`.
- `assert not sys._is_gil_enabled()` in production.

## Memory

| Setting | Default | Recommendation |
|---|---|---|
| `DJUST_CONFIG["SESSION_TTL"]` | 3600 s | The reconnect window you need. The multiplayer game uses 120 s. The in-memory state backend held about *new sessions per second × `SESSION_TTL`* entries, at about 270 KB each in that game, under 1.x; 2.0 removed the cached views those entries were. |
| `djust.worker_pool.PooledHTTP` | off | On for 3.14t. In one run on a shared dev machine (3.14t, `worker_threads=5`) it cut peak RSS at 256 clients from 2,030 MB to 936 MB. |
| Idle-time `gc.collect()` and `malloc_trim(0)` | not run | On 3.14t, a housekeeping thread that collects only when the process is idle (or every 5 minutes at most), then calls glibc's `malloc_trim(0)` through `ctypes`. Log the pause: a forced collection took 40–190 ms even when it found nothing. |
| `MALLOC_ARENA_MAX`, mimalloc purge options | unset | Made no measurable difference in the game's tests. |

Since 1.2.2 and 1.3 the in-memory backend applies `SESSION_TTL` by itself (#3080); no cleanup job is needed.

What the game measured, 3.14t in a Linux container, 5 × 192 clients then 3 minutes idle: RSS after idle was 651–687 MB as first deployed, 491 MB with `SESSION_TTL` at 120 s alone, and 272–363 MB with all of the above. On the cluster the same change took RSS after five churn cycles from 620 MB to 366 MB.

Planning figures, each from one setup:

- about **1 MB RSS per connected client** on the cluster: 3.14t, 2 loops, 6 pool threads, djust 1.3.0rc4;
- about **0.4 MB per session** on CPython 3.12, one process per pod, with 125–250 MB per pod at its capacity;
- **2.2–2.7 MB per session** on 3.14t with a pool of 8–12 threads on a shared dev machine, taken at the first load step rather than at steady state (one thread per session: 5.4 MB).

### Memory per connected view

Each open WebSocket keeps three things alive in its process: the consumer, the view object, and a Rust renderer that holds the last rendered tree (the diff baseline) and a copy of the state the template reads. So a process's memory grows with *open sockets × what one view holds*, and what one view holds grows with the page and with the state, not with traffic. A page with no interaction costs the same as a busy one.

The model below is measured, not estimated. `python/djust/tests/test_view_memory.py` mounts each view over a real WebSocket, sends one event, and counts the bytes each owner then holds: a `sys.getsizeof` walk on the Python side and `RustLiveView.retained_bytes()` (capacities and `size_of`) on the Rust side. Those counts do not depend on the machine or on load. The Rust-side counts are the same everywhere. The Python-side counts depend on the interpreter: the numbers in this section are for **CPython 3.12 and 3.13**, which size objects the same. From 3.14 a tuple is 8 bytes larger, which adds a few hundred bytes to the fingerprints row and nothing measurable to the others; a free-threaded build (3.14t, 3.15t) also adds 16 bytes to every string and number, about 12% on the state row. The test measures the Python side as 3.12 sizes it whatever interpreter runs it, and fails when a number in this section is more than 10% from what it measures.

**The formula** (djust 2.0 on CPython 3.12, bytes one connected view holds after an event):

```text
view ≈ 50 KB + P × page_bytes + S × state_bytes
```

- `page_bytes` is the HTML of the view's `dj-root`.
- `P` is **1.25** for ordinary static page markup (immutable static HTML chunks, strings, and static VDOM subtrees live once per template in `Arc<StaticVdomTable>` / `StaticTemplateSplit` and are shared across every socket, #4527) and **5.8** for a dense dynamic table (flat 32-byte `ArenaNode` slabs with interned tags/attrs and flat `TextNodeIndex`).
- `state_bytes` is the size of the plain data the view holds and renders (lists and dicts of strings and numbers). `S` is **3.1**: the data itself and the Rust copy the template reads (about 2× the Python data). Change detection adds a 16-byte digest per attribute, whatever the data's size. A row of five small fields is about 0.4 KB of state.

Two shortcuts that follow from it:

- a page of static markup with a few values: **50 KB + 1.25 × page_bytes**. A 50 KB page is about 0.12 MB per view (0.49 MB before #4527);
- a table whose rows are all in state: **about 1.8 KB per row**. 500 rows (a 56 KB page) is about 0.97 MB per view, 1,000 rows about 1.89 MB (3.00 MB before #4527).

<!-- view-memory: base_kb=50 static_page=1.25 table_page=5.8 state=3.1 row_kb=1.8 static_total=1.25 -->

**By page size** (bytes one view holds after one event, all owners; KB and MB are 1,000 and 1,000,000 bytes here, as in the rest of this section):

| Page | Page size | Per view, before #3998 | Before #4319 | Before #4527 | Now | Of which Python, now |
|---|---:|---:|---:|---:|---:|---:|
| Static markup | 11 KB | 0.19 MB | 0.19 MB | 0.13 MB | 0.06 MB | 0.04 MB |
| Static markup | 26 KB | 0.41 MB | 0.41 MB | 0.27 MB | 0.08 MB | 0.04 MB |
| Static markup | 53 KB | 0.77 MB | 0.77 MB | 0.49 MB | 0.12 MB | 0.04 MB |
| Static markup | 106 KB | 1.49 MB | 1.49 MB | 0.93 MB | 0.18 MB | 0.04 MB |
| Table, 500 rows in state | 56 KB | 2.62 MB | 2.44 MB | 1.52 MB | 0.97 MB | 0.24 MB |
| Table, 880 rows in state | 99 KB | 4.47 MB | 4.19 MB | 2.59 MB | 1.68 MB | 0.39 MB |
| Table, 1,000 rows in state | 113 KB | 5.20 MB | 4.80 MB | 3.00 MB | 1.89 MB | 0.44 MB |

#3998 changed what Python keeps; #4319 tightened the Rust `VNode` and `Value` structs; #4527 replaced long-lived recursive `VNode` trees with a flat arena (`VdomArena`: 32-byte `ArenaNode`s, 12-byte `ArenaAttr`s with `dj-id` elided into the node flags, deduplicated UTF-8 string pool, and flat `TextNodeIndex`) and added Phoenix-style static/dynamic template splitting (`StaticTemplateSplit` / `Arc<StaticVdomTable>`) so immutable static HTML chunks, strings, and static VDOM subtrees live once per template rather than once per socket. Since 2.0.0rc7 a WebSocket event turn that sends patches no longer keeps a copy of the page as recovery HTML: the page is serialized from the committed tree only when a client asks for it after a failed patch, which takes one page's size off every view (0.05 MB of a 50 KB page, 0.11 MB of a 1,000-row table) and the serialization off every patch turn. A table's rows used to be held a fourth and fifth time, as the two fingerprint trees change detection kept (the dirty-tracking baseline and the last render's); both are now a 16-byte digest per attribute, which takes 0.18 MB off a 500-row view and 0.37 MB off a 1,000-row one. The Rust copy of the state is kept on purpose: rebuilding it from the Python rows on each turn would cost about 3.7 ms for 1,000 rows (`RustLiveView.update_state` alone), against the one row a list-item delta converts now.

**The ceilings** (`test_view_memory.py`, counted as above, and part of the 2.0 acceptance matrix):

- a view of a ~100 KB page of static markup holds **under 0.5 MB** (measured: 0.18 MB; 0.93 MB before #4527);
- a view of a ~100 KB table whose rows are all in state holds **under 2.0 MB** (measured: 1.68 MB; 2.59 MB before #4527, 4.19 MB before #4319). The flat arena VDOM (#4527) cuts the 7,005-node Rust tree from 1.28 MB down to 0.29 MB (~41 B/node all-in), bringing even the dense 100 KB table back under the original 2.0 MB ceiling proposed in #3998. Because the rows' own Python dicts are sized by the interpreter, the test asserts the total on CPython 3.12 and 3.13 and, on every interpreter, its two framework parts: the Rust side under 1.50 MB (measured 1.29 MB, the same everywhere) and the Python side less the state under 0.25 MB (measured 0.04 MB; 0.14 MB while it kept the recovery HTML);
- what change detection keeps is **under 4 KB** per view, whatever the size of the state (measured: 1.7 KB for 125 rows and for 1,000).

What it costs in time: one digest per container attribute the sync compares, so one per turn for the table. For the 1,000 rows of this section's table it takes **0.47 ms**, against 1.6 ms for the fingerprint walk it follows (median of five `timeit` runs of `fingerprint_digest` on the rows' fingerprint, best of 5 × 20 calls each; CPython 3.12.3 on a 2.3 GHz Xeon, 4 vCPU). The comparisons it replaced (a tree equality and a rebuild of the changed rows from the baseline's) are gone, so a turn pays about 0.5 ms more per 1,000 rows. Reading `is_dirty` / `changed_fields` takes one more walk and digest.

The same change measured on the Python heap alone (`tracemalloc`, five open pages after three turns, the method of `scripts/bench_turn_transports.py`): a 1,000-row table page went from 929 KB to 561 KB per page in this section's view, and from 3,089 KB to 2,752 KB (with the session save) and 1,452 KB to 1,116 KB (without) in that benchmark's table; small pages (a form, a dashboard, an editor) moved by 1–7 KB. The save's share of the first figure is the encoded state the session keeps, not change detection.

**Who holds it** (bytes, one view, after one event; the Python rows as CPython 3.12 sizes them, with an object's attributes counted as an ordinary dict):

| Owner | Counter | 50 KB static page | 1,000-row table (113 KB page) | 20 components | Form |
|---|---:|---:|---:|---:|---:|
| Rust: last rendered tree | 412 | 2,012 | 287,790 | 3,874 | 669 |
| Rust: copy of the state | 1,170 | 1,170 | 797,914 | 5,689 | 3,127 |
| Rust: text-node index | 96 | 14,696 | 108,072 | 1,248 | 104 |
| Rust: last HTML, per-node HTML cache, loop cache, fragment map | 424 | 50,424 | 254,300 | 3,204 | 904 |
| Python: the view's state | 13,225 | 13,225 | 400,051 | 34,473 | 21,427 |
| Python: change-detection fingerprints | 1,361 | 1,361 | 1,661 | 7,544 | 3,417 |
| Python: recovery HTML | 0 | 0 | 0 | 1,992 | 0 |
| Python: view and consumer, everything else | 29,281 | 29,313 | 39,383 | 31,104 | 27,776 |
| Rust: everything else | 3,961 | 3,961 | 3,961 | 6,199 | 3,961 |
| **Total** | **50 KB** | **0.12 MB** | **1.89 MB** | **95 KB** | **61 KB** |

The table's rows each hold a nested `{% for %}` over their tags. Since #4325 the per-item loop store keeps such a row's HTML whole, and the loop nested in it no longer fills the content cache with one entry per tag. Since #4527 dynamic fragment strings also trim excess capacity, cutting the per-node HTML cache of the 1,000-row table from 131 KB to 69 KB.

Read it this way:

- **Static markup is shared once per template (#4527)**: on the 50 KB static page, `StaticTemplateSplit` shares the static HTML fragments (`node_html_cache` drops from 50 KB to 122 B) and `Arc<StaticVdomTable>` shares the static VDOM subtrees and string pool (`Rust: last rendered tree` drops from 319,606 B to 2,012 B — 159× smaller).
- **Dynamic trees cost ~41 bytes per node all-in (#4527)**: on the 1,000-row table (7,005 nodes), the flat `VdomArena` (`32 B` `ArenaNode`, `12 B` `ArenaAttr`, elided `dj-id`, deduplicated string pool) holds the entire tree in 288 KB instead of 1.28 MB (136 B/node before #4527, 192 B + hash table before #4319).
- **State is held about three times over**: once in Python and twice that in the Rust copy — now the single largest owner on a 1,000-row table. Change detection keeps a 16-byte digest per attribute, not a copy of it.
- **What a refused change goes back to** is in the "view and consumer" row: one encoding of the view's saved state, kept compressed when it is over 2 KB (about 10 KB for the 1,000-row table), and a 16-byte digest per attribute. It is what lets an event whose state is over the size limit be refused whole.
- **Not per view**: the parsed template, template source text, static HTML chunks (`StaticTemplateSplit`), and immutable static VDOM subtrees (`Arc<StaticVdomTable>`) live once per template in the process and are shared by every socket.

These are counted bytes. What the allocator takes for them is higher: block rounding and free lists added about 15% for the Rust side in the one comparison made (`malloc` statistics on macOS arm64), and the Python heap matched `tracemalloc` within 1% plus about 17 KB per socket of event-loop and channel objects the walk does not attribute. Resident size also carries the per-thread heaps described above. Plan with the formula, then confirm with one load step on your own page.

**What changed in 2.0.** Until 2.0 a view held two whole fingerprint trees of its containers (the dirty-tracking baseline and the last render's), each about three times the size of the rows, and its own copy of the template source. The 1,000-row table above was 7.3 MB, of which 2.5 MB was those two trees; a 50 KB static page was 0.81 MB. Each fingerprint is now a 16-byte digest (#3998), which took the 1,000-row table to 4.8 MB, and the source text is shared. The smaller Rust tree and state copy of #4319 took it to 3.0 MB. The flat arena VDOM and static/dynamic template splitting of #4527 took the 1,000-row table to **1.89 MB** and the 50 KB static page to **0.12 MB**.

### Idle pages

The figures above are for a page in use. When nothing has rendered on an open page for a minute, djust packs the rendered tree and drops the render caches. The view stays as it is: attributes, timers, pushes, subscriptions and presence go on, and nothing in your code can tell. The next render unpacks the tree and renders the whole template once.

For a table of 1,000 rows (`scripts/bench_turn_transports.py`'s table with a saved state, CPython 3.12, 20 open pages, one run on a shared 4-vCPU container), resident memory went from 8.1 to 4.5 MB per page, and the Rust side of it from 3.5 to 1.0 MB. The first event after that took about 47 ms instead of 9 ms, and the one after it 9 ms again. A small page (about 100 table rows or less) is left alone, because there is little to save.

```python
DJUST_CONFIG = {
    "sleep_idle_pages_after": 300,  # seconds without a render; default 60, 0 = never
}
```

djust looks at each page when its client sends a ping (every 30 seconds, WebSocket) or when the stream sends a keepalive (every 25 seconds, SSE), so a page sleeps up to half a minute or so later than the setting says.

**What you can do about it**

- **Render less of the list.** Memory follows the rows in state and the nodes on the page. Paginate, or follow [Large lists](large-lists.md): streams and `temporary_assigns` keep the rows out of the view's state.
- **Keep large data out of state.** Plain data the view holds and renders costs about three times its Python size. Hold an id and query on demand.
- **Budget sockets per process from the formula.** At 0.54 MB a view, 1,000 open sockets of a 50 KB page are about 0.5 GB before the allocator's share; at 3.1 MB a view (a 1,000-row table) the same thousand need 3.1 GB, which is a reason to change the page, not the pod. `worker_threads` does not change this number: it sets how many turns run at once, not what a parked socket holds.
- **A list over the fingerprint budget** has no digest and is re-sent to the renderer on every turn instead. The budget is 400,000 nodes, about 28,000 rows of six fields. It costs more CPU per event; the framework logs it once per view class.

There is no built-in per-view memory limit or warning in 2.0. A view can report its own Rust side with `self._rust_view.retained_bytes()` if you want to sample it in your own metrics: a dict of byte counts and node counts per owner, with no addresses or content in it.

**Size the container for the peak.** RSS levels off after load; it does not fall back, because the allocator keeps freed pages for reuse. Watch the state backend's entry count and the live heap, not RSS alone. On 3.14t:

- every thread gets its own allocator heap, so bound your threads;
- state released from another thread waits for a garbage collection on the owning thread;
- a new thread inherits its starter's context variables.

## More than one process or pod

As soon as there is more than one process, **in-process state is not shared**. A dict of rooms, a game clock or a cache exists once per process, and a client that reconnects may land on another process. There are two ways to deal with it:

- **Option B: share everything through Redis and the database.** Any process can serve any request. Measured below.
- **Option A: route each room to one process.** Rooms stay in memory. Not built into djust; described below as a design.

### Option B: Redis between processes

For what each kind of state does when a request or a reconnect lands on another process, measured with two real processes, see [What Survives a Reconnect, a Restart and a Second Process](state-survival.md).

Every process gets the same settings:

```python
# settings.py (every process or pod)
import os

REDIS_URL = os.environ["REDIS_URL"]

# Sessions every process can read, and that survive a Redis restart.
SESSION_ENGINE = "django.contrib.sessions.backends.db"  # or cached_db with a shared cache

DJUST_CONFIG = {
    "STATE_BACKEND": "redis",
    "PRESENCE_BACKEND": "redis",
    "REDIS_URL": REDIS_URL,
}
```

Plus a Redis channel layer, `channels_redis.core.RedisChannelLayer`, as in [Channel Layer](deployment.md#channel-layer-for-cross-process-push). If you run several event loops per process (`djust serve --loops`), use `channels_redis.pubsub.RedisPubSubChannelLayer` instead: `djust serve` refuses the core layer with more than one loop. That combination was not part of the measurements below.

**Sticky routing is not needed.** In the measured setup, a plain Kubernetes Service with no session affinity sent each page GET, WebSocket and reconnect to any pod, and all of them worked.

#### What each of these settings is for

Each item below caused a failure in a multi-pod test when it was missing.

1. **Shared, durable sessions.** The page GET and the WebSocket can land on different processes, so sessions kept per process (a `locmem` cache, files on each pod's disk) share nothing. Use the database (`db`), `cached_db` with a cache every process shares, or a `cache` session on a Redis that persists. With sessions in a Redis without persistence, a Redis restart logs everyone out. In the test, on 1.3.0rc4, every user of an explicit-exposure view was also stuck until they reloaded the page; since [#3201](https://github.com/djust-org/djust/issues/3201) (merged on `main` after 1.3.0rc4) such a page mounts fresh, as an anonymous user.
2. **`socket_timeout` above 5 s on the channel layer with redis-py 8.** redis-py 8 made its socket timeout default to 5 s, which equals channels_redis' receive timeout. A process whose channel receives nothing for 5 s drops a WebSocket: 38 unexpected disconnects in 90 s on 2 pods with 200 per-user clients and no broadcast traffic. Give each channel-layer host a `socket_timeout` greater than 5; 20 is recommended, and these measurements ran with 10. Don't use `None`. See [Channel Layer](deployment.md#channel-layer-for-cross-process-push) for why, and [#3199](https://github.com/djust-org/djust/issues/3199) for the system check.
3. **Opt in to state that survives a reconnect.** `STATE_BACKEND = "redis"` does not bring a view's state back on another process. It caches the compiled view as the diff baseline for the next mount. A default LiveView that reconnects to another process runs `mount()` again, and whatever it held is lost. In the test, a counter went back to 0 on every reconnect of a default view. To keep state across processes, declare the fields with `state(..., persist="server")` ([explicit exposure](../state/explicit-exposure.md)). They are stored in the Django session and put back after `mount()` on the new process. Only the named fields are stored. (djust 1.x also had `enable_state_snapshot` and `PersistentLiveView`, which saved a legacy view's whole public state; 2.0 removed them, see [Migrating to 2.0](migrating-to-2.0.md#python-names).)

   In the test, which ran on 1.3, both mechanisms restored every counter exactly (198 of 198 reconnects). Both need the shared session store from item 1. Typed-in form fields survive either way, because client.js re-sends fields that differ from the server's values after a reconnect (see [Form Recovery](reconnection.md#form-recovery)). Under explicit exposure, validation messages are not persisted: they come back when the user next edits the field.
4. **One process of headroom (N+1).** WebSockets are long-lived, and nothing moves them after a failover. See [Connections don't rebalance](#connections-dont-rebalance).
5. **Room for rolling updates.** With `maxUnavailable: 0` a rolling update needs a free slot for the surge pod. On a node at its pod limit the rollout stalls. Keep a slot free, or use `maxUnavailable: 1` with the N+1 headroom from item 4.

#### In-process state under Option B

Anything that lives in one process's memory is invisible to the others. djust's own in-memory stores are reported by system checks when `DEBUG` is off: a `LocMemCache` session store (`djust.C031`), an in-memory channel layer (`djust.C032`) and the memory presence backend (`djust.C033`); see [What survives a second process](state-survival.md). The same holds for your own: room objects, game clocks, module-level dicts, `functools.lru_cache` contents that must agree. Keep shared state in Redis or the database, and reach other sessions only through the channel layer. The benchmark app kept each chat room's history in a Redis list and broadcast with `push_to_view(..., scope=room)`. If your shared state is a live object that can't move to Redis, look at Option A.

#### Measured capacity

Conditions for every number in this section:

- djust 1.3.0rc4, **CPython 3.12**, one uvicorn process per pod, `worker_threads` unset;
- each pod had a **2-CPU limit**;
- `channels_redis.core.RedisChannelLayer` with `socket_timeout=10`, Redis state and presence backends, sessions in Redis (a `cache` session engine on Redis, not the database sessions recommended above; explicit-exposure views read and write the session on every event, so their figures may differ with database sessions);
- one Kubernetes node (16 cores) for all pods and Redis, so cross-pod traffic never crossed a real network;
- load from inside the cluster, real djust WebSocket clients, 60 s steps;
- capacity = the most clients with p95 at or below 150 ms and no errors, from two rounds hours apart (rounds differed by 10–20 %).

| Workload | 1 pod | 2 pods | 4 pods |
|---|---|---|---|
| Per-user events: 1 event per client per second (counter and form validation) | 252–300 clients | 504–600 | 1,002–1,100 |
| Chat rooms of 10, each client sending every 3 s, broadcast across pods | 30–40 clients | 80–84 | 200–204 |

- **Each 3.12 pod stops at about one core** (0.9–1.0 used under a 2-CPU limit, throttled 1 % or less). The process, not the quota, is the limit.
- **Chat grows faster than the pod count.** One process renders a room's recipients one after another; more pods render them in parallel.
- **Cross-pod delivery was not slower than same-pod.** At 4 pods and 200 chat clients: cross-pod p95 95 ms, same-pod p95 119 ms. On a real network, add the hop.
- **Redis was nearly idle for per-user events.** 1,100 clients on 4 pods cost Redis 0.006 cores and 3 operations per second: the state backend is written at mount, not per event. Moving from in-memory to Redis made no measurable difference to one pod's per-user capacity (252–300 either way).
- **Redis halved one process's chat capacity:** 30–40 clients against 80–84 with the in-memory layer, 5.1 ms of CPU per delivery against 3.6 ms. At 4 pods and 200 chat clients, 52 % of Redis's commands were presence reads from the online-list render. These numbers predate [#3203](https://github.com/djust-org/djust/issues/3203), merged on `main` after 1.3.0rc4, which cuts a presence list to two Redis commands; they have not been re-measured since.
- **Connect bursts are expensive.** Ramping 1,100 clients in 10 s on 4 pods (27 connects per second per pod) took 4.6 s at p50 and 7.1 s at p95 to load the page and mount.
- **Explicit exposure measured much lower on 1.3.0rc4:** 76 clients on 1 pod and 300 on 4. Its per-event session save had a 150 ms budget that included queueing, so under load it answered with "State unavailable. Please reload the page." long before the CPU ran out. [#3200](https://github.com/djust-org/djust/issues/3200), merged on `main` after 1.3.0rc4, starts the deadline when the save starts running and makes it configurable (`DJUST_EXPLICIT_STATE_SAVE_TIMEOUT`), and [#4098](https://github.com/djust-org/djust/issues/4098) raised its default from 150 ms to 2 s; this has not been re-measured.
- **Free-threaded pods:** one run with 3.14t, `worker_threads=2`, one loop and a 2-CPU pod handled 600 per-user clients (1.6 cores) and 100 chat clients, at 590 MB RSS. That is one round only.

### Option A: route each room to one process (not built)

This is a design, not a djust feature, and it has not been measured.

- **Shape:** N single-process djust servers, each set up as in [One process across cores](#one-process-across-cores) with in-memory rooms, channel layer and presence. The load balancer hashes the room key to a server, so every session of a room lands on the same process.
- **The routing gap:** djust's WebSocket connects to `/ws/live/`, which does not carry the room. The page has to route the socket some other way, such as a per-server host name or a cookie or header the load balancer hashes on. djust does not provide this today.
- **What stays local:** rooms, clocks, presence within a room, scoped push.
- **What still needs a shared store:** anything across rooms, such as a lobby listing every room, a leaderboard, a global online count, or a push from one room to another.
- **Failure mode:** a lost process takes its rooms' live state with it. The clients reconnect to whichever process the hash now picks, and the rooms start empty. Every deploy restarts rooms unless the app hands them off, which djust does not do.
- **Capacity:** roughly N times one process, if rooms spread evenly. That is an estimate; a hot room does not split.

### Choosing between A and B

| | Option B (measured) | Option A (not built) |
|---|---|---|
| Infrastructure | Redis, shared session store | a load balancer that hashes rooms, plus a store for anything cross-room |
| In-process state | not shared; move it to Redis or the database | works, per room |
| Pod loss | clients reconnect to any pod in 1–3 s; persisted state restored | the rooms of that process lose their live state |
| Deploys | rolling, about 1.5 reconnects per client | every room restarts empty unless handed off |
| Broadcast-heavy rooms | about half the in-memory rate per process (before #3203) | in-memory rate |
| Redis outage | chat recovers by itself in 5–7 s, with some messages lost; sessions stored in that Redis are lost | no Redis in the room path |

Per-user apps (forms, dashboards, CRUD) fit Option B well. Apps whose shared state is a live in-process object, such as a game room, fit Option A or a single larger process better.

## Failover and deploys

### One process

With one replica and in-process state, a restart loses every room and every session's server state. Plan for it:

- the multiplayer game runs one replica with the Kubernetes `Recreate` strategy: a deploy stops the old pod before starting the new one, so there is a short gap, but never two pods holding different rooms;
- probes answer on the event loop, with a per-loop heartbeat when you run several loops, and timeouts of at least 5 s;
- an out-of-memory kill is a restart too, which is why the [memory settings](#memory) matter. Without them, one overloaded 3.14t pod grew to 1.3 GB and was restarted.

### Several pods (Option B, measured)

Conditions: the setup from [Measured capacity](#measured-capacity), 4 pods, 200 clients (100 per-user, 100 in 20 chat rooms, about 40 % of capacity), and the failure 40 s into the run.

| Event | What clients saw |
|---|---|
| Pod deleted gracefully (close code 1012) | Every client of that pod reconnected on its first attempt, within 1.3–1.5 s. The gap is mostly client.js's own reconnect delay; the other pods accepted at once. |
| Pod crashed (close code 1006) | Reconnected within 1.5–2.9 s. The dead pod stays in the Service until its readiness probe fails, so some reconnects needed a second attempt. |
| Chat during a single pod loss | 0 messages lost and 0 duplicated in 10 runs, about 16,500 expected deliveries each. Messages sent during the gap are in the room history the reconnect renders. |
| Presence | The online count was exact in 99.4–99.9 % of deliveries, with brief over-counts of 1–3. |
| State after reconnect | Restored exactly with `persist="server"` (and with the 1.x `enable_state_snapshot`); reset for default views. |
| Real browser (Chromium, djust's `client.min.js`) | No page reloads in 12 kills. Typed form input, including an unsent draft, survived in every view. |
| Latency | p95 rose to 235–424 ms for about 2 s while persisted views remounted, then settled at 63–84 ms against 41–65 ms before. |
| Rolling restart (`maxSurge: 1`, `maxUnavailable: 0`) | 30 s for 4 pods. Each client moved about 1.5 times on average, because some reconnected to pods that were replaced next. 0.03–0.07 % of chat deliveries lost; no page reloads. |
| Redis restart (no persistence) | Redis was back in 5–6 s. Chat clients reconnected by themselves (gaps of 5.2–6.9 s in one run), but 3 % and 18 % of the two runs' chat deliveries were lost, almost all around the outage, and the room history kept in Redis was gone. Presence under-counted until rejoins and the 30 s heartbeats refilled it. Users whose sessions were in that Redis were logged out (see item 1 above). |

#### Connections don't rebalance

A WebSocket stays on the pod it connected to. After a pod delete or crash, the replacement pod ended every run with **0 sockets** while 3 pods carried the load (for example 76, 67, 61 and 0). After a rolling restart, pods held 21–85 sockets each, and p95 settled at about 125 ms against 55–65 ms before the roll.

So a cluster that has just failed over runs on N−1 pods until clients churn. Keep one pod of headroom (N+1) at your expected peak. djust has no server-side rebalance yet.

#### Explicit exposure under failover

On 1.3.0rc4, explicit-exposure views were the one configuration where failover showed users an error:

- a rolling restart produced 80–93 "State unavailable. Please reload the page." errors among 100 explicit-view users, in a burst at each step of the roll, because the surviving pods were busy with the reconnect wave;
- after a Redis restart that lost their sessions, explicit-view pages could not mount again until the user reloaded.

Both changed on `main` after 1.3.0rc4, and neither change has been re-measured under failover. [#3201](https://github.com/djust-org/djust/issues/3201) fixes the second: such a page now mounts fresh. [#3200](https://github.com/djust-org/djust/issues/3200) makes the first much less likely under load, but does not rule it out: a save that keeps missing its deadline (2 s by default since [#4098](https://github.com/djust-org/djust/issues/4098)) still ends in the reload error after three deferrals in a row, or once a save has been running for 10 s. A WebSocket state save runs on the session's synchronous thread, which with the default `worker_threads = None` is one thread for every WebSocket session of the process: while one session's write is in storage, no other session's handler, render or save runs. Set `worker_threads` so that one slow write holds only the sessions pinned to its thread. SSE saves run on their own pool (up to 32 threads) and do not hold other sessions. Keep sessions in the database, and test a rolling restart under load before relying on explicit exposure in a multi-pod deployment.

#### Probes

**Readiness should not check Redis.** If every pod reports not-ready during a Redis blip, the Service has no endpoints, and a 5-second Redis restart becomes a full outage. In the test the pods stayed ready through the Redis restart and recovered by themselves. Check Redis in monitoring and alerts instead.

## Capacity reference

These are two apps' numbers, not a promise. The multiplayer game is a snake game in rooms of 4: about 5 broadcast frames per client per second, and each client presses a key every 400 ms. For the game, "holds up to" is the last step where clients still got their full frame rate, and "saturated at" is the first step where they did not. The benchmark app is the per-user and chat workload from [Option B](#measured-capacity); for it, "holds up to" is the last step with p95 at or below 150 ms.

| Setup | Where | Holds up to | Saturated at | Cores used |
|---|---|---|---|---|
| Game, 3.12, stock, board rendered as DOM | shared dev machine (12-core Apple Silicon) | about 24 clients (where the process reached 1 core) | – | 1.0 |
| Game, 3.12, stock, canvas board | shared dev machine | about 32 clients | 64 | up to 1.15 |
| Game, 3.12, pool + scoped push | shared dev machine | about 64 clients (p95 131–374 ms) | 128 | up to 1.33 |
| Game, 3.14t, stock | shared dev machine | about 64 clients | 128 | up to 1.51 |
| Game, 3.14t, pool + scoped push + `djust.layers` | shared dev machine | 192–256 clients (p95 180–304 ms) | – | 4.3–6.6 |
| Game, 3.14t, 1 loop, djust 1.3.0rc2 | Kubernetes pod, 6-CPU limit | 128 clients | 160 | 3.9–4.5 |
| Game, 3.14t, 1 loop, `PooledHTTP`, djust 1.3.0rc3 | pod, 6-CPU limit | 160 clients | 192 | 4.8–5.7 |
| Game, 3.14t, 2 loops, djust 1.3.0rc4 | pod, 8-CPU limit | 192 clients | 256 | 5.5–6.9 |
| Benchmark app, 3.12, per-user events, Option B | 1 / 2 / 4 pods, 2-CPU limit each | 252–300 / 504–600 / 1,002–1,100 clients | – | about 1 per pod |
| Benchmark app, 3.12, chat rooms of 10, Option B | 1 / 2 / 4 pods, 2-CPU limit each | 30–40 / 80–84 / 200–204 clients | – | about 1 per pod |
| Benchmark app, 3.14t, `worker_threads=2`, Redis (one round) | 1 pod, 2-CPU limit | 600 per-user or 100 chat clients | – | 1.6 |

- For the game's pod rows, "cores used" runs from the "holds up to" step to the "saturated at" step.
- The dev-machine rows ran while other jobs used the same machine, so their spread is wide.
- The cluster node's cores were roughly half as fast as the dev machine's (an estimate from comparing runs, not a benchmark), and the loop-bound limit fell about in proportion.
- The game's pod rows are one process per pod. Room sharding (Option A) would multiply them by the number of processes only if rooms spread evenly; that has not been measured.

## Measuring your own

The numbers above came from load generators that behave like browsers. To measure your app:

- **Use real djust WebSocket clients:** load the page to get the session and CSRF cookies, open `/ws/live/` with the same `Origin` and cookies, and send the mount and your events. Measure the round trip from an event to its reply, and for broadcasts the time from sender to each recipient.
- **Run the load inside the cluster**, so the numbers measure your pods and not the internet.
- **Mind the per-IP limit.** djust allows 10 WebSockets per client IP by default (`DJUST_CONFIG["rate_limit"]["max_connections_per_ip"]`) and refuses more with close code 4429. From inside the cluster, give each simulated client its own `X-Forwarded-For` and set `DJUST_TRUSTED_PROXY_COUNT` to match; never trust that header from the internet.
- **Step the load** (for example 60 s per step after a 10 s ramp) and stop at the first step over your latency target or with any error.
- **Record CPU per thread** as well as per process: the loop thread tells you when to add loops, and cgroup throttling (`nr_throttled` in `cpu.stat`) tells you the pod limit is the constraint.
- **Watch the load generator** too. Its own CPU, the host's load average and dropped result logs all distort numbers.

## Troubleshooting checklist

- [ ] **The process sits at about 1.0 core with idle cores.** Is the GIL on (`sys._is_gil_enabled()`)? Is `worker_threads` set? Is some work still on the single shared thread?
- [ ] **The loop thread is at about 0.9 core.** Is every broadcast scoped, including presence? Are you using `djust.layers.InMemoryChannelLayer`? Then switch to `djust.layers.MultiLoopInMemoryChannelLayer` and try `djust serve --loops 2`.
- [ ] **Pool threads are busy but the pod is under its limit.** Raise `worker_threads`, and look for a slow handler blocking the sessions on its thread.
- [ ] **Nothing is CPU-bound, yet p95 explodes.** Check per-thread pool CPU, lock contention and garbage-collection pauses in the logs.
- [ ] **CPU is throttled** (`nr_throttled` grows). The pool plus the loops exceed the CPU limit: leave a core per loop.
- [ ] **RSS grows with every load run.** Check `SESSION_TTL`, `PooledHTTP`, idle-time collection, and the thread count over time.
- [ ] **500 errors on the first concurrent page loads on 3.14t.** Use djust 1.3.0rc4 or later (#3151).
- [ ] **"is bound to a different event loop".** An asyncio object is shared between sessions under `--loops`.
- [ ] **Probes fail during page-load bursts.** Answer `/healthz` on the event loop, not through `PooledHTTP`.
- [ ] **Several pods: a view's state resets after a reconnect.** Declare the fields with `state(..., persist="server")`, and use a shared session store.
- [ ] **Several pods: idle clients drop every few seconds.** Set `socket_timeout` above 5 s on the channel layer, 20 recommended (redis-py 8, #3199).
- [ ] **Several pods: one pod is idle after a failover.** Connections don't rebalance; size for N+1.
- [ ] **A rolling update never finishes.** The surge pod can't be scheduled: free a pod slot or use `maxUnavailable: 1`.
- [ ] **Load test numbers look too good or too bad.** Check for 4429 refusals (the per-IP limit), the load generator's CPU, the host's load average, and lost result logs.
