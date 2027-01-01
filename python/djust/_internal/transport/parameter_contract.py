"""ADR-036 strict signature contract (not a dispatch-policy switch).

This module owns conversion, binding and value-free metadata together. Callers
must supply an already-bound callable and extract trusted dispatch context first.
It never invokes the callable, reads settings, logs payloads or resolves objects.
Legacy validation remains in validation.py for legacy-policy handlers (ADR-036 PR).
"""

import inspect
import math
import re
import sys
import types
from dataclasses import MISSING, dataclass, fields as dc_fields, is_dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import (
    Any,
    Callable,
    NotRequired,
    Required,
    Union,
    get_args,
    get_origin,
    get_type_hints,
    is_typeddict,
)
from uuid import UUID
from djust._class_snapshot import namespace


# Fixed, transport-independent bounds for the initial strict contract. Wire byte
# limits still apply separately. Any bypasses type validation, not container bounds.
MAX_DEPTH = 32
MAX_NODES = 10000
MAX_COLLECTION = 1024
MAX_TEXT = 65536
MAX_NUMERIC_TEXT = 1024
MAX_INTEGER_BITS = 4096
MAX_DECIMAL_EXPONENT = 10000
_ASCII_SPACE = " \t\n\r\v\f"
_INTEGER = re.compile(r"[+-]?[0-9]+\Z")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_SERVER_DEFAULT = object()
# D5: routing identities every transport extracts before validation. HTTP flat
# bodies also drop "_"-prefixed keys, and the strict client collector refuses
# both, so a keyword-capable application parameter can never receive them.
FRAMEWORK_ARGUMENT_NAMES = frozenset({"view_id", "component_id"})
# #4185: the one name a framework-owned handler may declare as a
# framework-supplied parameter (the component ``Meta.event`` alias). Its value
# is a client string; strict validation binds it only when it is empty or one
# of the component names the owner class declares.
ROUTED_COMPONENT_PARAMETER = "component_id"
# Per-event client bookkeeping read by the transport (the @cache round-trip id,
# the dj_activity gate, the offline queue's record of a change). Strict validation drops them on every path, so the
# application payload is identical whichever transport delivered it.
TRANSPORT_METADATA_KEYS = frozenset({"_cacheRequestId", "_activity", "_offline"})


class ContractError(ValueError):
    """An unsupported developer-owned handler declaration."""


class ParameterError(ValueError):
    """An invalid invocation; messages contain no client keys or values.

    ``public_message`` is the text a client may be shown. It is set from the
    framework-written message at the raise site, so error envelopes read it
    rather than formatting the exception object. A signature-mismatch message
    may name *declared* parameters (never an undeclared one, a count of them,
    or a value); ``missing`` carries the declared names that were not supplied,
    and ``field_errors`` carries per-field validation messages for structured
    payloads (``@dataclass``, ``TypedDict``, Django ``Form``).
    """

    def __init__(
        self,
        public_message: str,
        missing: tuple[str, ...] = (),
        field_errors: dict[str, list[str]] | None = None,
    ) -> None:
        super().__init__(public_message)
        self.public_message = public_message
        self.missing = missing
        self.field_errors: dict[str, list[str]] = dict(field_errors or {})


class _FieldValidationError(ValueError):
    """Internal error carrying structured per-field refusal details."""

    def __init__(
        self,
        field_errors: dict[str, list[str]],
        missing: tuple[str, ...] = (),
    ) -> None:
        super().__init__("Structured payload validation failed.")
        self.field_errors = field_errors
        self.missing = missing


