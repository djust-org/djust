"""The reviewed baseline of the safe-markup taint guard outside ``djust.theming`` (#3774).

``scripts/lib/safe_markup_taint.py`` follows a value through ONE function to ``mark_safe`` /
``SafeString`` / the format string of ``format_html`` and, since #3820, to the two wrappers around
``mark_safe`` (``_safe``, ``djust._html.safe_html``). Over ``python/djust`` (tests and
``djust/theming`` excluded; theming has its own, empty, list in ``test_safe_markup_guard_3766.py``)
the first guard flagged 125 sites and #3774 read each one (96 sinks in 93 functions kept, 29 re-sourced).
With the wrappers as sinks the same guard flagged 199 sinks; #3820 taught it the flow of a name, the
narrowing of a membership test, the project's own escapers, class tables and the helpers a file
defines, and what it still flags (every entry below) is what a person had to read.

Every entry is a ``(path, function)`` pair, the number of flagged sinks in that function, the
reason the sinks are safe (what escapes or validates which value), and EVIDENCE: ``(path,
literal)`` pairs that must still appear as live code in their scope (the audited function itself,
or the named function or file; comments, docstrings, dead strings, ``if False:`` branches, code
after a ``return`` and nested ``def``s nothing reads do not count, see ``_dead_statements``). The test
(``python/tests/test_safe_markup_audit_3774.py``) fails when

* a site is flagged that has no entry (a new interpolated ``mark_safe``: classify it);
* a function has MORE sinks than audited (a sink was added to an audited function);
* an entry has no site any more, or a different number (delete or update it);
* an entry has no reason, or no evidence, or evidence that is no longer live code in its scope.

The guard is name-based and nearly single-function (see its docstring), so "audited" means a person
traced each flagged value to its source, not that the guard proved it. An entry whose function the
guard can now prove is DELETED, not kept: the guard is the check (56 entries went that way in #3820).

What this baseline can NOT see: an audited function is judged by its sink COUNT, so replacing an
escaped value with a raw one INSIDE an audited function leaves the guard exactly as flagged as it was.
That regression is what ``TestPayloadSweep`` is for; the baseline notices it only when the removed
line is one of the pinned evidence literals (``RibbonNode``'s ``e_text`` is not, and removing it fails only the sweep). The table in
``docs/internal/mark-safe-audit-3774.md`` is generated from this file by
``scripts/lib/safe_markup_audit.py --table`` (it resolves every evidence literal to a line).

Verdict codes: ``S`` safe (inputs are constants, escaped or validated). No ``U`` (unescaped raw
value reaching the markup) and no ``N`` (needs a decision) site was found in this list: every site was
read and traced by a person, which is not a proof that none exists (#3850). The one
``U`` the audit found, ``live_input``'s attribute NAME (``event=`` becomes ``dj-...`` unescaped),
was fixed in ``djust._html.attr_name`` rather than allowlisted, and the ``N`` items were filed
as their own issues: #3818 (live_input passthrough policy), #3819 (raw-markup slots), and #3820 (teaching the guard
so this list can shrink). #3818 and #3819 are decided and fixed (``djust._attr_policy``; the
``live_render`` placeholder follows Django's escaping rule; the route map is script-escaped), so those
entries cite the fix rather than a verdict N.

Refs #3774, #3766, #3775, #3820, #1859, #1468.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PKG = "python/djust/"
TT = PKG + "components/templatetags/"
OV = TT + "_overlays.py"
IN = TT + "_inputs.py"
LA = TT + "_layout.py"
DD = TT + "_data_display.py"
WF = TT + "_workflows.py"
CO = TT + "_core_helpers.py"
ADV = TT + "_advanced.py"
CH = TT + "_charts.py"
FM = TT + "_forms.py"
UT = PKG + "components/utils.py"
LT = PKG + "templatetags/live_tags.py"
PWA = PKG + "templatetags/djust_pwa.py"
HTML = PKG + "_html.py"
RH = PKG + "components/rust_handlers.py"
DT = TT + "_dev_tools.py"
JS = PKG + "js.py"

#: ``(path, literal)`` or ``(path, literal, scope)``. The literal must appear in the CODE (comments
#: and docstrings do not count) of its scope: by default the audited function itself when ``path``
#: is the audited function's file, else the whole file; a third element names a dotted function or
#: class in ``path`` (or ``"<module>"``) that holds it. At least one literal per entry must be in the
#: audited function's own body.
Evidence = tuple


@dataclass(frozen=True)
class Audit:
    sites: int
    reason: str
    evidence: tuple[Evidence, ...]
    #: Non-empty when the payload sweep cannot reach the sink: why not. Such an entry is held to
    #: the claim (the test fails if the sweep DOES reach it).
    unreached: str = ""


def S(sites: int, reason: str, *evidence: Evidence, unreached: str = "") -> Audit:
    return Audit(sites, reason, evidence, unreached)


# Evidence shared by many entries: the helper that vouches for a value.
SAFE_URL = (UT, "def safe_url(value: Any) -> str:")
URL_ATTR = (UT, "def url_attr(value: Any, *, image: bool = False, honor_safe: bool = True) -> str:")
CSS_COLOR = (UT, 'def safe_css_color(value: Any, default: str = "") -> str:')
CSS_LENGTH = (UT, 'def safe_css_length(value: Any, default: str = "") -> str:')
RICH_HTML = (UT, "def rich_html(value: Any) -> str:")
INTERP = (UT, 'return f"#{r:02x}{g:02x}{b:02x}"')
CE_IMPORT = "from django.utils.html import conditional_escape"

#: ``(path, function) -> Audit``
AUDITED: dict[tuple[str, str], Audit] = {
    (PKG + "components/base.py", "Component.asset_tags"): S(
        1,
        "joins djust.assets.tags.asset_tags() results, which are format_html SafeStrings",
        (PKG + "components/base.py", "from djust.assets.tags import asset_tags"),
        (PKG + "assets/tags.py", "def asset_tags(name: str, variant: str | None = None"),
    ),
    (PKG + "components/icons.py", "render_icon"): S(
        1,
        "class names are the constant size label plus html.escape(custom_class); every extra attribute VALUE is html.escape'd and every extra attribute NAME is checked by attr_name (before #3774 the name was only html.escape'd, which cannot make a name safe: `x onfocus=alert(1) y` rendered a live handler; fixed, python/tests/test_attr_name_injection_3774.py); since #3818 the extra attributes first pass djust._attr_policy.passthrough_attrs (an on* name is refused with ValueError, a URL the allowlist rejects renders `#`); px is int(); svg_inner is the bundled / DJUST_COMPONENTS_ICON_SETS (developer settings) markup keyed by name, never the caller's text",
        (PKG + "components/icons.py", "classes.append(_html.escape(custom_class))"),
        (PKG + "components/icons.py", "attr_val = _html.escape(str(val))"),
        (PKG + "components/icons.py", "attr_name = _checked_attr_name(key)"),
        (PKG + "components/icons.py", "html_attrs = passthrough_attrs({key.replace"),
        (PKG + "components/icons.py", "px = int(size)"),
        (PKG + "components/icons.py", "svg_inner = icon_data.get(name)"),
    ),
    (PKG + "islands.py", "BoundIsland._render_template"): S(
        1,
        "the output of the template engine, which autoescapes every value of the method's dict: a whole file goes through the component file renderer (harden_context), a named part of a file is included by a name json.dumps quotes and the @island declaration (developer code) supplies",
        (PKG + "islands.py", "html = _render_template_file(template_name, context"),
        (PKG + "islands.py", "html = _render_source_with_markers("),
        (PKG + "islands.py", "json.dumps(template_name)"),
        unreached="the sweep draws components and template tags; an island is a method of a LiveView, escaped markup is asserted in python/djust/tests/test_islands.py",
    ),
    (PKG + "forms.py", "FormMixin.as_live"): S(
        1,
        "joins adapter.render_field() output; BaseAdapter escapes wrapper/label/help text/errors/choices/values and (since #3774) checks attribute names in _build_tag; since #3818 the widget attrs it merges pass djust._attr_policy.passthrough_attrs (an inline event handler name is refused with ValueError, a rejected URL renders `#`, a submitting `type` is left out); a custom adapter owes the same (FrameworkAdapter contract)",
        (PKG + "forms.py", "html += self.as_live_field(field_name, adapter=adapter, **kwargs)"),
        (PKG + "frameworks.py", "escape(field.help_text)"),
        (PKG + "frameworks.py", '{attr_name(k)}="{escape(str(v))}"'),
        (PKG + "frameworks.py", "attrs.update(passthrough_attrs(merged))"),
        (PKG + "frameworks.py", 'passthrough_attrs({"type": widget_type})'),
    ),
    (PKG + "template_tags/lorem.py", "LoremTagHandler.render"): S(
        1,
        "wraps the paragraphs of django.utils.lorem_ipsum (a fixed corpus) in <p>; same as Django's own lorem tag",
        (PKG + "template_tags/lorem.py", "paras = paragraphs(count, common=common)"),
        (
            PKG + "template_tags/lorem.py",
            "from django.utils.lorem_ipsum import paragraphs, words",
            "<module>",
        ),
    ),
    (PWA, "djust_sw_register"): S(
        1,
        "nonce_attr is escape()'d in _nonce_attr; the URL and scope are _script_json(): json.dumps with < > & and U+2028/9 escaped, so neither can end the script element",
        (PWA, "safe_sw_url = _script_json(sw_url)"),
        (PWA, 'return f\' nonce="{escape(nonce)}"\' if nonce else ""', "_nonce_attr"),
        (PWA, "return json.dumps(value).translate(_SCRIPT_JSON_ESCAPES)", "_script_json"),
    ),
    (LT, "_client_config_html"): S(
        1,
        "the three meta prefixes are escape()'d; the route-map script is routing.get_route_map_script (format_html around json.dumps of developer URL config, which since #3819 is passed through escape_json_for_script so `<`, `>` and `&` cannot end the script whatever the config holds)",
        (LT, "api_escaped = escape(api_prefix)"),
        (PKG + "routing.py", "def get_route_map_script(request: Any = None) -> str:"),
        (PKG + "routing.py", "route_json = escape_json_for_script(json.dumps(all_routes))"),
    ),
    (LT, "live_input"): S(
        1,
        "html is build_tag output: every attribute VALUE is escape()'d, select options escape()'d, textarea content escaped; attribute NAMES (event=, passthrough keys) were not checked until #3774 (the audit's one U, fixed in djust._html.attr_name, python/tests/test_attr_name_injection_3774.py); the passthrough attributes are judged by djust._attr_policy.passthrough_attrs (#3818: an on* name is refused with ValueError, a URL the allowlist rejects renders `#`, a submitting `type` is left out; python/tests/test_passthrough_attr_policy_3818.py)",
        (LT, "html = _render_textarea("),
        (LT, "return passthrough_attrs(out)", "_collect_passthrough_attrs"),
        (
            PKG + "_attr_policy.py",
            "def passthrough_attrs(attrs: Mapping[str, Any]) -> dict[str, Any]:",
        ),
        (HTML, "def attr_name(name: Any) -> str:"),
        (HTML, "parts.append(f'{key}=\"{escape(str(value))}\"')"),
        (
            LT,
            "options_html += f'<option value=\"{escape(str(cv))}\" {selected}>{escape(str(cl))}</option>'",
            "_render_select",
        ),
    ),
    (LT, "ColocatedHookNode.render"): S(
        1,
        "the name is the tag's parse-time literal (plus the view's module.qualname): template/code, not request data; it is escape()'d into data-hook; the body is </script>-escaped; the nonce is escape()'d. NOT escaped: the JS-comment banner `/* COLOCATED HOOK: <name> */` interpolates the name raw, so a name carrying `</script>` or `*/` would end the script or the comment; it is a parse-time literal the template author wrote, hence not exploitable, and the sweep drives this tag with a plain name for that reason",
        (LT, "safe_hook_name = escape(namespaced)"),
        (LT, "safe_body = _SCRIPT_CLOSE_RE.sub("),
        (LT, "nonce_attr = ' nonce=\"' + escape(nonce) + '\"' if nonce else \"\""),
    ),
    (LT, "djust_skeleton"): S(
        1,
        "shape is checked against _SKELETON_VALID_SHAPES; width/height pass style_value (the data-dj-style-* check, #3979) and every attribute goes through build_tag (escaped); class_ goes through build_tag (escaped); count is int()-clamped",
        (LT, "if shape not in _SKELETON_VALID_SHAPES:"),
        (LT, "text = style_value(prop, value)", "_validate_skeleton_size"),
        (LT, "count_int = max(1, min(100, count_int))"),
    ),
    (LT, "_render_sticky_child_html"): S(
        2,
        "the wrapper's ids are escape()'d; the body is the child's own template render (autoescaped by the engine) stamped by _stamp_view_id, which escape()s view_id",
        (LT, "escaped_id = escape(view_id)"),
        (LT, "escaped_sticky_id = escape(sticky_id_value)"),
        (LT, "rendered_stamped = _stamp_view_id(rendered_inner, view_id)"),
    ),
    (LT, "live_render"): S(
        1,
        "ids and the CSP nonce are escape()'d, lazy['trigger'] is checked against ('flush', 'visible'), the child body is a template render stamped by _stamp_view_id. The one formerly raw piece, lazy['placeholder'], goes through conditional_escape since #3819: a marked-safe value is markup, a plain str is text (Django's own rule)",
        (LT, 'if lazy_config["trigger"] not in ("flush", "visible"):'),
        (
            LT,
            "_csp_nonce_attr = ' nonce=\"' + escape(_csp_nonce_raw) + '\"' if _csp_nonce_raw else \"\"",
        ),
        (LT, 'custom_placeholder = lazy_config["placeholder"]'),
        (LT, "inner = str(conditional_escape(custom_placeholder))"),
    ),
    (CH, "HeatmapNode.render"): S(
        1,
        "cell_size int(); cell colours come from interpolate_color (a #rrggbb string built from ints); axis labels and title escaped (attr_text / escape in an attribute, conditional_escape in text: #4009)",
        (UT, 'return f"#{r:02x}{g:02x}{b:02x}"'),
        (CH, "cell_size = int(cell_size)"),
        (CH, "conditional_escape(str(lbl))"),
    ),
    (FM, "slider"): S(
        1,
        "min/max/step/value/value_end are int()'d; name, label, event and class escaped (attr_text / escape in an attribute, conditional_escape in text: #4009)",
        (FM, "value = int(value)"),
        (FM, "e_name = attr_text(name)"),
    ),
    (FM, "render_confirm_dialog"): S(
        1,
        "every kwarg is escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); `body` is the already-rendered tag body (Django nodelist.render, Rust block handler's rendered children), autoescaped by the engine",
        (FM, "e_confirm_event = attr_text(confirm_event)"),
        (
            FM,
            'body = self.nodelist.render(context) if self.nodelist is not None else ""',
            "ConfirmDialogNode.render",
        ),
    ),
    (DD, "render_filter_bar"): S(
        1,
        "bar id, class, event and clear_event, every control's name, label, option value and label, date and search value and placeholder are escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); debounce is int(); `extra_html` is whatever else the template put in the bar, the Rust block handler's already-rendered children (autoescaped by the engine) with the filter comments removed, and empty for the Django tag",
        (DD, "e_event = attr_text(event)"),
        (DD, "e_clear = attr_text(clear_event)"),
        (DD, 'dj-debounce="{int(debounce)}"'),
        (
            PKG + "components/rust_handlers.py",
            'extra_html=rest if rest.strip() else ""',
            "FilterBarHandler.render",
        ),
    ),
    (FM, "render_popconfirm"): S(
        1,
        "every kwarg is escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); `content` is the rendered tag body (nodelist.render / the Rust block handler's children)",
        (FM, "e_cancel_event = attr_text(cancel_event)"),
        (
            FM,
            "return render_popconfirm(kw, self.nodelist.render(context))",
            "PopconfirmNode.render",
        ),
    ),
    (FM, "model_table"): S(
        1,
        "every row value is conditional_escape(str(v))'d before the table is built; page and total_pages int(); event names and labels escaped (attr_text / escape in an attribute, conditional_escape in text: #4009)",
        (FM, 'safe_row[k] = conditional_escape(str(v)) if v is not None else ""'),
        (FM, "total_pages = int(total_pages)"),
    ),
    (ADV, "PromptEditorNode.render"): S(
        1,
        "the template text is escaped (attr_text / escape in an attribute, conditional_escape in text: #4009) FIRST; {{var}} tokens are \\w+ and are replaced by escaped values inside <mark>; rows int()",
        (ADV, "preview_text = conditional_escape(str(tmpl))"),
        (ADV, "e_v = conditional_escape(v)"),
    ),
    (OV, "render_modal_description"): S(
        1,
        "`content` is the rendered {% modal_description %} body (nodelist.render / the Rust block handler)",
        (OV, 'f"{_MODAL_DESCRIPTION_MARKER}{_MODAL_DESCRIPTION_OPEN}{content}</div>"'),
        (
            OV,
            "return render_modal_description(self.nodelist.render(context))",
            "ModalDescriptionNode.render",
        ),
    ),
    (IN, "otp_input"): S(
        1,
        "uid is _render_id(...): a constant prefix, a hex digest of the arguments and an integer occurrence suffix; name, label and event escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); digits int() in 1..12",
        (IN, 'uid = _render_id("otp", name, digits, event, label, disabled)'),
        (CO, 'return base if n == 1 else f"{base}-{n}"', "_render_id"),
        (CO, 'return f"{prefix}-{digest[:6]}"', "_stable_id"),
        (IN, "digits = max(1, min(12, digits))"),
    ),
    (IN, "combobox"): S(
        1,
        "every value is escaped here (attr_text / escape / conditional_escape); the one fragment the "
        "guard cannot follow into another file is field_aria_attrs, which escapes the ids it joins",
        (
            CO,
            'attrs = f\' aria-describedby="{conditional_escape(" ".join(ids))}"\' if ids else ""',
            "field_aria_attrs",
        ),
        (IN, "aria = field_aria_attrs(str(id or name), error, helper, describedby, invalid)"),
    ),
    (OV, "dj_radio_group"): S(
        1,
        "every value is escaped here (attr_text / escape / conditional_escape); the one fragment the "
        "guard cannot follow into another file is field_aria_attrs, which escapes the ids it joins",
        (
            CO,
            'attrs = f\' aria-describedby="{conditional_escape(" ".join(ids))}"\' if ids else ""',
            "field_aria_attrs",
        ),
        (OV, "group_attrs += field_aria_attrs(str(group_id), error, helper, describedby, invalid)"),
    ),
    (IN, "tag_input"): S(
        1,
        "uid is _render_id(...): a constant prefix, a hex digest of the arguments and an integer occurrence suffix; name, label, placeholder, event and each tag escaped (attr_text / escape in an attribute, conditional_escape in text: #4009) / attr_text'd",
        (IN, 'uid = _render_id("ti", name, event, placeholder, label, disabled)'),
        (CO, 'return base if n == 1 else f"{base}-{n}"', "_render_id"),
        (CO, 'return f"{prefix}-{digest[:6]}"', "_stable_id"),
    ),
    (OV, "render_modal"): S(
        2,
        "title, close event and ids escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); size from a four-key dict, role from a two-way test, heading level int() in 2..6; `content` is the rendered tag body",
        (OV, "modal_id = attr_text(raw_id)"),
        (OV, "if not 2 <= level <= 6:"),
        (OV, 'content = str(content).replace(_MODAL_DESCRIPTION_MARKER, "")'),
        (OV, "return render_modal(kw, self.nodelist.render(context))", "ModalNode.render"),
    ),
    (OV, "TooltipNode.render"): S(
        1,
        "text, position and component_id escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); tip_id is the escaped component id or a counter; content is the rendered body",
        (OV, 'tip_id = f"{attr_text(component_id)}-tip"'),
        (OV, "_tooltip_id_counter = itertools.count(1)", "<module>"),
    ),
    (OV, "code_block"): S(
        1,
        "theme must match [A-Za-z0-9_-]+ and is escaped; language, filename and code escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); the stylesheet tag is asset_tags (format_html); the hljs JSON is escaped into data-hljs",
        (OV, "safe_theme = theme if _re.match("),
        (OV, 'data-hljs="{attr_text(hljs_json)}"'),
    ),
    (IN, "render_popover"): S(
        1,
        "trigger, placement, title and ids escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); `content` is the rendered tag body",
        (IN, "e_placement = attr_text(placement)"),
        (IN, "return render_popover(kw, self.nodelist.render(context))", "PopoverNode.render"),
    ),
    (IN, "render_collapsible"): S(
        1,
        "trigger, event and ids escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); `content` is the rendered tag body",
        (
            IN,
            "return render_collapsible(kw, self.nodelist.render(context))",
            "CollapsibleNode.render",
        ),
        (IN, "f'<span class=\"collapsible-label\">{conditional_escape(trigger)}</span>'"),
    ),
    (IN, "render_context_menu"): S(
        1,
        "label and id escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); `content` is the rendered tag body",
        (
            IN,
            "return render_context_menu(kw, self.nodelist.render(context))",
            "ContextMenuNode.render",
        ),
        (IN, "f'<div class=\"ctx-trigger\">{conditional_escape(label)}</div>'"),
    ),
    (IN, "date_picker"): S(
        1,
        "year and month are ints from calendar_month (int() of each, bounded, else today's; month_name is calendar's, #4134); the selected, range, label, error and event values escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); date_str is built from ints",
        (IN, "year, month = calendar_month(year, month, today)"),
        (PKG + "components/utils.py", "number = int(value)", "calendar_month.whole"),
        (IN, "e_selected = conditional_escape(selected)"),
    ),
    (LA, "rich_select"): S(
        1,
        "variant names match ^[a-z0-9][a-z0-9-]{0,31}$ (_VARIANT_NAME_RE); ids, names, values, labels, placeholder escaped; aria from field_aria_attrs; option bodies from _rich_select_option_html, which escapes",
        (
            PKG + "components/components/rich_select.py",
            '_VARIANT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")',
        ),
        (
            LA,
            "def _rich_select_option_html(opt: Any, is_display: Any = False) -> Any:",
            "_rich_select_option_html",
        ),
        (LA, 'uid = attr_text(id or f"rs-{name}")'),
    ),
    (LA, "render_theme_toggle"): S(
        1,
        "mode, icon and label come from the constant _THEME_TOGGLE_MODES; current, event, class and id escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); the icons are render_icon output",
        (LA, "_THEME_TOGGLE_MODES = (", "<module>"),
        (LA, "e_current = attr_text(current)"),
    ),
    (WF, "render_dropdown_menu"): S(
        1,
        "label, event, class and align escaped (attr_text / escape in an attribute, conditional_escape in text: #4009); items come from render_menu_item (labels escaped, href through url_attr); a block body is the rendered tag body",
        (WF, "e_label = conditional_escape(str(label))"),
        (
            WF,
            "def render_menu_item(item: Any, event_attrs: Any = None) -> str:",
            "render_menu_item",
        ),
        (WF, 'href="{data_url_attr(item["href"])}"', "render_menu_item"),
    ),
    # --- the Rust-native handlers (#3820): `_safe(...)` is a sink since the wrapper sinks, so
    # these are the handlers whose markup the guard still cannot prove. Every other handler
    # (about 90 call sites) is proved by the guard. ---
    (RH, "render_page_header"): S(
        1,
        "title, subtitle, description and class escaped (attr_text / conditional_escape: #4009); the breadcrumb and actions slots are rendered tag bodies (#4331)",
        (RH, 'e_title = conditional_escape(str(kw.get("title", "")))'),
        (RH, 'e_custom_class = attr_text(str(kw.get("custom_class", "")))'),
    ),
    (RH, "_root_layout_html"): S(
        1,
        "the one renderer of the four core layout handlers (AppShell, AppSidebar, AppHeader, AppContent): it joins, in the order `_render_root_parts` lists them, byte slices of `content` and wrapper text. `content` is the block body the engine hands a handler as an already-rendered SafeString (registry.rs, call_block_handler_with_py_sidecar and call_core_root_layout, #2379; pinned by test_safe_markup_guard_3820.py), and a slice is cut where `_layout_body_part` put it: at the UTF-8 offsets of str positions, so no character is split. The wrapper text is constant markup, except AppShellHandler's opening tag, whose id and class are escaped with attr_text (whatever they are marked as, #4009)",
        (RH, "body = content.encode()"),
        (
            RH,
            'shell_id = attr_text(kw.get("id", "app-shell"))',
            "AppShellHandler._root_parts",
        ),
        (RH, 'cls += f" {attr_text(custom_class)}"', "AppShellHandler._root_parts"),
        (
            RH,
            'return (len(content[:start].encode()), len(content[:end].encode())), ""',
            "_layout_body_part",
        ),
    ),
    # --- format_html with an argument in a URL attribute (#3864: the guard places each argument
    # where it lands in the format string; format_html only HTML-escapes it, which does not stop
    # a ``javascript:`` URL). Each URL here is the developer's configuration, never request
    # data. ---
    (PKG + "assets/tags.py", "_tag"): S(
        3,
        "the href / src is the asset's URL from the developer's asset manifest (`AssetFile.url`) or `static()` of the manifest's path; the integrity is the manifest's hash; `cors` is a constant attribute. format_html escapes each value",
        (PKG + "assets/tags.py", "src, integrity, cross_origin = _source(file)"),
        (PKG + "assets/tags.py", "url = static(file.path)", "_source"),
        (
            PKG + "assets/tags.py",
            'cors = mark_safe(\' crossorigin="anonymous"\') if cross_origin else ""',
        ),
    ),
    (PKG + "pwa/manifest.py", "generate_apple_touch_icon_tags"): S(
        2,
        "the icon src and sizes come from the developer's PWA icon configuration (or the constant default `/static/icons/apple-touch-icon.png`); format_html escapes each value",
        (
            PKG + "pwa/manifest.py",
            'icons = [{"src": "/static/icons/apple-touch-icon.png", "sizes": "180x180"}]',
        ),
    ),
    (PKG + "pwa/manifest.py", "generate_manifest_link_tag"): S(
        1,
        "manifest_url is the URL of the PWA manifest the developer configures; format_html escapes it",
        (
            PKG + "pwa/manifest.py",
            'tag: str = format_html(\'<link rel="manifest" href="{}">\', manifest_url)',
        ),
    ),
    (PWA, "djust_pwa_manifest"): S(
        1,
        "the href is a `data:application/manifest+json,` URI of json.dumps of the manifest dict the developer's PWA settings build (a manifest link is fetched as JSON, never run); format_html escapes it",
        (PWA, 'data_uri = f"data:application/manifest+json,{quote(manifest_json)}"'),
        (PWA, "manifest_json = json.dumps(manifest)"),
    ),
    # --- three handlers that rewrite the rendered block body at an offset only their own code
    # finds (#3864): the guard reads `content` as markup that starts and ends in element text, and
    # a slice of it, or a replacement inside it, at a position it cannot read is reported rather
    # than assumed. Escaped data cannot hold `<`, so each literal these search for is markup the
    # engine or a sibling handler wrote. ---
    (RH, "AccordionHandler.render_kwargs"): S(
        1,
        "the one renderer of the tag on both engines (#4331). The id is attr_text; `content` is the rendered block body (a SafeString, see `_root_layout_html`), copied in slices cut at the markers AccordionItemHandler writes (`<!--djust-accordion-item:` + a hex payload: escaped data cannot spell `<!--`). A marked item is replaced only when the bytes after its marker are exactly the standalone markup `_accordion_item_standalone` rebuilds from the payload around the item's own body, whose length the payload carries; the replacement is `_accordion_item_parts` again (every value in it through attr_text or escape, component_id through component_id_attr) around that same body slice. Anything else is copied as it is",
        (RH, 'accordion_id = attr_text(kw.get("id", _ACCORDION_DEFAULT_ID))'),
        (RH, 'cid_attr = component_id_attr(kw.get("component_id"))'),
        (RH, "content.startswith(before, match.end())"),
        (RH, "parts.append(content[body_start:body_end])"),
        (RH, 'iid = attr_text(item_id or f"item-{index}")', "_accordion_item_parts"),
        (RH, 'f"<span>{escape(title)}</span>"', "_accordion_item_parts"),
    ),
    (RH, "AccordionItemHandler.render_kwargs"): S(
        1,
        "the marker is a literal around the hex of a JSON payload (only 0-9a-f); `before` / `after` are `_accordion_item_parts` (every value through attr_text or escape, #4331); `content` is the rendered block body (a SafeString, see `_root_layout_html`), placed in element text as the engine rendered it",
        (RH, 'key = text.encode("utf-8").hex()'),
        (RH, "before, after = _accordion_item_standalone(_json.loads(text))"),
        (RH, 'iid = attr_text(item_id or f"item-{index}")', "_accordion_item_parts"),
    ),
    (RH, "FormArrayHandler.render_kwargs"): S(
        1,
        "the one renderer of the tag's markup on both engines (#4331): name, events and class through attr_text, the add label through conditional_escape (text), min / max int()-coerced, a default row's value through attr_text (#3904). `row_bodies` are the tag's body rendered once per row by the template engine (FormArrayNode, which the Rust engine runs too through the raw-body route), placed in element text as rendered, as any block body is",
        (RH, "cell = row_bodies[i]"),
        (RH, "e_name = attr_text(name)"),
        (RH, "e_class = attr_text(custom_class)"),
        (WF, "row_bodies.append(self.nodelist.render(context))", "FormArrayNode.render"),
    ),
    (RH, "NavMenuHandler.render_kwargs"): S(
        1,
        'the one implementation of the tag on both engines since #4331: `render` parses the Rust engine\'s operands, the Django node hands `render_kwargs` the same operands as Python values (`python_operands`) and its `self.nodelist.render(context)`, so `content` is the rendered block body on both engines (a SafeString: `_root_layout_html` for the engine side); the guard trusts that parameter only on `render(self, args, content, context)`. class, id and toggle event escaped (attr_text / escape in an attribute); brand and hamburger built from escaped values and component_id_attr; in `content` the marker NavItemHandler writes right after an item\'s `<li class="...` is replaced by literal text (`">` or ` dj-nav__item--active">`); the marker carries conditional_escape of a hex key and starts with `<!--`, which escaped data cannot spell',
        (RH, "for key in _nav_active_keys(content):"),
        (RH, "' dj-nav__item--active\">' if hit else '\">',"),
        (RH, 'return payload.encode("utf-8").hex()', "_nav_active_key"),
    ),
    (RH, "NavItemHandler.render_kwargs"): S(
        1,
        "the one implementation of the tag on both engines since #4331: `render` parses the Rust engine's operands, the Django node hands `render_kwargs` the same operands as Python values (`python_operands`) and its `self.nodelist.render(context)`, so `content` is the rendered block body on both engines (a SafeString: `_root_layout_html` for the engine side); the guard trusts that parameter only on `render(self, args, content, context)`. label through conditional_escape, the event through attr_text, the href through data_url_attr; `mark` is a literal comment around conditional_escape of the hex of a JSON pair (only 0-9a-f); `content` is the rendered body, placed whole inside the dropdown list",
        (RH, 'label = conditional_escape(kw.get("label", ""))'),
        (RH, 'return payload.encode("utf-8").hex()', "_nav_active_key"),
        (RH, "has_children = _NAV_ITEM_MARKUP in content"),
    ),
    (RH, "SidebarHandler.render_kwargs"): S(
        1,
        "the one implementation of the tag on both engines since #4331: `render` parses the Rust engine's operands, the Django node hands `render_kwargs` the same operands as Python values (`python_operands`) and its `self.nodelist.render(context)`, so `content` is the rendered block body on both engines (a SafeString: `_root_layout_html` for the engine side); the guard trusts that parameter only on `render(self, args, content, context)`. id, class and toggle event through attr_text, the title through conditional_escape, the toggle's component id through component_id_attr; `content` is the rendered body, in which `_SIDEBAR_ACTIVE_MARK` (a literal `<!--djust-sidebar-key:` + hex + `-->` followed by the literal opening of a link SidebarItemHandler wrote) is replaced by literal text only (`_link` returns one of four constant strings); escaped data cannot spell `<!--`",
        (RH, 'sidebar_id = attr_text(kw.get("id", "sidebar"))'),
        (RH, "content = _SIDEBAR_ACTIVE_MARK.sub(_link, content)"),
        (
            RH,
            'element = "a" if match.group(2) == "a" else "button"',
            "SidebarHandler.render_kwargs._link",
        ),
    ),
    (RH, "SidebarItemHandler.render_kwargs"): S(
        1,
        "the one implementation of the tag on both engines since #4331: `render` parses the Rust engine's operands, the Django node hands `render_kwargs` the same operands as Python values (`python_operands`) and its `self.nodelist.render(context)`, so `content` is the rendered block body on both engines (a SafeString: `_root_layout_html` for the engine side); the guard trusts that parameter only on `render(self, args, content, context)`. label and icon through conditional_escape, the event through attr_text, the href through data_url_attr; `mark` is a literal comment around conditional_escape of the hex of a JSON pair (only 0-9a-f, `_nav_active_key`); `content` is the rendered body, placed whole inside the submenu",
        (RH, 'label = conditional_escape(kw.get("label", ""))'),
        (RH, '"<!--djust-sidebar-key:"'),
        (RH, 'return payload.encode("utf-8").hex()', "_nav_active_key"),
    ),
    (RH, "ToolbarHandler.render_kwargs"): S(
        1,
        "the one implementation of the tag on both engines since #4331: `render` parses the Rust engine's operands, the Django node hands `render_kwargs` the same operands as Python values (`python_operands`) and its `self.nodelist.render(context)`, so `content` is the rendered block body on both engines (a SafeString: `_root_layout_html` for the engine side); the guard trusts that parameter only on `render(self, args, content, context)`. id, class, size and variant through attr_text (a default id is `_stable_id`: a prefix and hex digest); `body` is `_toolbar_groups(content)`: slices of the rendered body cut at the offsets `_ToolbarPartsParser` finds (the start and end of a top-level element, so each slice starts and ends between elements), joined with the literal group wrapper",
        (RH, 'toolbar_id = attr_text(kw["id"])'),
        (RH, "body = _toolbar_groups(content)"),
        (RH, 'out.append(\'<div class="dj-toolbar__group">\' + run + "</div>")', "_toolbar_groups"),
    ),
    (RH, "PageHeaderHandler.render"): S(
        1,
        'html is render_page_header output (its operands escaped, its own audited sink); `content` (the rendered block body) is cut at the first literal `<div class="dj-page-header__actions">` (the wrapper page_header_actions renders), and the actions half is spliced in only before the fixed closing tail, so escaped data cannot spell either boundary (#4331)',
        (RH, "marker = '<div class=\"dj-page-header__actions\">'"),
        (RH, 'html = render_page_header(kw, breadcrumb_content, "")'),
        (RH, 'tail = "</div></header>"'),
    ),
    (RH, "DataTableHandler.render_kwargs"): S(
        1,
        "the one implementation of the tag since #3869 (render parses the Rust engine's operands, the Django engine's simple tag hands render_kwargs the same operands as Python values), so one sink serves both engines. Everything the guard cannot see through is the row URL: _row_href(row, key) is str(url_attr(_row_text(row, key), honor_safe=False)) (the one URL rule every component uses, #3887/#3894), placed only inside the quoted data-href / href of a row or a link cell; the guard judges an escaper's output returned through a helper again where it lands and does not follow str() of it. The nested _dbtn(val, label) (density toggle) is proved since #3845 (its only call sites pass literals); the rest of the table (cells, toolbar, search, pagination, footer) is proved by the guard: every kw value is escaped (attr_text / escape in an attribute, conditional_escape in text: #4009) or int()-coerced where it is read, the footer aggregates are sum/min/max/round/len of float() values",
        (RH, "return str(url_attr(_row_text(row, key), honor_safe=False))", "_row_href"),
        (
            RH,
            "row_attrs += f' data-href=\"{_row_href(row, row_url)}\" {_ROW_NAV_A11Y}'",
            "DataTableHandler.render_kwargs._render_row",
        ),
        (RH, "vals.append(float(v))"),
        (RH, "agg_val = round(sum(vals) / len(vals), 2)"),
    ),
    (JS, "JSChain.__html__"): S(
        1,
        "the value is json.dumps(self.ops) through escape_json_for_script, which neutralises < > & and U+2028/9, so it cannot end an inline <script> element; it is NOT attribute-safe (the JSON's own quotes end a quoted value) and the docstring says so. Flagged since #3848 because the guard clears escape_json_for_script only for json.dumps output placed in script text, and cannot follow self.to_json(): JSChain carries a class decorator (@dataclass(frozen=True)), so the guard does not trust its methods or attributes (a dataclass field is a default the constructor replaces); __getattr__ is not the cause",
        (JS, "return str(mark_safe(escape_json_for_script(self.to_json())))"),
        (JS, 'return json.dumps(self.ops, separators=(",", ":"))', "JSChain.to_json"),
    ),
}

#: Flagged sites that were fixed by sourcing the escaper from where the guard can see it (#3774):
#: ``_advanced.py`` / ``_charts.py`` / ``_forms.py`` imported ``conditional_escape`` through
#: ``._registry`` (a re-export), and the guard trusts an escaper only by ITS ORIGIN
#: (``django.utils.html``), never by spelling. They are no longer flagged, so they have no entry above.
RESOURCED: dict[str, tuple[str, ...]] = {
    "_advanced.py": (
        "TourNode.render",
        "GanttChartNode.render (2 sites)",
        "DiffViewerNode.render (2 sites)",
        "PivotTableNode.render",
        "OrgChartNode.render",
        "ComparisonTableNode.render",
        "MasonryGridNode.render",
        "CursorsOverlayNode.render",
        "LiveIndicatorNode.render",
        "CollabSelectionNode.render",
        "ReactionsNode.render",
        "CronInputNode.render",
    ),
    "_charts.py": (
        "BarChartNode.render",
        "LineChartNode.render",
        "PieChartNode.render (2 sites)",
        "SparklineNode.render",
        "HeatmapNode.render (2 sites)",
        "TreemapNode.render",
    ),
    "_forms.py": (
        "search_input",
        "password_input",
        "autocomplete",
        "dependent_select",
        "currency_input",
        "form_errors",
        "field_error",
    ),
}

#: Directories the scan skips: tests, and ``djust/theming``, whose audited sites are listed in
#: ``python/tests/test_safe_markup_guard_3766.py`` (``AUDITED``); the two lists together are every
#: flagged function of the package (``test_safe_markup_audit_3774.TestScanSet``, #4212).
EXCLUDED_PARTS = frozenset({"tests", "theming"})


def package_files(root: Path = ROOT) -> list[Path]:
    out = []
    for path in sorted((root / "python/djust").rglob("*.py")):
        rel = path.relative_to(root / "python/djust")
        if (
            EXCLUDED_PARTS & set(rel.parts)
            or path.name.startswith("test_")
            or path.name == "conftest.py"
        ):
            continue
        out.append(path)
    return out


def scan(root: Path = ROOT) -> dict[tuple[str, str], list[str]]:
    """``(path, function) -> [finding, ...]`` for every flagged sink in the audited tree."""
    from scripts.lib.safe_markup_taint import dynamic_class_names, find_unsafe_markup

    found: dict[tuple[str, str], list[str]] = {}
    files = package_files(root)
    # classes that write attributes under names the source does not show (``Component``)
    dynamic = dynamic_class_names(p.read_text() for p in files)
    for path in files:
        rel = str(path.relative_to(root))
        module, is_package = module_name(path, root)
        for finding in find_unsafe_markup(path.read_text(), module, is_package, dynamic):
            found.setdefault((rel, finding.function), []).append(str(finding))
    return found


def module_name(path: Path, root: Path = ROOT) -> tuple[str, bool]:
    """``(dotted name, is a package)`` of a file under ``python/``: how the guard resolves a
    relative import to its ORIGIN (``from ..utils import safe_url`` is ``djust.components.utils``)."""
    parts = list(path.relative_to(root / "python").with_suffix("").parts)
    if parts[-1] == "__init__":
        return ".".join(parts[:-1]), True
    return ".".join(parts), False


def reconcile(
    found: dict[tuple[str, str], list[str]], audited: dict[tuple[str, str], Audit]
) -> dict[str, list]:
    """Everything wrong between what the guard flags and what was audited, by kind."""
    problems: dict[str, list] = {
        "unaudited": [],  # flagged, no entry
        "more_sites": [],  # flagged more sinks than the entry audited
        "stale": [],  # entry, nothing flagged
        "fewer_sites": [],  # entry audited more sinks than are flagged now
        "no_reason": [],
        "no_evidence": [],
        "no_own_evidence": [],  # no evidence literal pinned to the audited function's own body
    }
    for key, hits in found.items():
        entry = audited.get(key)
        if entry is None:
            problems["unaudited"].append((key, hits))
        elif len(hits) > entry.sites:
            problems["more_sites"].append((key, entry.sites, hits))
    for key, entry in audited.items():
        hits = found.get(key)
        if hits is None:
            problems["stale"].append(key)
        elif len(hits) < entry.sites:
            problems["fewer_sites"].append((key, entry.sites, len(hits)))
        if not entry.reason.strip():
            problems["no_reason"].append(key)
        if not entry.evidence:
            problems["no_evidence"].append(key)
        elif not any(_scope_of(key, ev) == key[1] and ev[0] == key[0] for ev in entry.evidence):
            problems["no_own_evidence"].append(key)
    return problems


def _scope_of(key: tuple[str, str], evidence: tuple) -> str:
    """Where an evidence literal must appear: the audited function itself when it is in the audited
    function's file, the whole file (``<module>``) for a helper elsewhere, or the dotted scope the
    entry names as a third element."""
    if len(evidence) > 2:
        return evidence[2]
    return key[1] if evidence[0] == key[0] else MODULE


MODULE = "<module>"


@lru_cache(maxsize=None)
def _text(path: str, root: Path) -> str:
    return (root / path).read_text()


@lru_cache(maxsize=None)
def _tree(path: str, root: Path) -> ast.Module:
    return ast.parse(_text(path, root))


def _constant_truth(test: ast.expr) -> bool | None:
    """The truth of a condition that is a literal (``False``, ``0``, ``None``, ``not True``), else
    ``None``: a name, a call or a comparison is not decided here."""
    if isinstance(test, ast.Constant):
        return bool(test.value)
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        inner = _constant_truth(test.operand)
        return None if inner is None else not inner
    return None


def _is_inert_statement(stmt: ast.stmt) -> bool:
    """A bare constant (a docstring, a string left in a function body, ``...``): it does nothing."""
    if not isinstance(stmt, ast.Expr):
        return False
    value = stmt.value
    if isinstance(value, ast.Constant):
        return True
    return isinstance(value, ast.JoinedStr) and all(
        isinstance(part, ast.Constant) for part in value.values
    )


def _blocks(node: ast.AST) -> list[list[ast.stmt]]:
    """Every list of statements a node directly holds (body, else, finally, each handler)."""
    out = []
    for field in ("body", "orelse", "finalbody"):
        block = getattr(node, field, None)
        if isinstance(block, list) and block and isinstance(block[0], ast.stmt):
            out.append(block)
    for handler in getattr(node, "handlers", ()):
        out.append(handler.body)
    for case in getattr(node, "cases", ()):
        out.append(case.body)
    return out


def _dead_statements(tree: ast.Module) -> set[ast.stmt]:
    """Statements that cannot change what a function does, so a literal in one proves nothing.

    * a bare constant statement (a string dropped into the body: ``"e_text = escape(v)"``);
    * the branch of ``if False:`` / ``while 0:`` that never runs (and the ``else`` of ``if True:``);
    * statements after an unconditional ``return`` / ``raise`` / ``break`` / ``continue`` in the
      same block;
    * a nested ``def`` that has no decorator and whose name nothing live in its enclosing function
      ever reads (defined, never called, passed or returned).

    What this does NOT see: a nested ``def``, ``lambda`` or branch that IS referenced but never
    runs at runtime (``if some_flag():`` that is always false; a callback registered and never
    fired). That is a runtime fact; the payload sweep is the check for it.
    """
    dead: set[ast.stmt] = set()

    def mark(stmts: list[ast.stmt]) -> None:
        dead.update(stmts)

    for node in ast.walk(tree):
        if isinstance(node, (ast.If, ast.While)):
            truth = _constant_truth(node.test)
            if truth is False:
                mark(node.body)
            elif truth is True and isinstance(node, ast.If):
                mark(node.orelse)
        for block in _blocks(node):
            for index, stmt in enumerate(block):
                if _is_inert_statement(stmt):
                    dead.add(stmt)
                if isinstance(stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
                    mark(block[index + 1 :])
                    break

    # Nested defs nothing reads. A fixpoint: a def read only by another dead def is dead too.
    for outer in ast.walk(tree):
        if not isinstance(outer, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        nested = [fn for fn in _direct_defs(outer) if not fn.decorator_list]
        changed = bool(nested)
        while changed:
            changed = False
            for fn in nested:
                if fn in dead:
                    continue
                # Read anywhere else in live code (its own body does not count: recursion is
                # not a use).
                reads = {
                    name.id
                    for name in _live_names(outer, dead | {fn})
                    if isinstance(name.ctx, ast.Load)
                }
                if fn.name not in reads:
                    dead.add(fn)
                    changed = True
    return dead


def _direct_defs(outer: ast.AST) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """The ``def``s whose nearest enclosing function is ``outer``, not those of a class body (a
    method is reached through an attribute, never by a bare name) or of another nested function."""
    found: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    stack = list(ast.iter_child_nodes(outer))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found.append(node)
        elif not isinstance(node, (ast.ClassDef, ast.Lambda)):
            stack.extend(ast.iter_child_nodes(node))
    return found


def _live_names(node: ast.AST, dead: set[ast.stmt]) -> list[ast.Name]:
    """Every ``Name`` under ``node`` that is not inside a dead statement."""
    names: list[ast.Name] = []

    def visit(current: ast.AST) -> None:
        for child in ast.iter_child_nodes(current):
            if isinstance(child, ast.stmt) and child in dead:
                continue
            if isinstance(child, ast.Name):
                names.append(child)
            visit(child)

    visit(node)
    return names


@lru_cache(maxsize=None)
def _code_lines(path: str, root: Path) -> tuple[str, ...]:
    """The file's lines with everything that is not live CODE blanked (same line structure).

    Evidence must be code that can run: a literal that survives only in a comment, a docstring, a
    string dropped into a body, an ``if False:`` branch, the tail after a ``return`` or a nested
    ``def`` nothing reads (the entry for ``PromptEditorNode.render`` once pointed at a comment)
    proves nothing about what runs. See :func:`_dead_statements` for exactly what is excluded.
    """
    import io
    import tokenize

    lines = _text(path, root).split("\n")
    spans: list[tuple[int, int, int, int]] = []
    for tok in tokenize.generate_tokens(io.StringIO(_text(path, root)).readline):
        if tok.type == tokenize.COMMENT:
            spans.append((*tok.start, *tok.end))
    for stmt in _dead_statements(_tree(path, root)):
        spans.append((stmt.lineno, stmt.col_offset, stmt.end_lineno, stmt.end_col_offset))
    for r1, c1, r2, c2 in spans:
        for r in range(r1, r2 + 1):
            line = lines[r - 1]
            start = c1 if r == r1 else 0
            end = c2 if r == r2 else len(line)
            lines[r - 1] = line[:start] + " " * (end - start) + line[end:]
    return tuple(lines)


def _scope_range(path: str, scope: str, root: Path) -> tuple[int, int] | None:
    """1-based inclusive line range of ``scope`` (``Class.method``, ``name``, or ``<module>``)."""
    if scope == MODULE:
        return 1, len(_code_lines(path, root))

    def walk(body, rest):
        for node in body:
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name == rest[0]
            ):
                if len(rest) == 1:
                    return node.lineno, node.end_lineno
                return walk(node.body, rest[1:])
        return None

    return walk(_tree(path, root).body, scope.split("."))


def _find(path: str, literal: str, scope: str, root: Path) -> int | None:
    """The absolute 1-based line of the first occurrence of ``literal`` in ``scope``'s CODE."""
    try:
        rng = _scope_range(path, scope, root)
    except (OSError, SyntaxError):
        return None
    if rng is None:
        return None
    lines = _code_lines(path, root)
    text = "\n".join(lines[rng[0] - 1 : rng[1]])
    at = text.find(literal)
    return None if at < 0 else rng[0] + text.count("\n", 0, at)


