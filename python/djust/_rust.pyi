"""
Type stubs for djust._rust module.

This file provides type information for the Rust extension module,
enabling proper type checking and IDE autocomplete for Rust-injected
functions and classes.

Generated for djust framework - see crates/djust_live/src/lib.rs
"""

from typing import (
    Any,
    Callable,
    Dict,
    List,
    Literal,
    NoReturn,
    Optional,
    Set,
    Tuple,
    Union,
    overload,
)

# ============================================================================
# Core Template Rendering Functions
# ============================================================================

def render_template(
    template_source: str,
    context: Dict[str, Any],
    auto_call: Optional[bool] = None,
    string_if_invalid: Optional[str] = None,
    *,
    autoescape: bool = True,
    render_env: Optional["RenderEnv"] = None,
) -> str:
    """
    Render a template string with the given context.

    ``render_env`` (ADR-029, #2741) installs an explicit render environment
    — timezone, number formats, ADR-027 flag — for this render only, restored
    on return. ``None`` (the default) reads the calling thread's cells, which
    is what this entry has always done.

    Fast Rust-based template rendering using the djust template engine.

    Any context value that is not ``None`` and not a scalar also enters the
    raw-Python sidecar (#2501), so a dotted lookup that the serialized value
    cannot answer falls back to Django's ``getattr`` + auto-call against the
    live object. Built from ``context`` itself — there is nothing to pass.

    Args:
        template_source: The template source string to render
        context: Template context variables as a dictionary
        auto_call: Django-parity auto-call of callables reached through the
            sidecar (ADR-024). ``None`` means ON, which is Django's behaviour;
            djust's own render paths always pass ON (the
            ``template_auto_call`` kill switch was removed in 2.0).
        string_if_invalid: Django's ``Engine.string_if_invalid`` — what a
            MISSING variable renders. ``None``/absent means the empty string
            (render nothing). A non-empty value also SKIPS the filter chain,
            which is Django's own control flow.
        autoescape: Explicit render policy, defaulting to True. Dictionary
            keys cannot override it; lexical autoescape tags can.

    Returns:
        The rendered HTML string

    Example::

        html = render_template(
            "<h1>{{ title }}</h1>",
            {"title": "Hello, World!"}
        )
    """
    ...

class CompiledTemplate:
    """Immutable native template handle returned on request by compile_template."""

    def _has_partial(self, name: str) -> bool: ...
    def _partial_spans(self) -> dict[str, tuple[int, int] | None]: ...
    def _select_partial(
        self, name: str, template_name: str | None = None
    ) -> CompiledTemplate | None: ...

class LazyBlock:
    """The ``block`` a bridged Django tag handler receives while a
    ``{{ block.super }}`` is armed (#2918).

    Built only by the engine, and good only for the bridged call it was handed
    to: afterwards ``super()`` answers ``''``, as Django's ``BlockNode`` does
    once the render is over. ``super()`` renders the parent block when READ and
    again on every read (never memoized); asking whether ``super`` exists, or
    for the keys, renders nothing. It has Django's shape
    (``context["block"].super()``, and ``Variable("block.super")``).

    The dict-style reads of the ``dict`` this replaced were removed in 2.0
    (deprecated since 1.3): ``block["super"]`` raises ``TypeError`` (not
    subscriptable), exactly as a ``BlockNode`` does, so Django's resolver falls
    through to ``super()``. Use ``block.super()``.
    """

    def super(self) -> str: ...
    def __getitem__(self, key: object) -> NoReturn:
        """Always raises ``TypeError``; use ``super()``."""
        ...

    def __contains__(self, key: object) -> bool: ...
    def __len__(self) -> int: ...
    def __iter__(self) -> object: ...
    def keys(self) -> list[str]: ...
    def __copy__(self) -> LazyBlock: ...
    def __deepcopy__(self, memo: object) -> LazyBlock: ...

class TemplateObject:
    """The shape an arbitrary Python object takes inside the context dict a
    bridged Django tag handler receives (#2731).

    Built only by the engine, never constructed from Python — it exists so a
    handler's ``Variable._resolve_lookup`` walks an OBJECT rather than the
    object's ``str()``. It answers mapping and attribute lookups from the
    facts measured at the PyO3 boundary, and spells / iterates / compares as
    the object it stands for. ``copy.deepcopy`` and ``pickle`` degrade it to
    that ``str()``.
    """

    def __getitem__(self, key: object) -> object: ...
    def __getattr__(self, name: str) -> object: ...
    def __iter__(self) -> object: ...
    def __len__(self) -> int: ...
    def __bool__(self) -> bool: ...

@overload
def compile_template(
    template_source: str, template_name: str | None = None, *, return_template: Literal[True]
) -> CompiledTemplate:
    """
    Parse a template without rendering it (#2549).

    The construction-time check behind ``DjustTemplate.__init__``: raises
    ``RuntimeError`` with the engine's message when the source does not
    parse — an unregistered tag, an unknown filter, a bad arity, an unclosed
    block — and returns ``None`` otherwise. A successful parse is stored in
    the engine's template cache, so the render that follows does not parse
    again; a failed parse is never cached. A cached parse is reused only
    while the tag AND filter registries are unchanged — any register/
    unregister/clear of a tag handler, scope tag, or custom filter bumps a
    generation counter (after the write completes) and the next compile
    re-parses, so a template is always validated against the current
    library set. A `{% load %}` of an already-bridged library does not bump. Set ``return_template=True`` to
    retain the immutable compiled handle for subsequent rendering.
    """
    ...

@overload
def compile_template(
    template_source: str,
    template_name: str | None = None,
    *,
    return_template: Literal[False] = False,
) -> None: ...
@overload
def compile_template(
    template_source: str, template_name: str | None = None, *, return_template: bool
) -> CompiledTemplate | None: ...
def registry_generation() -> int:
    """Current tag/filter registry generation (test-support probe, #2668)."""
    ...

def template_compiled_at_generation(template_source: str) -> int | None:
    """Generation the cached parse of this exact source was validated under
    (``None`` if ``compile_template`` has not stored it). Equal to
    ``registry_generation()`` means the next ``compile_template`` is a hit.
    """
    ...

def template_cache_contains(template_source: str) -> bool:
    """Whether the engine's template cache holds a parse of this exact source.

    Read-only test-support probe for the #2549 construction-time parse.
    """
    ...

def render_template_with_dirs(
    template_source: str,
    context: Dict[str, Any],
    template_dirs: List[str],
    safe_keys: Optional[List[str]] = None,
    auto_call: Optional[bool] = None,
    string_if_invalid: Optional[str] = None,
    template_name: Optional[str] = None,
    raw_context: Optional[Dict[str, Any]] = None,
    *,
    autoescape: bool = True,
    compiled_template: CompiledTemplate | None = None,
    assignments: Dict[str, Any] | None = None,
    uncached_template_dirs: List[str] | None = None,
    dj_model_bindings: Set[str] | None = None,
) -> str:
    """
    Render a template with support for {% include %} tags.

    ``dj_model_bindings``, when given, receives the ``dj-model`` fields this
    render emitted from template text (``djust._dj_model_bindings.suspend_recording``).

    Extends render_template to support template inheritance and includes
    by providing template directories for the Rust renderer to search.

    Args:
        template_source: The template source string to render
        context: Template context variables as a dictionary
        template_dirs: List of directories to search for included templates
        safe_keys: Optional list of context keys to mark as safe (skip auto-escaping)
        auto_call: see ``render_template``. ``None`` means ON.
        string_if_invalid: see ``render_template``.
        template_name: this template's own name, which a relative
            ``{% extends "./parent.html" %}`` resolves against (Django's
            ``construct_relative_path``). ``None`` leaves such a target
            unchanged.
        raw_context: Optional original objects before snapshot conversion.
            Used only for protected runtime lookups; model field filtering
            still applies. Defaults to ``context``.

    Returns:
        The rendered HTML string

    Example::

        html = render_template_with_dirs(
            "{% include 'header.html' %}",
            {"title": "Home"},
            ["/app/templates"],
            safe_keys=["safe_html"]
        )
    """
    ...