@dataclass(frozen=True)
class _Type:
    kind: Any
    label: str
    child: "_Type | None" = None
    target: Any = None
    fields: "tuple[tuple[str, _Type, bool], ...] | None" = None

    @property
    def reduced_checking(self) -> bool:
        if self.kind is Any:
            return True
        if self.child is not None and self.child.reduced_checking:
            return True
        if self.fields is not None:
            return any(spec.reduced_checking for _name, spec, _req in self.fields)
        return False

    @property
    def runs_app_code(self) -> bool:
        """Whether converting a value runs a form's or a dataclass's own code."""
        if self.kind in ("dataclass", "form"):
            return True
        if self.child is not None and self.child.runs_app_code:
            return True
        return any(spec.runs_app_code for _name, spec, _req in self.fields or ())

    def structured_fields(self) -> "tuple[str, ...] | None":
        """Declared field names when this type (or its Optional inner type) is structured."""
        if self.kind in ("dataclass", "typeddict", "form") and self.fields is not None:
            return tuple(name for name, _spec, _req in self.fields)
        if self.kind == "optional" and self.child is not None:
            return self.child.structured_fields()
        return None


def _is_django_form_class(annotation: Any) -> bool:
    if not isinstance(annotation, type):
        return False
    try:
        from django import forms
    except ImportError:
        return False
    return issubclass(annotation, forms.BaseForm)


def _compile_dataclass(annotation: type, depth: int, seen: frozenset[type]) -> _Type:
    if annotation in seen:
        raise ContractError(
            f"Recursive dataclass '{annotation.__name__}' is not supported in event contracts."
        )
    if inspect.isabstract(annotation):
        raise ContractError(
            f"Abstract dataclass '{annotation.__name__}' cannot be used as an event parameter."
        )
    init_fields = [f for f in dc_fields(annotation) if f.init]
    if len(init_fields) > MAX_COLLECTION:
        raise ContractError(f"Dataclass '{annotation.__name__}' declares too many fields.")
    try:
        hints = get_type_hints(annotation, include_extras=True)
    except (TypeError, ValueError, NameError, AttributeError, SyntaxError):
        raise ContractError(
            f"Dataclass '{annotation.__name__}' field annotations cannot be resolved; "
            "define referenced types at module scope outside 'if TYPE_CHECKING:'."
        ) from None
    next_seen = seen | {annotation}
    compiled_fields: list[tuple[str, _Type, bool]] = []
    for f in init_fields:
        if f.name.startswith("_") or f.name in FRAMEWORK_ARGUMENT_NAMES:
            raise ContractError(
                f"Dataclass '{annotation.__name__}' field '{f.name}' uses a reserved name."
            )
        if f.name not in hints:
            raise ContractError(
                f"Dataclass '{annotation.__name__}' field '{f.name}' requires a type annotation."
            )
        try:
            field_spec = _compile_type(hints[f.name], depth + 1, next_seen)
        except ContractError as exc:
            raise ContractError(f"Dataclass '{annotation.__name__}.{f.name}': {exc}") from None
        required = f.default is MISSING and f.default_factory is MISSING
        compiled_fields.append((f.name, field_spec, required))
    return _Type(
        kind="dataclass",
        label=f"dataclass[{annotation.__name__}]",
        target=annotation,
        fields=tuple(compiled_fields),
    )


def _compile_typeddict(annotation: type, depth: int, seen: frozenset[type]) -> _Type:
    if annotation in seen:
        raise ContractError(
            f"Recursive TypedDict '{annotation.__name__}' is not supported in event contracts."
        )
    try:
        hints = get_type_hints(annotation, include_extras=True)
    except (TypeError, ValueError, NameError, AttributeError, SyntaxError):
        raise ContractError(
            f"TypedDict '{annotation.__name__}' field annotations cannot be resolved; "
            "define referenced types at module scope outside 'if TYPE_CHECKING:'."
        ) from None
    if len(hints) > MAX_COLLECTION:
        raise ContractError(f"TypedDict '{annotation.__name__}' declares too many keys.")
    required_keys: frozenset[str] = getattr(annotation, "__required_keys__", frozenset())
    next_seen = seen | {annotation}
    compiled_fields: list[tuple[str, _Type, bool]] = []
    for key, raw_ann in hints.items():
        if key.startswith("_") or key in FRAMEWORK_ARGUMENT_NAMES:
            raise ContractError(
                f"TypedDict '{annotation.__name__}' key '{key}' uses a reserved name."
            )
        inner_ann = raw_ann
        origin = get_origin(raw_ann)
        if origin is Required:
            is_required = True
            args = get_args(raw_ann)
            if len(args) == 1:
                inner_ann = args[0]
        elif origin is NotRequired:
            is_required = False
            args = get_args(raw_ann)
            if len(args) == 1:
                inner_ann = args[0]
        else:
            is_required = key in required_keys
        try:
            field_spec = _compile_type(inner_ann, depth + 1, next_seen)
        except ContractError as exc:
            raise ContractError(f"TypedDict '{annotation.__name__}.{key}': {exc}") from None
        compiled_fields.append((key, field_spec, is_required))
    return _Type(
        kind="typeddict",
        label=f"TypedDict[{annotation.__name__}]",
        target=annotation,
        fields=tuple(compiled_fields),
    )