def missing_evidence(audited: dict[tuple[str, str], Audit], root: Path = ROOT) -> list[tuple]:
    """Evidence literals that are not in their scope's code (comments and docstrings excluded)."""
    missing = []
    for key, entry in audited.items():
        for ev in entry.evidence:
            path, literal = ev[0], ev[1]
            if _find(path, literal, _scope_of(key, ev), root) is None:
                missing.append((key, path, literal, _scope_of(key, ev)))
    return missing


def evidence_line(key: tuple[str, str], evidence: tuple, root: Path = ROOT) -> int | None:
    """The absolute line the evidence literal is found on, within its scope."""
    return _find(evidence[0], evidence[1], _scope_of(key, evidence), root)


def function_line(path: str, function: str, root: Path = ROOT) -> int | None:
    """The ``def`` line of ``function`` (``Class.method`` or ``name``)."""
    rng = _scope_range(path, function, root)
    return None if rng is None else rng[0]


@lru_cache(maxsize=None)
def sink_groups(key: tuple[str, str], root: Path = ROOT) -> list[frozenset[int]]:
    """One set of lines per FLAGGED sink of the audited function (the call and its arguments).

    A sink is reached when the sweep executed any of its lines. Coverage is per sink, not per
    function: ``render_modal`` has two.
    """
    from scripts.lib.safe_markup_taint import _Module  # the guard's own scopes: same sinks

    path, function = key
    module = _Module(_text(path, root))
    flagged = {f.lineno for f in module.findings() if f.function == function}
    groups: list[frozenset[int]] = []
    for scope in module.scopes:
        if scope.name != function:
            continue
        for call in scope.sinks:
            if call.lineno in flagged:
                groups.append(frozenset(range(call.lineno, (call.end_lineno or call.lineno) + 1)))
    return groups


def table(root: Path = ROOT) -> str:
    """The Markdown audit table, with every line number resolved against the files as they are."""
    rows = []
    for key, entry in AUDITED.items():
        path, function = key
        fl = function_line(path, function, root)
        ev = [
            f"`{ev[0].removeprefix(PKG)}:{evidence_line(key, ev, root)}`" for ev in entry.evidence
        ]
        reach = (
            f" **Not reached by the payload sweep:** {entry.unreached}" if entry.unreached else ""
        )
        rows.append(
            f"| `{path.removeprefix(PKG)}:{fl}` | `{function}` | {entry.sites} | S | "
            f"{entry.reason.replace('|', '/')}{reach} | {'<br>'.join(ev)} |"
        )
    return "\n".join(rows)


if __name__ == "__main__":  # pragma: no cover - a CLI over the same functions
    sys.path.insert(0, str(ROOT))
    if "--table" in sys.argv:
        print(table())
    else:
        problems = reconcile(scan(), AUDITED)
        for kind, items in problems.items():
            for item in items:
                print(kind, item)
        for item in missing_evidence(AUDITED):
            print("missing_evidence", item)
        raise SystemExit(1 if any(problems.values()) or missing_evidence(AUDITED) else 0)