def render_markdown(
    src: str,
    *,
    provisional: bool = True,
    tables: bool = True,
    strikethrough: bool = True,
    task_lists: bool = False,
) -> str:
    """
    Render Markdown source to sanitised HTML.

    Safe by construction:

    - Raw HTML tags in ``src`` are HTML-escaped (``Options::ENABLE_HTML`` is
      never set on the underlying pulldown-cmark parser).
    - ``javascript:``, ``vbscript:``, and ``data:`` URL schemes in links/images
      are replaced with ``#``.
    - Inputs larger than 10 MiB are returned wrapped in an escaped
      ``<pre class="djust-md-toobig">`` block without invoking the parser.

    Args:
        src: Markdown source string.
        provisional: If True (default), split the trailing unfinished line off
            as escaped plain text — avoids mid-syntax flicker during streaming
            LLM output.
        tables: Enable GFM tables.
        strikethrough: Enable ``~~strikethrough~~``.
        task_lists: Enable ``- [ ]`` / ``- [x]`` checkboxes.

    Returns:
        Sanitised HTML string.

    Example::

        html = render_markdown("**bold** and *italic*")
        # '<p><strong>bold</strong> and <em>italic</em></p>\\n'
    """
    ...

def fold_html_whitespace(html: str) -> str:
    """Fold whitespace runs in markup and whitespace-only text to one space.

    Text that has content keeps its whitespace. ``pre``/``code``/``textarea``/
    ``script``/``style`` blocks are expected as ``__PRESERVED_BLOCK_<i>__``
    placeholders already.
    """
    ...

def strip_html_comments_and_whitespace(html: str) -> Optional[str]:
    """The egress normalizer for a plain render, run without the GIL.

    Byte-identical to ``TemplateMixin._strip_comments_and_whitespace_py``;
    ``None`` for an input it does not model (the caller then runs Python).
    """
    ...

def fold_html_whitespace_edits(html: str) -> List[Tuple[int, int]]:
    """UTF-8 byte ranges ``fold_html_whitespace`` replaces with one space."""
    ...

def collapse_inter_tag_whitespace(html: str, block_tags: List[str]) -> str:
    """
    The egress normalizer's inter-tag whitespace pass (#2999).

    ``html`` has been through ``fold_html_whitespace`` and has its
    pre/code/textarea/script/style blocks replaced by
    ``__PRESERVED_BLOCK_<i>__`` placeholders (tag ``block_tags[i]``). Drops a
    space between two tags unless its nearest sibling on each side is text or
    an inline-level element (custom elements count as inline) — the VDOM
    parser's rule.
    """
    ...

def inter_tag_whitespace_edits(html: str, block_tags: List[str]) -> List[Tuple[int, int]]:
    """UTF-8 deletion ranges used to compose authored render intervals."""
    ...

def authored_lazy_elements(
    html: str, spans: List[Tuple[int, int]]
) -> List[Tuple[int, int, str, str]]:
    """Final HTML5 elements backed by authored UTF-8 render intervals."""
    ...

def normalize_provenance_whitespace(
    html: str, spans: List[Tuple[int, int]], origins: List[Tuple[int, int, int, str]]
) -> Tuple[str, List[Tuple[int, int]], List[Tuple[int, int, int, str]]]:
    """``fold_html_whitespace``, remapping authored intervals."""
    ...

def collapse_provenance_whitespace(
    html: str,
    spans: List[Tuple[int, int]],
    origins: List[Tuple[int, int, int, str]],
    block_tags: List[str],
) -> Tuple[str, List[Tuple[int, int]], List[Tuple[int, int, int, str]]]:
    """Drop inter-tag whitespace, remapping authored intervals."""
    ...

def template_needs_authenticated_partial_root(
    source: str, dirs: List[str], template_name: Optional[str] = None
) -> bool:
    """Whether a template may render an authenticated partial root."""
    ...

def child_wrapper_opening_end(html: str, slot: str) -> int: ...
def set_deferred_child_scope(enabled: bool) -> bool: ...
def child_render_regions(
    html: str, candidates: List[str], whole_page: bool, owner_wrapper: bool
) -> Dict[str, str]: ...
def authenticated_root_shell(
    html: str, spans: List[Tuple[int, int]], exact_range: bool = True
) -> Tuple[int, int]:
    """Return the authenticated root's character offsets in rendered HTML."""
    ...

def template_needs_provenance(source: str, dirs: List[str]) -> bool:
    """Whether a template tree contains an authored lazy container."""
    ...