def _compile_form(annotation: type) -> _Type:
    from django import forms

    base_fields = getattr(annotation, "base_fields", None)
    if not isinstance(base_fields, dict) or not base_fields:
        raise ContractError(
            f"Form '{annotation.__name__}' must be a concrete Form subclass with declared fields."
        )
    if issubclass(annotation, forms.ModelForm):
        meta = getattr(annotation, "_meta", None)
        raw_meta = getattr(annotation, "Meta", None)
        if getattr(raw_meta, "fields", None) == "__all__" or getattr(meta, "fields", None) is None:
            raise ContractError(
                f"ModelForm '{annotation.__name__}' uses fields='__all__' or omits explicit fields; "
                "declare an explicit Meta.fields list."
            )
    if len(base_fields) > MAX_COLLECTION:
        raise ContractError(f"Form '{annotation.__name__}' declares too many fields.")
    compiled_fields: list[tuple[str, _Type, bool]] = []
    for fname, field_obj in base_fields.items():
        if fname.startswith("_") or fname in FRAMEWORK_ARGUMENT_NAMES:
            raise ContractError(
                f"Form '{annotation.__name__}' field '{fname}' uses a reserved name."
            )
        compiled_fields.append(
            (fname, _Type(str, type(field_obj).__name__), bool(field_obj.required))
        )
    return _Type(
        kind="form",
        label=f"Form[{annotation.__name__}]",
        target=annotation,
        fields=tuple(compiled_fields),
    )


def _compile_type(annotation: Any, depth: int = 0, seen: frozenset[type] = frozenset()) -> _Type:
    if depth > MAX_DEPTH:
        raise ContractError("Parameter annotation exceeds the nesting limit.")
    if annotation is Any:
        return _Type(Any, "Any")
    if any(annotation is item for item in (str, int, float, bool, Decimal, UUID, date)):
        return _Type(annotation, annotation.__name__)
    if is_dataclass(annotation) and isinstance(annotation, type):
        return _compile_dataclass(annotation, depth, seen)
    if is_typeddict(annotation):
        return _compile_typeddict(annotation, depth, seen)
    if _is_django_form_class(annotation):
        return _compile_form(annotation)
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin in (Union, types.UnionType) and len(args) == 2 and type(None) in args:
        child = _compile_type(next(arg for arg in args if arg is not type(None)), depth + 1, seen)
        return _Type("optional", f"Optional[{child.label}]", child)
    if origin is list and len(args) == 1:
        child = _compile_type(args[0], depth + 1, seen)
        return _Type(list, f"list[{child.label}]", child)
    if origin is dict and len(args) == 2 and args[0] is str:
        # A JSON object: string keys, each value converted like a list item.
        child = _compile_type(args[1], depth + 1, seen)
        return _Type(dict, f"dict[str, {child.label}]", child)
    raise ContractError(
        "Unsupported annotation; use str, int, float, bool, Decimal, UUID, date, "
        "Optional[T], list[T], dict[str, T], @dataclass, TypedDict, Django Form, or explicit Any."
    )