def lazy_authority_spans(html: str, spans: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """Authored intervals that carry a live lazy container's authority bytes."""
    ...

def root_content_range(html: str) -> Optional[Tuple[int, int]]:
    """``(start, end)`` character offsets of the LiveView root's content in
    rendered ``html`` (the #3031 root rule), or ``None`` with no root or no
    complete close tag."""
    ...

def root_element_span(
    html: str, with_view: bool = True
) -> Optional[Tuple[int, int, Optional[int], Optional[int]]]:
    """``(open_start, open_end, close_start, close_end)`` character offsets of
    the LiveView root element in rendered ``html``; the close offsets are
    ``None`` without a complete close tag. ``None`` with no root.
    ``with_view=False`` looks for ``dj-root`` only."""
    ...

def dj_root_stamp_offsets(html: str) -> List[int]:
    """Character offsets in rendered ``html`` where ``dj-view="…"`` is
    inserted: after the first ``dj-root`` attribute of every ``dj-root`` tag
    without ``dj-view``, outside other views' containers (#2981, #3155)."""
    ...

def diff_html(old_html: str, new_html: str, *, id_keys: bool = False) -> str:
    """
    Compute diff between two HTML strings.

    Parses both HTML strings into virtual DOM and computes minimal
    patches needed to transform old_html into new_html.

    Args:
        old_html: The old HTML string
        new_html: The new HTML string
        id_keys: Opt in to keying every element that has no ``dj-key`` /
            ``data-key`` by its ``id`` (#4228), for HTML rendered without
            ``dj-if`` boundary markers. ``False`` (the default) leaves the
            output unchanged. See ``docs/website/advanced/vdom-architecture.md``.

    Returns:
        JSON string containing the patches

    Example::

        patches_json = diff_html("<div>Old</div>", "<div>New</div>")
    """
    ...

WALK_FLOOR_COVERS_FORMS: bool
"""``True`` in a build that asks ``djust.serialization._protect_sidecar_walk`` (the leaf
floor plus the model forms) after every segment of a template path (#3790). Absent from an
older extension, which asks the leaf floor only."""

MAX_VDOM_DEPTH: int
"""How many element levels the VDOM parser keeps, counted from the LiveView
root (256). An element at the limit keeps its tag and attributes; everything
below it is flattened to its text content."""

def resolve_template_inheritance(
    template_path: str,
    template_dirs: List[str],
    source: Optional[str] = None,
) -> str:
    """
    Resolve template inheritance ({% extends %} and {% block %}).

    Given a template path and list of template directories, resolves
    {% extends %} and {% block %} tags to produce a final merged template.

    Args:
        template_path: Path to the child template (e.g., "products.html")
        template_dirs: List of directories to search for templates
        source: The child's source, when it is in hand (a ``from_string`` template);
            ``template_path`` then names it. A relative ``./`` / ``../`` name in
            ``{% extends %}`` or ``{% include %}``, in the child and in each parent,
            resolves against the name of the template that holds it, as Django does
            (#4265); a ``template_path`` like ``<string>`` is not a name: a relative name is then left as
            written and looked up under the template roots.

    Returns:
        The merged template string with all inheritance resolved

    Example::

        template = resolve_template_inheritance(
            "pages/home.html",
            ["/app/templates"]
        )
    """
    ...

# ============================================================================
# Serialization Functions
# ============================================================================

def fast_json_dumps(obj: Any) -> str:
    """
    Fast JSON serialization for Python objects using Rust's serde_json.

    Benefits:
    - Releases Python GIL during serialization (better for concurrent workloads)
    - More memory efficient for large datasets
    - Similar performance to Python json.dumps for small datasets

    Args:
        obj: Python object to serialize (list, dict, primitives)

    Returns:
        JSON string

    Example::

        json_str = fast_json_dumps({"key": "value", "count": 42})
    """
    ...

def type_version_tag(cls: type) -> int:
    """CPython's version tag of ``cls`` (``tp_version_tag``), 0 when it has none.

    Reset for a class and its subclasses whenever a class attribute of it or of
    a base is set or deleted, or ``__bases__`` changes; never reused (#4400).
    """
    ...

def plain_digest(
    value: Any, budget: int, rows: bool = False
) -> Optional[Tuple[bytes, int, Optional[bytes]]]:
    """Native 16-byte content digest of plain data (#4325).

    ``(digest, nodes_used, row_digests)`` for an exact ``dict`` / ``list`` /
    ``tuple`` of exact ``str`` / ``int`` / ``float`` / ``bool`` / ``bytes`` /
    ``None`` within the depth cap and *budget* nodes; ``row_digests`` is 16
    bytes per item of a root list when *rows* is true. ``None`` for anything
    else. Keyed per process: never persist or compare across processes. Use
    ``djust.change_detection.native_digest``, which applies the switches.
    """
    ...

def structural_digest(
    value: Any,
    budget: int,
    rows: bool = False,
    identity_fn: Optional[Callable[[Any], Any]] = None,
) -> Optional[Tuple[bytes, int, bool, Optional[bytes]]]:
    """Full native 16-byte structural digest of any container (#4528).

    Walks ``dict`` / ``list`` / ``tuple`` / ``set`` / ``frozenset`` /
    subclasses / ``STATE_MARKER`` objects and all standard value leaves
    (``Decimal``, ``date``, ``datetime``, ``time``, ``timedelta``, ``UUID``,
    scalar subclasses, cycles, opaque objects via *identity_fn*) directly in
    Rust without allocating Python tuple trees. Returns
    ``(digest, nodes_used, is_plain, row_digests)`` or ``None`` when *budget*
    is exceeded or *value* is a non-container scalar root.
    """
    ...

def digest_row(
    value: Any,
    budget: int,
    identity_fn: Optional[Callable[[Any], Any]] = None,
) -> Optional[Tuple[bytes, int, bool]]:
    """Single-row 16-byte digest matching one slot of ``structural_digest(..., rows=True)`` (#4528)."""
    ...

def digest_list_rows(
    value: Any,
    budget: int,
    identity_fn: Optional[Callable[[Any], Any]] = None,
) -> Optional[Tuple[bytes, int, bytes, bytes, List[int]]]:
    """Single-pass per-row digest table for ``KeyedList`` initialization (#4528)."""
    ...

def combine_row_digests(row_digests: Union[bytes, bytearray]) -> Optional[bytes]:
    """Combine a flat 16-byte-per-row digest buffer into the root list 16-byte digest (#4528)."""
    ...

def render_shape_walk(
    html: str, unescape: Callable[[str], str]
) -> Optional[Tuple[str, List[List[int]], bool]]:
    """Native ``_render_digest`` shape walk of a rendered root (#4108).

    ``(shape, opaque_paths, client_owned)``, or ``None`` for unbalanced tags.
    *unescape* decodes character references (``html.unescape``). Use
    ``djust._render_digest.render_shape``, which memoizes and falls back to
    the Python walk.
    """
    ...

def digest_rows_changed(a: bytes, b: bytes) -> Optional[List[int]]:
    """Indices whose 16-byte row digests differ, or ``None`` on a length mismatch."""
    ...

def digest_rows_diff(a: bytes, b: bytes) -> Optional[Tuple[str, int, int, List[int]]]:
    """Classify two 16-byte-per-row digest buffers as ``replace``, ``insert``, or ``remove`` (#4528)."""
    ...

def _set_plain_digest_sabotage(mode: int) -> None:
    """Test-only: 1 hashes ``bool`` as ``int`` in ``plain_digest``; 0 restores."""
    ...

def extract_template_variables(template: str) -> Dict[str, List[str]]:
    """
    Extract all variable references from a template.

    Parses the template and returns a mapping of variable names to
    their attribute access paths (for JIT serialization).

    Args:
        template: Template source string

    Returns:
        Dictionary mapping variable names to list of attribute paths

    Example::

        vars = extract_template_variables("{{ user.name }}")
        # Returns: {"user": ["name"]}
    """
    ...

def extract_context_reads(
    template: str, template_dirs: List[str] = ..., template_name: Optional[str] = None
) -> Optional[List[str]]:
    """The context names ``template`` may read over its whole ``{% extends %}``
    chain (loaded from ``template_dirs``), or ``None`` when part of it may read
    any name: an include, a block or assignment tag, or a tag handler without
    ``READS_ONLY_ARGS`` (#4408). The page shell's state is prepared from it."""
    ...

def extract_item_key_only_reads(template: str) -> Dict[str, List[str]]:
    """The ``dictsort`` / ``regroup`` key paths nothing else in the template reads (#3919)."""
    ...

def extract_printed_item_key_reads(template: str) -> Dict[str, List[str]]:
    """The ``dictsort`` key paths something else in the template also reads (#4267)."""
    ...

def extract_own_reads(template: str) -> Dict[str, List[str]]:
    """The paths each context name reads itself, without a ``{% for %}`` loop
    variable's reads filed under its iterable (#4258)."""
    ...

def compute_template_hash(source: str) -> str:
    """
    Compute the canonical 8-hex template-source hash.

    The same hash drives both ``<!--dj-if id="if-<prefix>-N"-->``
    boundary marker IDs (Foundation 1 of #1358) and the per-template
    slot of the Redis state-backend cache key (#1362 section 1). Both
    consumers flow through the SAME ``template_hash_hex`` Rust helper,
    so they cannot drift.

    Args:
        source: Template source string (any size).

    Returns:
        8-character lowercase hex string. Same source ⇒ same hash;
        different sources ⇒ different hashes (collision rate ~1/4B).

    Example::

        compute_template_hash("<div>{{ x }}</div>")
        # Returns e.g. "42f47713"
    """
    ...

def crosses_as_encoded(obj: object) -> bool:
    """Does *obj* cross into the renderer as a ``Value::Encoded``? (#2477/#2489)

    ``Value::Encoded`` is the carrier that holds a Python object by facts
    MEASURED from it — ``str(o)``, ``repr(o)``, ``bool(o)``, ``len(o)``, its
    attributes and its items — rather than by its ``str()``. A ``set``, a
    ``dict_keys``, a ``complex`` and a ``__bool__``-False class all cross that
    way; a ``bytes``, a ``deque`` and anything with an integer ``__getitem__``
    are claimed by PyO3's sequence extraction first and cross as a
    ``Value::List``.

    Consulted by ``djust.serialization.normalize_django_value`` at its final
    fallback, so the LiveView path stops flattening what the conversion carries
    exactly. It RUNS the conversion rather than re-stating its gate, which is
    what keeps the two from drifting (#1646).

    Args:
        obj: Any Python object.

    Returns:
        True only if the conversion produces a ``Value::Encoded``.
    """
    ...

def crosses_as_encoded_by_conversion(obj: object) -> bool:
    """The same bit, decided by RUNNING the conversion (#2477/#2489).

    The reference :func:`crosses_as_encoded` is checked against, and NOT what
    production calls: converting an object eagerly walks its whole graph, which
    is work the render path never does and which overflowed the stack when the
    production predicate was written this way. Exposed so the differential in
    ``python/tests/test_opaque_collections_2477_2489.py`` is a real comparison
    rather than an assertion that the probe agrees with itself.
    """
    ...

MAX_CONVERSION_DEPTH: int
"""How deep the Python-to-``Value`` conversion recurses before an element
crosses as ``str(o)`` (#2624). Python's own recursion limit, 1000 — the depth
at which CPython itself refuses to ``repr``/``json.dumps`` a structure, and
well inside the 8 MiB (glibc) / 16 MiB (macOS) stack every real thread has."""

MAX_MD_NESTING: int
"""How many container elements (``<blockquote>``, ``<ul>``/``<ol>``, ``<li>``)
:func:`render_markdown` keeps open at once. A container that starts deeper is
rendered without its own tags; its content stays in place."""

def set_active_timezone(name: Optional[str] = None) -> bool:
    """Set the active render timezone for the CALLING THREAD (#2209).

    `name` is an IANA zone (`"America/New_York"`); `None` disables conversion,
    which is what `USE_TZ = False` wants. Returns False if the name is not a
    zone the bundled tz database knows, leaving the previous value in place.

    Thread-local rather than process-global because djust renders run in `sync_to_async` worker threads and two
    connections can have activated different zones. Mirrors Django, whose own
    `timezone._active` is a `Local()`. Applied per render by
    `RustBridgeMixin._apply_active_timezone`, not once at startup: a zone
    captured at `ready()` would miss every `timezone.activate()`.
    """

def active_timezone_name() -> Optional[str]:
    """The calling thread's active render timezone, or None."""

def set_number_format(
    decimal_sep: Optional[str] = None,
    thousand_sep: Optional[str] = None,
    grouping: Optional[List[int]] = None,
    use_grouping: bool = False,
    raw_decimal_sep: Optional[str] = None,
    raw_thousand_sep: Optional[str] = None,
    raw_grouping: Optional[List[int]] = None,
) -> None:
    """Set the CALLING THREAD's number format (#2221).

    `None` for `decimal_sep` disables localization. `grouping` is Django's
    `NUMBER_GROUPING` as a list — a scalar `3` arrives as `[3, 0]`, and Indian
    grouping is `[3, 2, 0]`; a `0` entry keeps the previous width.

    The `raw_*` triple is Django's `use_l10n=False` format (#2266) —
    `settings.DECIMAL_SEPARATOR` / `THOUSAND_SEPARATOR` / `NUMBER_GROUPING`
    read directly rather than through the active locale, which is what
    `floatformat`'s `u` suffix formats through. `None` clears it. There is no
    `raw_use_grouping`: that half never groups on its own, because Django's
    `use_grouping` is False whenever `use_l10n` is False; `floatformat`'s `g`
    supplies `force_grouping` at the call site.

    The parameters come from Python rather than being derived in Rust — the
    inverse of `set_active_timezone` above, and deliberate: locale formatting is
    defined by `django/conf/locale/*/formats.py`, so deriving it in Rust would
    fork Django's data instead of using it. Applied per render by
    `djust.render_env.apply_render_env`.
    """

def active_number_format() -> Optional[Tuple[str, str, List[int], bool]]:
    """`(decimal_sep, thousand_sep, grouping, use_grouping)`, or None."""

def active_unlocalized_number_format() -> Optional[Tuple[str, str, List[int], bool]]:
    """The `use_l10n=False` format (#2266), same shape as above, or None.

    Exposed so the Python side can ASSERT the second format reached Rust
    rather than assume it (#2017). Its `use_grouping` is always False.
    """

def resolve_relative_template_includes(source: str, template_name: str) -> str:
    """Resolve parsed literal relative includes against a template name."""
    ...

def clear_dj_model_fields_cache() -> None:
    """Forget every cached ``RustLiveView.dj_model_fields(cache=True)`` result."""

def set_dj_model_gate_shared(enabled: bool) -> None:
    """Let each new view's dj-model gate share the template walk (render caches on, #4363)."""

def dj_model_fields_from_template(
    template_source: str,
    template_dirs: Optional[List[str]] = None,
) -> List[str]:
    """
    Collect fields bound via static ``dj-model="<field>"`` from a raw template
    source string (and any ``{% include %}``d templates resolvable in
    ``template_dirs``).

    Module-level companion to :meth:`RustLiveView.dj_model_fields` for callers
    that have a template source but no live view — notably embedded
    ``{% live_render %}`` children. The immune source for the dj-model
    mass-assignment allowlist (CWE-915): values come from the parsed template
    AST's ``Node::Text`` literals (developer-authored template text), not the
    rendered output. A dynamic ``dj-model="{{ var }}"`` binding is NOT captured
    (fail-closed); a parse error or unresolvable include yields no fields for
    that branch (fail-closed).

    Args:
        template_source: Raw template source string.
        template_dirs: Search dirs for ``{% include %}`` resolution.

    Returns:
        Sorted, deduplicated list of bindable field names.
    """
    ...

def serialize_queryset(
    objects: List[Any],
    field_paths: List[str],
    all_row_cap: Optional[int] = None,
    keep_types: bool = False,
) -> List[Dict[str, Any]]:
    """
    Serialize Django QuerySet objects efficiently.

    Fast Rust-based serialization that prevents N+1 queries by
    pre-fetching related fields.

    Gated by the serialization floor (#2688). Every attribute read goes through
    ``djust.optimization.codegen.emittable_names`` — the same ONE authority the
    eager, sidecar and JIT-codegen channels call — so a denied name
    (``password``, ``is_superuser``, ``get_session_auth_hash``, any
    ``_``-prefixed name, anything in ``DJUST_SENSITIVE_FIELDS`` or a per-model
    ``djust_exclude_fields``) is simply ABSENT from the returned dicts even when
    *field_paths* names it. Callers must fall back to
    ``djust.serialization.normalize_django_value`` (itself gated) if this
    raises — never to an ungated read.

    Args:
        objects: List of Django model instances
        field_paths: List of field paths to serialize (e.g., ["id", "user.name"])
        all_row_cap: At most this many rows are read through a called ``all``
            (a related manager's ``.all``): a SQL ``LIMIT`` on an unevaluated
            QuerySet. ``None`` (the default for a direct call) reads every row;
            ``djust.mixins.jit`` passes ``DJUST_CONFIG['queryset_all_row_cap']``.
            A path ``X.all.count`` / ``X.all.exists`` / ``X.all.first`` /
            ``X.all.last`` -- ``all`` read only through QuerySet methods -- is
            shipped as ``{"count": n, ...}`` and never materializes the rows.
        keep_types: Keep a ``Decimal`` as it is instead of as text. For rows that are only rendered (``DjustTemplateBackend``); a
            LiveView's rows are sent to the client.

    Returns:
        List of dictionaries containing serialized objects

    Example::

        data = serialize_queryset(
            list(Article.objects.all()),
            ["id", "title", "author.name"]
        )
    """
    ...

def serialize_context(
    context: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Convert a context dict's values to JSON-compatible form.

    Nothing in djust's own render path calls this (the Python helper of the same
    name in ``djust.template.serialization`` is a different function). It takes
    exactly one argument; there is no ``field_paths`` parameter.

    Lists, tuples and dicts are walked; ``datetime`` / ``date`` / ``time`` become
    ISO strings, ``Decimal`` and ``UUID`` become strings, a ``QuerySet`` becomes a
    list, and any other object becomes ``str(obj)``. Two arms call into the value:

    - An object with a callable ``render`` is replaced by ``{"render": <result>}``.
    - A Django model becomes ``model_to_dict`` plus ``get_full_name``,
      ``get_short_name``, ``get_absolute_url`` and ``get_username`` as strings.

    Both calls follow the template rule: a callable carrying ``alters_data`` or
    ``do_not_call_in_templates`` is not called (a refused ``render`` falls back to
    ``str(obj)``; a refused ``get_*`` is left out). Every model field and method
    name also passes the serialization floor (``password``, ``is_superuser``,
    ``is_staff``, ``DJUST_SENSITIVE_FIELDS``, per-model allow and deny lists); if
    that gate is missing or raises the model is returned as ``str(obj)``; if the gate itself
    fails internally it permits no names, so the model ships as an empty dict (still no field
    leaves).

    The walk is bounded (#3814). A container, or a model row (class and primary key), that the
    walk is already inside of becomes ``str(obj)``, so a list that holds itself and a
    ``ManyToManyField("self")`` that comes back to where it started end at the first return;
    nesting past 128 levels (a chain of distinct rows) becomes ``str(obj)`` too. A ``render()``
    that returns something other than a ``str`` falls back to ``str(obj)``.

    Args:
        context: Template context dictionary

    Returns:
        Serialized context dictionary
    """
    ...

# ============================================================================
# Model Serialization (N+1 Prevention)
# ============================================================================

def serialize_models_fast(
    models: List[Any],
    fields: List[str],
) -> List[Dict[str, Any]]:
    """
    Fast serialization of Django model instances.

    Optimized Rust-based serialization for lists of Django model instances.

    Args:
        models: List of Django model instances
        fields: List of field names to serialize

    Returns:
        List of dictionaries containing serialized models
    """
    ...

def serialize_models_to_list(
    models: List[Any],
    fields: List[str],
) -> List[List[Any]]:
    """
    Serialize Django models to list of lists (table format).

    Similar to serialize_models_fast but returns data in tabular format
    instead of list of dicts.

    Args:
        models: List of Django model instances
        fields: List of field names to serialize

    Returns:
        List of lists containing serialized field values
    """
    ...

# ============================================================================
# `{% load %}` library loader (#2547)
# ============================================================================

def register_library_loader(callable: Callable[[List[str]], None]) -> None:
    """
    Install the parser's ``{% load %}`` hook.

    ``callable(args)`` receives the tag's arguments exactly as written
    (``["static"]``, ``["a", "b"]``, ``["echo", "from", "testtags"]``) at
    PARSE time — for every parse, including ``{% include %}``d and
    ``{% extends %}``ed files — and registers the named library's tags and
    filters before the parser reaches them. An exception it raises (Django's
    ``TemplateSyntaxError`` for an unknown library) crosses the parse whole.
    ``djust.template_libraries.install_loader`` is the framework's caller.
    """
    ...

def register_raw_block_tag_handler(tag_name: str, end_tag: str, handler: Any) -> None: ...
def unregister_raw_block_tag_handler(tag_name: str) -> bool: ...
def has_raw_block_tag_handler(tag_name: str) -> bool: ...
def raw_block_end_tag(name: str) -> str | None: ...
def clear_raw_block_tag_handlers() -> None: ...
def register_translator(
    callable: Callable[[str], str],
    format_resolver: Optional[Callable[..., str]] = None,
    default_timezone_resolver: Optional[Callable[[], str]] = None,
) -> None: ...
def clear_translator() -> None: ...
def arm_scope_tags(names: List[str]) -> None: ...
def register_language_scope_hooks(
    enter: Callable[[str], Any], exit: Callable[[Any], None]
) -> None: ...
def register_timezone_scope_hooks(
    enter: Callable[[str], Any], exit: Callable[[Any], None]
) -> None: ...
def clear_library_loader() -> None:
    """Remove the ``{% load %}`` hook; ``{% load %}`` is a no-op again."""
    ...

def has_library_loader() -> bool:
    """Is a ``{% load %}`` hook installed?"""
    ...

# ============================================================================
# Template Tag Handler Registry
# ============================================================================

def register_tag_handler(tag_name: str, handler: Any) -> None:
    """
    Register a custom template tag handler.

    Allows registering Python handlers for custom inline template tags
    like {% url %}, {% static %}, etc.

    Args:
        tag_name: Name of the tag (e.g., "url", "static")
        handler: Python object with a ``render(args, context)`` method.
            A bare function is rejected with
            ``TypeError: Handler must have a 'render' method``.
            ``args`` holds the tag's arguments ALREADY RESOLVED against the
            context -- ``{% custom p %}`` with ``p="<b>hi</b>"`` arrives as
            ``args == ['<b>hi</b>']``, not as ``['p']``.

    Inline and block handlers may optionally implement
    ``validate_at_parse(args)``. It receives the original argument tokens at
    template compilation, before any context resolution or rendering, and
    may raise to reject invalid syntax. It must not render application code.
    Django library bridges use this hook to run Django's argument validation.

    An INLINE handler may also implement ``rewrite_args_at_parse(args) ->
    list[str]`` (#3664). It receives the same original tokens, once, at
    compilation, and returns the argument list the tag keeps; raising refuses
    the template. It exists for the one distinction a handler cannot recover
    after resolution: a positional operand and a keyword one are both just
    text by then (``{% tag v %}`` with ``v = "k=v"`` looks like the keyword
    ``k``). djust's own components use it to name positional operands after
    the Python tag's parameters (``djust._positional_args``). A handler
    without the method gets its tokens unchanged.

    The return value is ESCAPED unless it is already HTML (#2379), mirroring
    Django's ``SimpleNode.render``, which runs ``conditional_escape`` over a
    ``simple_tag``'s return unless it carries ``__html__``. Return a plain
    ``str`` for text; wrap markup you have made safe yourself in
    ``mark_safe`` (or return any object exposing ``__html__``).

    Example::

        from django.utils.html import escape
        from django.utils.safestring import mark_safe

        class CustomTagHandler:
            def render(self, args, context):
                name = args[0] if args else ""
                return mark_safe(f"<custom>{escape(name)}</custom>")

        register_tag_handler("custom", CustomTagHandler())
    """
    ...

def has_tag_handler(tag_name: str) -> bool:
    """
    Check if a tag handler is registered.

    Args:
        tag_name: Name of the tag to check

    Returns:
        True if a handler is registered for this tag
    """
    ...

def get_registered_tags() -> List[str]:
    """
    Get list of all registered tag names.

    Returns:
        List of registered tag names
    """
    ...

def unregister_tag_handler(tag_name: str) -> None:
    """
    Unregister a template tag handler.

    Args:
        tag_name: Name of the tag to unregister
    """
    ...

def clear_tag_handlers() -> None:
    """
    Clear all registered tag handlers.
    """
    ...

def register_block_tag_handler(tag_name: str, end_tag: str, handler: Any) -> None:
    """
    Register a Python block tag handler for a custom template block tag.

    Block tags wrap content like ``{% modal %}...{% endmodal %}``.
    The handler receives the pre-rendered HTML of the block body.

    Args:
        tag_name: Opening tag name (e.g., "modal", "card")
        end_tag: Closing tag name (e.g., "endmodal", "endcard")
        handler: Python object with ``render(args, content, context)`` method

    Known constraints:

    * **No parent-tag propagation** (issue #804). A block tag handler
      whose children include another block tag handler receives the
      inner tag's output as a pre-rendered HTML string embedded in
      ``content``; the inner handler is NOT informed that it is nested
      inside a parent handler. If your outer tag needs to know about
      nesting (e.g. to emit different markup when inside a ``<table>``
      wrapper tag), stash the hint on ``context`` in the outer handler
      and read it back in the inner handler rather than relying on
      automatic propagation. Future enhancement tracked in issue #804.

    * **No loader access in handlers** (issue #803). Block handlers
      currently cannot call ``{% render_template name=... %}``-style
      template loads. The ``FilesystemTemplateLoader`` is not exposed
      through the Rust-to-Python bridge. Workaround: pre-render the
      child template in your view and pass the result via context.
    """
    ...

def dj_model_recording_active() -> bool:
    """Whether a view render on this thread is recording its dj-model bindings."""
    ...

def record_dj_model_bindings(fields: List[str]) -> None:
    """Add the template-text dj-model bindings a raw-block handler declaring
    ``EMITS_BODY`` rendered to the active recording (no-op without one)."""
    ...

def block_tag_handler_emits_body(tag_name: str) -> bool:
    """Whether the block (or raw-block) tag handler for ``tag_name`` declared ``EMITS_BODY``.

    Such a handler always emits its rendered body, so ``dj-model`` bindings
    in the body count toward the view's write allowlist. False for an
    unknown tag.
    """
    ...

def has_block_tag_handler(tag_name: str) -> bool:
    """
    Check if a block tag handler is registered for the given tag name.

    Args:
        tag_name: Tag name to check

    Returns:
        True if a block handler is registered
    """
    ...

def unregister_block_tag_handler(tag_name: str) -> bool:
    """
    Unregister a block tag handler.

    Args:
        tag_name: Name of the tag to unregister

    Returns:
        True if a handler was removed
    """
    ...

def clear_block_tag_handlers() -> None:
    """
    Clear all registered block tag handlers (primarily for testing).
    """
    ...

def register_assign_tag_handler(tag_name: str, handler: Any) -> None:
    """
    Register a Python assign-tag handler for a context-mutating template tag.

    Unlike ``register_tag_handler`` (emits HTML) and
    ``register_block_tag_handler`` (wraps content), an assign tag
    returns a ``dict[str, Any]`` whose keys are merged into the
    template context for subsequent sibling nodes. No HTML is emitted.

    Args:
        tag_name: Tag name (e.g., "assign_slot")
        handler: Python object with ``render(args, context)`` method
            returning a ``dict[str, Any]``
    """
    ...

def has_assign_tag_handler(tag_name: str) -> bool:
    """Check if an assign tag handler is registered for the given name."""
    ...

def unregister_assign_tag_handler(tag_name: str) -> bool:
    """Unregister an assign tag handler. Returns True if one was removed."""
    ...

def clear_assign_tag_handlers() -> None:
    """Clear all registered assign tag handlers (primarily for testing)."""
    ...

# ============================================================================
# Custom Filter Registry (project-defined ``@register.filter``)
# ============================================================================

def register_custom_filter(
    name: str,
    callable: Any,
    is_safe: bool = False,
    needs_autoescape: bool = False,
    item_key: bool = False,
) -> None:
    """Register a project-defined custom template filter (#1121).

    Bridges Django's ``@register.filter`` callables into the Rust
    template engine. The Rust renderer's filter dispatch consults this
    registry when its built-in match falls through.

    Most callers use the higher-level
    :func:`djust.template_filters.register_django_filter` (single
    filter) or :func:`djust.template_filters.bootstrap_django_filters`
    (walk every registered Django Library).

    Args:
        name: Filter name as used in templates (``{{ x|name }}``).
        callable: Django filter callable (``(value, arg=None) -> str``).
        is_safe: Django ``filter.is_safe`` attribute — when True, a
            SafeData INPUT stays safe through the filter (Django's
            ``is_safe and isinstance(obj, SafeData)`` rule, #2548). Unsafe
            input is still escaped; a filter that produces markup must
            return ``mark_safe(...)``/``format_html(...)`` itself.
        needs_autoescape: Django ``filter.needs_autoescape`` attribute —
            when True, ``autoescape=True`` is passed as a kwarg.
        item_key: the filter's ``djust_item_key`` opt-in (#3920) — when True,
            its QUOTED argument names a field read off each item, so the
            variable extractor files that field on the list (like ``dictsort``).
    """
    ...

def unregister_custom_filter(name: str) -> bool:
    """Unregister a custom filter. Returns True if a filter was removed."""
    ...

def has_custom_filter(name: str) -> bool:
    """Check if a custom filter is registered."""
    ...

def clear_custom_filters() -> None:
    """Clear all registered custom filters (primarily for tests)."""
    ...

def get_registered_custom_filters() -> List[str]:
    """Return the names of all registered custom filters."""
    ...

# ============================================================================
# Render environment
# ============================================================================

class RenderEnv:
    """
    The render environment as a value (ADR-029, #2741): what
    ``djust.render_env.apply_render_env`` pushed into the thread-local cells.
    ``capture()`` snapshots the calling thread's; the getters exist so a test
    can assert what was captured rather than assume it. Passed to
    ``RustLiveView.set_render_env`` and ``render_template(render_env=...)``.
    """

    @staticmethod
    def capture() -> "RenderEnv":
        """Snapshot the calling thread's render cells."""
        ...

    @property
    def timezone(self) -> Optional[str]: ...
    @property
    def number_format(self) -> Optional[Tuple[str, str, List[int], bool]]: ...
    @property
    def unlocalized_number_format(self) -> Optional[Tuple[str, str, List[int], bool]]: ...

# ============================================================================
# RustLiveView Backend
# ============================================================================

class SharedRender:
    """One view's rendered template, for another view of the same class to diff."""

    @property
    def html(self) -> str: ...

class RustLiveView:
    """
    Rust-backed LiveView component for high-performance rendering.

    Manages state and rendering using Rust's template engine and
    virtual DOM diffing.
    """

    def __init__(
        self,
        template_source: str,
        template_dirs: Optional[List[str]] = None,
    ) -> None:
        """
        Create a new RustLiveView backend.

        Args:
            template_source: The template source string
            template_dirs: Optional list of template directories for {% include %}
        """
        ...

    def set_authenticated_partial_root(self, enabled: bool) -> None: ...
    def authenticated_partial_root(self) -> bool: ...
    def potential_authenticated_partial_root(self) -> bool: ...
    def set_authenticated_view_path(self, path: str) -> None: ...
    def set_template_origin(self, origin: Optional[str]) -> None: ...
    def set_template_dirs(self, dirs: List[str]) -> None:
        """
        Set template directories for {% include %} tag support.

        Args:
            dirs: List of template directory paths
        """
        ...

    def capture_render_env(self) -> None:
        """
        Snapshot the CALLING thread's render environment onto this view
        (ADR-029, #2741) — the timezone, number formats and ADR-027 flag
        ``djust.render_env.apply_render_env`` just pushed. Every render entry
        then installs it, on whatever thread the render runs, under a guard
        that restores the previous cell values afterwards.
        """
        ...

    def set_render_env(self, env: Optional["RenderEnv"]) -> None:
        """Set (or clear, with ``None``) this view's render environment."""
        ...

    def render_env(self) -> Optional["RenderEnv"]:
        """This view's captured render environment, or ``None``."""
        ...

    def set_dj_if_id_namespace(self, namespace: str) -> None:
        """
        Namespace this view's ``<!--dj-if id=...-->`` marker ids (#2686).

        Marker ids are ``if-<template-source-hash>-<ordinal>``, so two renders
        of one source emit the same ids. When a parent composes several — two
        ``template_name`` LiveComponent instances of one class, each on its own
        RustLiveView with the ordinal restarting at 0 — the duplicate ids make
        the client resolve subtree patches onto the FIRST match. A namespace
        appends a segment: ``if-<hash>-<ordinal>-<namespace>`` (any ``{% for %}``
        loop path follows it).

        Must be stable for the instance across renders (the client keys DOM
        subtrees on these ids). Input outside ``[A-Za-z0-9_]`` is refused
        rather than escaped — the value is interpolated raw into an HTML
        comment (#2529).

        Args:
            namespace: Instance namespace, ``[A-Za-z0-9_]*``
        """
        ...

    def dj_if_id_namespace(self) -> str:
        """This view's dj-if id namespace (#2686); empty when unset."""
        ...

    def set_state(self, key: str, value: Any) -> None:
        """
        Set a single state variable.

        Args:
            key: State variable name
            value: State variable value
        """
        ...

    def update_state(self, updates: Dict[str, Any]) -> None:
        """
        Update state with multiple variables.

        Args:
            updates: Dictionary of state updates
        """
        ...

    def update_state_items(self, key: str, indices: List[int], values: List[Any]) -> bool:
        """Replace items of the list under ``key`` in place; False (nothing changed) if it cannot."""
        ...

    def apply_list_deltas(self, key: str, ops: List[Tuple[Any, ...]]) -> bool:
        """Apply ordered ``replace``/``insert``/``remove`` row deltas to list ``key`` (#4528)."""
        ...
    def set_loop_item_store_enabled(self, enabled: bool) -> None:
        """Switch the index-keyed per-item loop store (#4325); on by default."""
        ...
    def loop_item_store_enabled(self) -> bool: ...
    def loop_item_store_hits(self) -> int: ...
    def loop_item_store_misses(self) -> int: ...
    def _set_loop_item_store_sabotage(self, mode: int) -> None: ...
    def set_loop_item_store_nested(self, enabled: bool) -> None: ...
    def loop_item_store_nested(self) -> bool: ...
    def retain_state_keys(self, keys: List[str]) -> List[str]:
        """
        Drop every state key absent from ``keys`` and return the removed keys.

        ``update_state`` merges and never removes (#2564); the bridge calls
        this with the FULL context's keys before every ``update_state`` so a
        key the context stopped carrying stops rendering. Removal revokes the
        removed keys' safe grants (#2300). The caller adds the returned keys
        to ``set_changed_keys`` so a partial render re-renders their regions.

        Args:
            keys: The keys to KEEP (the full context, plus static assigns)

        Returns:
            The keys that were removed
        """
        ...

    def mark_safe_keys(self, keys: List[str]) -> None:
        """
        Mark context keys as safe (skip auto-escaping).

        Called from Python when SafeString values are detected.

        Args:
            keys: List of context keys to mark as safe
        """
        ...

    def set_render_handles(self, values: Dict[str, Any]) -> None:
        """Attach the render-time handle overlay (#3936,
        ``DJUST_CONFIG["state_models_as_handles"]``): floored model handles
        bound above the state for each render. Called on every sync; an empty
        dict clears it."""
        ...
    def has_render_handles(self) -> bool:
        """Whether a render-time handle overlay is attached (#3936)."""
        ...
    def set_raw_py_values(self, values: Dict[str, Any]) -> None:
        """
        Attach raw Python objects for ``getattr``-fallback lookups.

        Called from ``_sync_state_to_rust`` to pass through Django
        model instances (and other non-JSON-serializable context
        values) so the Rust template engine can resolve expressions
        like ``{{ user.username }}`` via ``getattr`` when the value
        is not present in the JSON-serialized state.

        An empty dict clears any previously-attached sidecar.

        Args:
            values: Mapping of top-level context name -> Python object
        """
        ...

    def update_template(self, new_template_source: str) -> None:
        """
        Update the template source while preserving VDOM state.

        Allows dynamic templates to change without losing diffing capability.

        Args:
            new_template_source: New template source string
        """
        ...

    def template_hash(self) -> str:
        """
        Return the canonical 8-hex template-source hash for this view.

        Same hash powers the ``<!--dj-if id="if-<prefix>-N"-->`` boundary
        marker IDs and the per-template slot of the state-backend cache
        key (#1362 section 1). Cf. :func:`compute_template_hash` for the
        module-level entry point used by callers that don't have a view
        instance yet.

        Returns:
            8 lowercase hex chars; stable across re-renders of the same
            ``template_source``.
        """
        ...

    def dj_model_fields(self, cache: bool = False) -> List[str]:
        """
        Return the fields bound via static ``dj-model="<field>"`` in this
        view's CURRENT template source (and any ``{% include %}``d templates).

        With ``cache=True`` a successful walk is kept process-wide, keyed by
        the exact template source and directories; pass it only while
        templates are cached (DEBUG off). :func:`clear_dj_model_fields_cache`
        forgets every entry.

        The immune source for the dj-model mass-assignment allowlist
        (CWE-915): values come from the parsed template AST's ``Node::Text``
        literals — developer-authored template text that attacker data can
        never reach (it flows only through ``{{ }}`` ``Node::Variable``
        substitution). A dynamic ``dj-model="{{ var }}"`` binding is NOT
        captured (fail-closed). Cf. :func:`dj_model_fields_from_template` for
        the module-level entry point used by callers (embedded children) that
        have a template source but no view instance.

        Returns:
            Sorted, deduplicated list of bindable field names.
        """
        ...

    def writable_dj_model_fields(self, cache: bool = False) -> List[str]:
        """
        The dj-model fields a client may write for this view's current state:
        the static bindings of :meth:`dj_model_fields` that the state renders.

        Bindings on always-rendered paths are granted outright; a binding in an
        ``{% if %}``/``{% for %}`` branch, a custom block tag, an include or a
        lazy site is granted only when a bindings-only render of the current
        state emits it from template text (inline custom tags are not executed
        and no render cache changes). Rendered data never adds a field. In
        authenticated partial-root mode, the committed page's
        provenance-checked fields. ``cache`` as for :meth:`dj_model_fields`.
        """
        ...

    def clear_fragment_cache(self) -> None:
        """
        Clear the partial-render fragment cache, forcing the next render to
        do a full collecting render.

        Keeps ``last_vdom`` intact so the diff baseline is preserved. Used by
        the partial-render correctness harness in tests to produce a control
        output for byte-equality comparison.
        """
        ...

    def get_state(self) -> Dict[str, Any]:
        """
        Get current state.

        Returns:
            Dictionary containing current state
        """
        ...

    def render(self) -> str:
        """
        Render the template and return HTML.

        Returns:
            Rendered HTML string
        """
        ...

    def render_page_root(self) -> str:
        """``render()`` for a page load whose diff baseline follows (#4397).

        Before the first diff, keeps the per-node output so the next
        ``render_with_diff()`` re-renders only the nodes whose keys the state
        sync in between names.
        """
        ...

    def render_full_provenance(
        self,
    ) -> Tuple[str, List[Tuple[int, int]], List[Tuple[int, int, int, str]]]: ...
    def prepare_authenticated_page(
        self,
    ) -> Tuple[
        str, List[Tuple[int, int]], List[Tuple[int, int, int, str]], Optional[Tuple[int, int]]
    ]: ...
    def prepare_owned_diff(
        self, previous_owned_ids: List[str]
    ) -> Tuple[
        str, Optional[str], int, Tuple[List[Tuple[str, str]], List[Tuple[str, str]], List[str]]
    ]: ...
    def commit_owned_diff(self, expected_version: int) -> None: ...
    def prepared_page_has_root(self) -> bool: ...
    def prepared_page_root_spans(self) -> List[Tuple[int, int]]: ...
    def validate_prepared_page(self, html: str, spans: List[Tuple[int, int]]) -> None: ...
    def render_full_root_provenance(
        self,
    ) -> Tuple[
        str, List[Tuple[int, int]], List[Tuple[int, int, int, str]], List[Tuple[int, int]]
    ]: ...
    def discard_authenticated_page(self) -> None: ...
    def commit_authenticated_page(self) -> Tuple[str, Optional[str], int]: ...
    def render_with_provenance(self) -> Tuple[str, List[Tuple[int, int]]]:
        """Render HTML and result-local, disjoint authored UTF-8 intervals."""
        ...

    def forget_fragments(self) -> None:
        """Render every node again next time, keeping the diff baseline and the last HTML."""
        ...

    def shared_render(self) -> Optional[SharedRender]:
        """The last render's template output, or None when there is none to hand on."""
        ...

    def idle_seconds(self) -> Optional[float]:
        """
        Seconds since the first call that found the page as it is now, or None
        when ``sleep`` has nothing to do (asleep, not rendered, too small).
        """
        ...

    def sleep(self, min_bytes: int) -> bool:
        """
        Pack the rendered tree and drop the render caches. The next call that
        needs the tree unpacks it, and that render is a full one. False, with
        nothing changed, when it packs to fewer than ``min_bytes``.
        """
        ...

    def sleeping(self) -> bool:
        """Whether ``sleep`` packed the tree and nothing has needed it since."""
        ...

    def supply_render(self, render: SharedRender) -> None:
        """
        Have the next ``render_with_diff`` diff ``render`` against this view's
        own page instead of rendering the template. The state is untouched:
        sync all of it before the render after that one.
        """
        ...

    def render_with_diff(self) -> Tuple[str, Optional[str], int]:
        """
        Render and compute diff from last render.

        Returns:
            Tuple of (html, patches_json, version)
        """
        ...

    def set_defer_html(self, defer: bool) -> None:
        """Leave the page unserialized (``""``) on a render that produced patches."""
        ...

    def html_deferred(self) -> bool:
        """Whether the last render left its page unserialized."""
        ...

    def committed_html(self, version: int) -> Optional[str]:
        """The page of the tree committed at ``version``; ``None`` once a later
        render moved the view on."""
        ...

    def baseline_epoch(self) -> int:
        """A process-unique stamp of the current diff baseline: a new value on
        every render, commit or reset (``_snapshot_reuse``)."""
        ...

    def release_baseline(self) -> None:
        """
        Drop the diff baseline (rendered tree, last HTML, render caches) and keep
        the version counter (``static_render``, #3626).

        The next ``render_with_diff`` returns full HTML and no patches; its
        version is the next one in sequence, unlike after ``reset``. The state
        is kept (``retain_state_keys([])`` clears it).
        """
        ...

    def serialize_msgpack(self) -> bytes:
        """
        Serialize the view state to MessagePack bytes (with embedded timestamp).

        The compact binary form (~30-40% smaller than JSON) used by the state
        backends (``djust.state_backends.memory`` / ``redis``) to persist a view
        across requests. The current timestamp is embedded for session-age
        tracking (see :meth:`get_timestamp`).

        Returns:
            ``bytes`` containing the serialized state plus timestamp.
        """
        ...

    @staticmethod
    def deserialize_msgpack(data: bytes) -> "RustLiveView":
        """
        Reconstruct a ``RustLiveView`` from bytes produced by
        :meth:`serialize_msgpack`.

        Args:
            data: ``bytes`` containing MessagePack data.

        Returns:
            A ``RustLiveView`` instance with restored state.
        """
        ...

    def get_timestamp(self) -> float:
        """
        Return the Unix timestamp (seconds since epoch) embedded when this view
        was last serialized via :meth:`serialize_msgpack`.

        Returns:
            ``float`` Unix timestamp; ``0`` for a never-serialized view.
        """
        ...

# ============================================================================
# Module Exports
# ============================================================================

__all__ = [
    # Core rendering
    "render_template",
    "render_template_with_dirs",
    "compile_template",
    "CompiledTemplate",
    "TemplateObject",
    "LazyBlock",
    "SharedRender",
    "template_cache_contains",
    "registry_generation",
    "new_registry_namespace",
    "registry_entry_is_local",
    "current_registry_namespace",
    "release_registry_namespace",
    "set_registry_namespace",
    "template_compiled_at_generation",
    "render_markdown",
    "diff_html",
    # Change detection (#4325, #4528)
    "plain_digest",
    "structural_digest",
    "digest_row",
    "digest_list_rows",
    "combine_row_digests",
    "digest_rows_changed",
    "digest_rows_diff",
    "render_shape_walk",
    "type_version_tag",
    "MAX_VDOM_DEPTH",
    "WALK_FLOOR_COVERS_FORMS",
    "collapse_inter_tag_whitespace",
    "inter_tag_whitespace_edits",
    "authored_lazy_elements",
    "normalize_provenance_whitespace",
    "fold_html_whitespace",
    "fold_html_whitespace_edits",
    "strip_html_comments_and_whitespace",
    "collapse_provenance_whitespace",
    "lazy_authority_spans",
    "root_content_range",
    "root_element_span",
    "dj_root_stamp_offsets",
    "template_needs_provenance",
    "template_needs_authenticated_partial_root",
    "child_wrapper_opening_end",
    "set_deferred_child_scope",
    "child_render_regions",
    "authenticated_root_shell",
    "resolve_template_inheritance",
    "resolve_relative_template_includes",
    # Serialization
    "fast_json_dumps",
    "extract_context_reads",
    "extract_template_variables",
    "extract_item_key_only_reads",
    "extract_printed_item_key_reads",
    "extract_own_reads",
    "compute_template_hash",
    "crosses_as_encoded",
    "crosses_as_encoded_by_conversion",
    "MAX_CONVERSION_DEPTH",
    "MAX_MD_NESTING",
    "dj_model_fields_from_template",
    "clear_dj_model_fields_cache",
    "set_dj_model_gate_shared",
    "serialize_queryset",
    "serialize_context",
    "serialize_models_fast",
    "serialize_models_to_list",
    # Tag handlers (inline)
    "register_library_loader",
    "clear_library_loader",
    "has_library_loader",
    # Raw-block handlers, the `_("…")` translator, and the scope hooks (#2558)
    "register_raw_block_tag_handler",
    "unregister_raw_block_tag_handler",
    "has_raw_block_tag_handler",
    "raw_block_end_tag",
    "clear_raw_block_tag_handlers",
    "register_translator",
    "clear_translator",
    "arm_scope_tags",
    "register_language_scope_hooks",
    "register_timezone_scope_hooks",
    "register_tag_handler",
    "has_tag_handler",
    "get_registered_tags",
    "unregister_tag_handler",
    "clear_tag_handlers",
    # Block tag handlers
    "register_block_tag_handler",
    "has_block_tag_handler",
    "block_tag_handler_emits_body",
    "dj_model_recording_active",
    "record_dj_model_bindings",
    "unregister_block_tag_handler",
    "clear_block_tag_handlers",
    # Assign tag handlers (context-mutating)
    "register_assign_tag_handler",
    "has_assign_tag_handler",
    "unregister_assign_tag_handler",
    "clear_assign_tag_handlers",
    # Custom filter registry (project-defined ``@register.filter``)
    "register_custom_filter",
    "unregister_custom_filter",
    "has_custom_filter",
    "clear_custom_filters",
    "get_registered_custom_filters",
    # Render environment (ADR-029)
    "RenderEnv",
    # LiveView backend
    "RustLiveView",
    "set_active_timezone",
    "active_timezone_name",
    "set_number_format",
    "active_number_format",
    "active_unlocalized_number_format",
]

def new_registry_namespace() -> int: ...
def set_registry_namespace(namespace: int) -> int: ...
def release_registry_namespace(namespace: int) -> None:
    """Release caches and handlers for a retired nonzero backend namespace."""
    ...

def current_registry_namespace() -> int:
    """Internal active template registry namespace."""
    ...

def registry_entry_is_local(name: str, kind: str) -> bool:
    """Internal probe distinguishing engine bindings from global fallbacks."""
    ...