def _defining_class(function: Any) -> type | None:
    """The class whose body declared ``function``, found from the function alone.

    Resolution must not depend on which subclass or instance happens to be
    asking: contracts are cached per function and shared by dispatch, schema
    tooling and system checks. Classes local to a function body are not
    reachable by qualified name, so their methods resolve against globals only.
    """
    parts = getattr(function, "__qualname__", "").split(".")[:-1]
    scope: Any = sys.modules.get(getattr(function, "__module__", None) or "")
    if not parts or "<locals>" in parts or scope is None:
        return None
    for part in parts:
        scope = vars(scope).get(part)
        if not isinstance(scope, type):
            return None
    for member in namespace(scope).values():  # #3151
        if isinstance(member, (staticmethod, classmethod)):
            member = member.__func__
        if isinstance(member, types.FunctionType) and inspect.unwrap(member) is function:
            return scope
    return None


def declaration_namespaces(
    handler: Callable[..., Any],
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Global and class namespaces for a handler's deferred annotations.

    Mirrors Python's eager class-body scoping: names in the defining class win
    over module globals, so ``from __future__ import annotations`` and quoted
    forward references resolve as they would have without deferral.
    """
    origin = inspect.unwrap(getattr(handler, "__func__", handler))
    globalns = getattr(origin, "__globals__", None)
    owner = _defining_class(origin)
    return globalns, namespace(owner) if owner is not None else {}  # #3151


def _resolve_annotation(
    name: str, annotation: Any, globalns: dict[str, Any] | None, localns: dict[str, Any]
) -> Any:
    # A synthetic single-input function: a return annotation (which may refer
    # to a containing class or an output provider) is never evaluated.
    def inputs() -> None:
        pass

    inputs.__annotations__ = {name: annotation}
    try:
        return get_type_hints(inputs, globalns=globalns, localns=localns, include_extras=True)[name]
    except (TypeError, ValueError, NameError, AttributeError, SyntaxError):
        raise ContractError(
            f"Parameter '{name}' annotation cannot be resolved; define the name in the "
            "module or the defining class body, outside an 'if TYPE_CHECKING:' block."
        ) from None


def _check_budget(params: dict[str, Any], positional: list[Any] | tuple[Any, ...]) -> None:
    nodes = 0
    text_size = 0
    active: set[int] = set()

    def visit(value: Any, depth: int) -> None:
        nonlocal nodes, text_size
        nodes += 1
        if nodes > MAX_NODES or depth > MAX_DEPTH:
            raise ParameterError("Event arguments exceed the structural resource limit.")
        if issubclass(type(value), (list, tuple, dict, str, int)) and type(value) not in (
            list,
            tuple,
            dict,
            str,
            int,
            bool,
        ):
            # Any is an escape hatch, but a built-in subclass must not evade
            # bounds or execute attacker-defined iteration/conversion methods.
            raise ParameterError("Use built-in payload types rather than subclasses.")
        if type(value) is str:
            text_size += len(value)
            if text_size > MAX_TEXT:
                raise ParameterError("Event arguments exceed the text resource limit.")
        elif type(value) is int and value.bit_length() > MAX_INTEGER_BITS:
            raise ParameterError("Event arguments exceed the integer resource limit.")
        elif type(value) in (list, tuple, dict):
            if len(value) > MAX_COLLECTION or id(value) in active:
                raise ParameterError("Event arguments contain an oversized or cyclic collection.")
            active.add(id(value))
            try:
                if type(value) is dict:
                    for key, item in value.items():
                        visit(key, depth + 1)
                        visit(item, depth + 1)
                else:
                    for item in value:
                        visit(item, depth + 1)
            finally:
                active.remove(id(value))

    visit(params, 0)
    visit(positional, 0)


def _convert_structured_mapping(value: Any, spec: _Type, coerce: bool) -> dict[str, Any]:
    """Validate and convert a JSON object against a dataclass or TypedDict field spec."""
    if type(value) is not dict or any(type(k) is not str for k in value):
        raise ValueError
    assert spec.fields is not None
    allowed = {fname for fname, _fspec, _req in spec.fields}
    field_errors: dict[str, list[str]] = {}
    missing_fields: list[str] = []
    if any(k not in allowed for k in value):
        field_errors["__all__"] = ["Undeclared field(s) were supplied."]
    converted: dict[str, Any] = {}
    for fname, fspec, required in spec.fields:
        if fname not in value:
            if required:
                missing_fields.append(fname)
                field_errors[fname] = ["This field is required."]
            continue
        raw_item = value[fname]
        try:
            converted[fname] = _convert(raw_item, fspec, coerce)
        except _FieldValidationError as nested:
            for sub_key, msgs in nested.field_errors.items():
                path = fname if sub_key == "__all__" else f"{fname}.{sub_key}"
                field_errors.setdefault(path, []).extend(msgs)
        except (ValueError, TypeError, OverflowError, InvalidOperation):
            field_errors[fname] = [f"Expected {fspec.label}."]
    if field_errors:
        raise _FieldValidationError(field_errors, tuple(missing_fields))
    return converted


def _repeats_input(error: Any) -> bool:
    """Whether the text of a ``ValidationError`` shows the value that was sent."""
    params = error.params
    if not params:
        return False
    marker = "\0"
    probe = {**params, **{name: marker for name in ("value", "pk") if name in params}}
    try:
        return marker in str(error.message % probe)
    except (TypeError, ValueError, KeyError):
        return True  # a number format, such as ``%(value)d``


def _public_messages(error: Any) -> dict[str, list[str]]:
    """The messages of a ``ValidationError`` per field, without the value that was sent."""
    from django.core.exceptions import NON_FIELD_ERRORS
    from django.utils.translation import gettext

    by_field = (
        error.error_dict if hasattr(error, "error_dict") else {NON_FIELD_ERRORS: error.error_list}
    )
    return {
        field: [
            gettext("Enter a valid value.") if _repeats_input(item) else str(item.messages[0])
            for item in items
        ]
        for field, items in by_field.items()
    }


def _form_messages(form: Any) -> dict[str, list[str]]:
    from django.core.exceptions import ValidationError

    return _public_messages(ValidationError(dict(form.errors.as_data())))


def _convert_form(value: Any, spec: _Type, coerce: bool) -> Any:
    from django.http import QueryDict

    form_cls = spec.target
    if isinstance(value, form_cls) and value.is_bound:
        if value.is_valid():
            return value
        raise _FieldValidationError(_form_messages(value))
    if type(value) is not dict or any(type(k) is not str for k in value):
        raise ValueError
    assert spec.fields is not None
    allowed = {fname for fname, _fspec, _req in spec.fields}
    if any(k not in allowed for k in value):
        raise _FieldValidationError({"__all__": ["Undeclared field(s) were supplied."]})

    qd = QueryDict(mutable=True)
    for fname, _fspec, _req in spec.fields:
        if fname not in value:
            continue
        raw = value[fname]
        if raw is None:
            continue
        if isinstance(raw, bool):
            if raw:
                qd[fname] = "on"
            continue
        if isinstance(raw, list):
            qd.setlist(fname, [str(item) for item in raw])
        else:
            qd[fname] = str(raw)

    form = form_cls(data=qd)
    if not form.is_valid():
        errors = _form_messages(form)
        missing = tuple(
            fname
            for fname, _fspec, req in spec.fields
            if req and fname not in value and fname in errors
        )
        raise _FieldValidationError(errors, missing)
    return form


def _convert(value: Any, spec: _Type, coerce: bool) -> Any:
    kind = spec.kind
    if kind is Any:
        return value
    if kind == "optional":
        if value is None:
            return None
        assert spec.child is not None
        return _convert(value, spec.child, coerce)
    if kind == "dataclass":
        from django.core.exceptions import ValidationError

        if type(value) is spec.target:
            return value
        converted = _convert_structured_mapping(value, spec, coerce)
        try:
            return spec.target(**converted)
        except (ValueError, TypeError):
            raise _FieldValidationError({"__all__": ["Payload failed validation."]}) from None
        except ValidationError as exc:
            raise _FieldValidationError(_public_messages(exc)) from None
    if kind == "typeddict":
        return _convert_structured_mapping(value, spec, coerce)
    if kind == "form":
        return _convert_form(value, spec, coerce)
    if kind is list:
        if type(value) is not list:
            raise ValueError
        assert spec.child is not None
        return [_convert(item, spec.child, coerce) for item in value]
    if kind is dict:
        if type(value) is not dict or any(type(key) is not str for key in value):
            raise ValueError
        assert spec.child is not None
        return {key: _convert(item, spec.child, coerce) for key, item in value.items()}
    if type(value) is kind:
        if kind is float and not math.isfinite(value):
            raise ValueError
        if kind is Decimal:
            _check_decimal(value)
        return value
    if not coerce:
        raise ValueError
    if kind is float and type(value) is int:
        result = float(value)
        if not math.isfinite(result):
            raise ValueError
        return result
    if kind is Decimal and type(value) is int:
        result = Decimal(value)
        _check_decimal(result)
        return result
    if type(value) is not str or kind is str:
        raise ValueError
    text = value.strip(_ASCII_SPACE)
    if kind in (int, float, Decimal) and len(text) > MAX_NUMERIC_TEXT:
        raise ValueError
    if kind is int and _INTEGER.fullmatch(text):
        return int(text)
    if kind in (float, Decimal) and _NUMBER.fullmatch(text):
        if kind is float:
            number = float(text)
            if math.isfinite(number):
                return number
        else:
            decimal = Decimal(text)
            _check_decimal(decimal)
            return decimal
    if kind is bool:
        text = text.lower()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off"):
            return False
    if kind is UUID:
        return UUID(text)
    if kind is date and _DATE.fullmatch(text):
        return date.fromisoformat(text)
    raise ValueError


def _check_decimal(value: Decimal) -> None:
    if not value.is_finite():
        raise ValueError
    parts = value.as_tuple()
    if len(parts.digits) > MAX_NUMERIC_TEXT or abs(int(parts.exponent)) > MAX_DECIMAL_EXPONENT:
        raise ValueError


_MISMATCH_FALLBACK = "Arguments do not match the handler signature; check required, extra, duplicate and positional values."


def _keyword_names(signature: inspect.Signature, trusted: frozenset[str]) -> set[str]:
    """Declared names a client may supply by keyword."""
    return {
        name
        for name, p in signature.parameters.items()
        if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        and name not in trusted
    }


def _mismatch_message(
    signature: inspect.Signature,
    params: dict[str, Any],
    positional: list[Any] | tuple[Any, ...],
    trusted: frozenset[str],
) -> tuple[str, tuple[str, ...]]:
    """Say which rule a failed bind broke, from declared names and counts only.

    Never reads the ``TypeError`` text and never names or counts a client key
    that is not declared (ADR-036 D5): an undeclared key gets a fixed label.
    """
    kinds = inspect.Parameter
    declared = signature.parameters
    slots = [
        n
        for n, p in declared.items()
        if p.kind in (kinds.POSITIONAL_ONLY, kinds.POSITIONAL_OR_KEYWORD)
    ]
    has_var_positional = any(p.kind is kinds.VAR_POSITIONAL for p in declared.values())
    has_var_keyword = any(p.kind is kinds.VAR_KEYWORD for p in declared.values())
    parts: list[str] = []
    if not has_var_positional and len(positional) > len(slots):
        count = len([n for n in slots if n not in trusted])
        noun = "argument" if count == 1 else "arguments"
        parts.append(f"the handler takes {count} positional {noun}")
    filled = slots[: len(positional)]
    duplicate = [n for n in filled if n in params and n not in trusted]
    if duplicate:
        parts.append(
            "; ".join(f"'{n}' was supplied both positionally and by name" for n in duplicate)
        )
    positional_only = [
        n
        for n, p in declared.items()
        if p.kind is kinds.POSITIONAL_ONLY and n in params and n not in trusted
    ]
    if positional_only:
        parts.append("; ".join(f"'{n}' is positional-only" for n in positional_only))
    allowed = _keyword_names(signature, trusted)
    if not has_var_keyword and any(k not in allowed and k not in positional_only for k in params):
        parts.append("an undeclared argument was sent")
    covered = set(filled)
    missing = tuple(
        n
        for n, p in declared.items()
        if p.kind in (kinds.POSITIONAL_ONLY, kinds.POSITIONAL_OR_KEYWORD, kinds.KEYWORD_ONLY)
        and p.default is kinds.empty
        and n not in trusted
        and n not in covered
        and not (n in params and p.kind is not kinds.POSITIONAL_ONLY)
    )
    if missing:
        parts.append("a required argument is missing: " + ", ".join(f"'{n}'" for n in missing))
    if not parts:
        return _MISMATCH_FALLBACK, ()
    return f"Arguments do not match the handler signature: {'; '.join(parts)}.", missing


@dataclass(frozen=True)
class ParameterContract:
    """Compiled once from server-owned declarations; independent of transport.

    bind() returns inspect.BoundArguments, preserving positional-only and
    keyword-only semantics. No default value or annotation repr is published.
    """

    signature: inspect.Signature
    types: tuple[tuple[str, _Type], ...]
    trusted: frozenset[str] = frozenset()

    @classmethod
    def compile(
        cls, handler: Callable[..., Any], trusted: frozenset[str] = frozenset()
    ) -> "ParameterContract":
        """Compile ``handler``; ``trusted`` names framework-injected parameters.

        A trusted parameter is bound only from values the framework passes to
        ``bind(trusted=...)``: never straight from a client key or a positional
        value, never converted, and absent from the public metadata. Its type
        is the injecting framework code's responsibility (ADR-036 D5).

        "Trusted" means framework-checked, not server-originated. The one
        trusted parameter a client can influence is the ``Meta.event`` alias's
        ``component_id`` (#4185): the value is the client's string, taken out
        of the payload by ``validation.bind_declared_component_name`` and
        passed here only when it is empty or names a component the view class
        declares. It is never a server object.
        """
        try:
            signature = inspect.signature(handler)
        except (TypeError, ValueError):
            raise ContractError("Cannot inspect the handler's signature.") from None
        if len(signature.parameters) > MAX_COLLECTION:
            raise ContractError("Handler declares too many parameters.")
        for name in trusted:
            param = signature.parameters.get(name)
            if param is None or param.kind not in (param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY):
                raise ContractError(
                    f"Framework-supplied parameter '{name}' must be a named keyword parameter."
                )
        globalns, localns = declaration_namespaces(handler)
        compiled = []
        for name, param in signature.parameters.items():
            if name in trusted:
                continue
            if param.kind in (param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY) and (
                name in FRAMEWORK_ARGUMENT_NAMES or name.startswith("_")
            ):
                raise ContractError(
                    f"Parameter '{name}' uses a framework-reserved name; application "
                    "arguments cannot be named view_id, component_id or start with '_'."
                )
            annotation = param.annotation
            if annotation is not inspect.Parameter.empty:
                annotation = _resolve_annotation(name, annotation, globalns, localns)
            elif param.kind in (param.VAR_KEYWORD, param.VAR_POSITIONAL):
                annotation = Any
            else:
                raise ContractError(
                    f"Parameter '{name}' requires an annotation; use Any for unchecked input."
                )
            try:
                compiled.append((name, _compile_type(annotation)))
            except ContractError as exc:
                raise ContractError(f"Parameter '{name}': {exc}") from None
        # Binding only needs to know whether a default exists. Retaining the
        # actual object here would let a function-keyed cache retain its owner
        # through a default/owner/function cycle. Python applies real defaults
        # when the handler is called; never apply_defaults() to this call plan.
        binding_signature = signature.replace(
            parameters=[
                parameter.replace(
                    annotation=inspect.Parameter.empty,
                    default=(
                        _SERVER_DEFAULT
                        if parameter.default is not inspect.Parameter.empty
                        else inspect.Parameter.empty
                    ),
                )
                for parameter in signature.parameters.values()
            ],
            return_annotation=inspect.Signature.empty,
        )
        return cls(binding_signature, tuple(compiled), frozenset(trusted))

    def metadata(self) -> tuple[dict[str, Any], ...]:
        """Value-free public contract; defaults stay exclusively on the server."""
        entries: list[dict[str, Any]] = []
        for name, spec in self.types:
            item: dict[str, Any] = {
                "name": name,
                "kind": self.signature.parameters[name].kind.name.lower(),
                "type": spec.label,
                "required": self.signature.parameters[name].default is inspect.Parameter.empty
                and self.signature.parameters[name].kind
                not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD),
                "reduced_checking": spec.reduced_checking,
            }
            structured = spec.structured_fields()
            if structured is not None:
                item["fields"] = list(structured)
            entries.append(item)
        return tuple(entries)

    def _single_structured_param(self) -> tuple[str, _Type] | None:
        """If the handler declares exactly one keyword-capable structured payload parameter, return it."""
        candidates = [
            (name, spec)
            for name, spec in self.types
            if spec.structured_fields() is not None
            and self.signature.parameters[name].kind
            in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        ]
        if len(candidates) == 1:
            return candidates[0]
        return None

    def undeclared_keys(self, params: dict[str, Any]) -> list[str]:
        """Client keys no declared parameter can take (empty with a ``**``).

        For a server-side debug log only: never put these in a response.
        """
        if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in self.signature.parameters.values()):
            return []
        allowed = _keyword_names(self.signature, self.trusted)
        single = self._single_structured_param()
        if single is not None and single[0] not in params:
            fields = single[1].structured_fields()
            if fields:
                allowed = allowed | set(fields)
        return [k for k in params if type(k) is str and k not in allowed]

    def bind(
        self,
        params: dict[str, Any],
        positional: list[Any] | tuple[Any, ...] = (),
        *,
        coerce: bool = True,
        trusted: dict[str, Any] | None = None,
    ) -> inspect.BoundArguments:
        trusted = {} if trusted is None else trusted
        if set(trusted) != self.trusted:
            # A dispatcher bug, not client input: never bind a partial context.
            raise ContractError("Framework-supplied arguments do not match the contract.")
        if type(params) is not dict or type(positional) not in (list, tuple):
            raise ParameterError("Supply a parameter object and positional array.")
        _check_budget(params, positional)
        if any(type(key) is not str for key in params):
            raise ParameterError("Parameter names must be strings.")
        if any(key in self.trusted for key in params):
            raise ParameterError("A framework-supplied argument cannot be sent with the event.")
        effective_params = params
        single = self._single_structured_param()
        if (
            single is not None
            and not positional
            and single[0] not in params
            and not any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in self.signature.parameters.values()
            )
        ):
            payload_name, _payload_spec = single
            other_allowed = _keyword_names(self.signature, self.trusted) - {payload_name}
            payload_keys = {k: v for k, v in params.items() if k not in other_allowed}
            only_param = not other_allowed
            if payload_keys or (only_param and not params):
                effective_params = {k: v for k, v in params.items() if k in other_allowed}
                effective_params[payload_name] = payload_keys
        try:
            # A positional value that reaches a trusted slot collides with the
            # trusted keyword below and fails as a duplicate.
            bound = self.signature.bind(*positional, **effective_params, **trusted)
        except TypeError:
            # inspect's message can include an arbitrary client-supplied key, so
            # classify from the declared signature and counts instead.
            message, missing = _mismatch_message(
                self.signature, effective_params, positional, self.trusted
            )
            raise ParameterError(message, missing) from None
        for name, spec in self.types:
            if name not in bound.arguments:
                continue  # Python applies the server-owned default at invocation.
            value = bound.arguments[name]
            try:
                kind = self.signature.parameters[name].kind
                if kind is inspect.Parameter.VAR_POSITIONAL:
                    result = tuple(_convert(item, spec, coerce) for item in value)
                elif kind is inspect.Parameter.VAR_KEYWORD:
                    result = {key: _convert(item, spec, coerce) for key, item in value.items()}
                else:
                    result = _convert(value, spec, coerce)
                bound.arguments[name] = result
            except _FieldValidationError as exc:
                raise ParameterError(
                    f"Parameter '{name}' failed {spec.label} validation.",
                    missing=exc.missing,
                    field_errors=exc.field_errors,
                ) from None
            except (ValueError, TypeError, OverflowError, InvalidOperation):
                raise ParameterError(
                    f"Parameter '{name}' requires {spec.label}; supply a valid declared value."
                ) from None
        return bound
