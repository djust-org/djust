"""Host-scoped, data-free compilation of the synthetic Case Review workspace."""

import json
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest

from djust.composition import (
    BUILTIN_BLOCKS,
    Argument,
    Catalog,
    CompositionError,
    Field,
    Source,
    Block,
    ObjectProps,
    Rows,
    Columns,
    compile_document,
)


def case_source():
    return Source(
        name="support.cases",
        revision=1,
        fields=(
            Field("totals.open", "number", ("display",)),
            Field("totals.overdue", "integer", ("display",)),
            Field("cases", "rows"),
            *(
                Field(f"cases[].{name}", "string", ("display",))
                for name in ("key", "summary", "owner", "status")
            ),
            Field("cases[].url", "uri", ("navigate",)),
        ),
        arguments=(Argument("scope", "string", choices=("all", "renewal_risk")),),
    )


@pytest.fixture
def catalog():
    return Catalog(blocks=BUILTIN_BLOCKS, sources=(case_source(),))


@pytest.fixture
def document():
    return json.loads((Path(__file__).parent / "fixtures/composition/case_review.json").read_text())


def test_compiles_case_review(document, catalog):
    plan = compile_document(document, catalog=catalog)
    assert [(s.alias, s.name, s.revision) for s in plan.sources] == [("queue", "support.cases", 1)]
    assert [child.id for child in plan.root.children] == ["counts", "cases"]
    assert [(f.path, f.use) for f in plan.sources[0].selections] == [
        ("totals.open", "display"),
        ("totals.overdue", "display"),
        ("cases[].key", "display"),
        ("cases[].summary", "display"),
        ("cases[].owner", "display"),
        ("cases[].status", "display"),
        ("cases[].url", "navigate"),
    ]
    assert plan.root.revision == 1
    assert plan == compile_document(
        document, catalog=Catalog(blocks=BUILTIN_BLOCKS, sources=(case_source(),))
    )
    columns = plan.root.children[1].props["columns"]
    assert [c["kind"] for c in columns] == ["text"] * 4 + ["link"]
    document["root"]["children"][1]["props"]["columns"][0]["label"] = "edited"
    assert columns[0]["label"] == "Case"
    with pytest.raises(TypeError):
        columns[0]["label"] = "changed"
    with pytest.raises(FrozenInstanceError):
        plan.root.revision = 7


@pytest.mark.parametrize(
    ("keys", "value", "code"),
    [
        (("version",), True, "document.version"),
        (("root", "type"), "Missing", "block.unknown"),
        (("data_bindings", "queue", "source"), "missing.source", "source.unknown"),
        (("data_bindings", "queue", "revision"), 2, "source.revision"),
        (("data_bindings", "queue", "revision"), True, "source.revision"),
        (("root", "props", "source"), "missing", "source.alias"),
        (("root", "children", 0, "id"), "review", "node.duplicate"),
        (("root", "children", 0, "props", "items", 0, "value", "path"), "cases", "field.type"),
        (("root", "children", 1, "props", "columns", 0, "field"), "missing", "field.unknown"),
        (("root", "children", 1, "props", "columns", 4, "kind"), "text", "field.use"),
        (("root", "children", 1, "props", "columns", 0, "kind"), "link", "field.use"),
        (("data_bindings", "queue", "args", "scope"), "private-literal", "argument.value"),
        (("data_bindings", "queue", "args", "unexpected"), "private-literal", "argument.unknown"),
        (("root", "props", "template"), "private-literal", "property.unknown"),
    ],
)
def test_structured_errors(document, catalog, keys, value, code):
    target = document
    for key in keys[:-1]:
        target = target[key]
    target[keys[-1]] = value
    with pytest.raises(CompositionError) as caught:
        compile_document(document, catalog=catalog)
    assert caught.value.code == code
    assert "private-literal" not in str(caught.value)
    if keys[-1] == "kind":
        assert caught.value.path == f"root.children[1].props.columns[{keys[-2]}].field"


def test_each_host_controls_its_own_vocabulary(document, catalog):
    src = case_source()
    limited = Catalog(blocks=BUILTIN_BLOCKS, sources=(replace(src, fields=src.fields[:-1]),))
    with pytest.raises(CompositionError, match="field.unknown"):
        compile_document(document, catalog=limited)
    assert compile_document(document, catalog=catalog).root.id == "review"
    manifest = json.loads(json.dumps(catalog.manifest()))
    table = next(b for b in manifest["blocks"] if b["name"] == "DataTable")
    assert table["props"]["columns"]["relative_to"] == "rows"
    assert manifest["sources"][0]["fields"][-1]["uses"] == ["navigate"]
    assert limited.manifest() != manifest


def test_duplicate_registrations():
    source = case_source()
    with pytest.raises(ValueError, match="duplicate"):
        Catalog(blocks=BUILTIN_BLOCKS, sources=(source, source))
    with pytest.raises(ValueError, match="duplicate"):
        Catalog(blocks=BUILTIN_BLOCKS * 2, sources=())


def test_manifest_child_choices_follow_host_allowlist():
    catalog = Catalog(blocks=[b for b in BUILTIN_BLOCKS if b.name != "DataTable"], sources=())
    panel = next(b for b in catalog.manifest()["blocks"] if b["name"] == "SourcePanel")
    assert panel["children"] == ["Metrics"]


def test_arguments_are_checked_and_pinned(document, catalog):
    document["data_bindings"]["queue"]["args"] = {"scope": "renewal_risk"}
    plan = compile_document(document, catalog=catalog)
    assert plan.sources[0].args == {"scope": "renewal_risk"}


def test_field_shapes_are_explicit():
    with pytest.raises(ValueError, match="kind"):
        Field("cases", "custom")
    with pytest.raises(ValueError, match="rows"):
        Source("support.cases", 1, (Field("missing[].key", "string", ("display",)),))


def test_tree_budgets_include_root_and_reset_between_compilations():
    layout = Block("Group", 2, ObjectProps({}), children=("Group",), max_children=60)
    catalog = Catalog(blocks=(layout,), sources=())

    def node(index, children=()):
        return {"id": f"n{index}", "type": "Group", "props": {}, "children": list(children)}

    def compile_root(root):
        return compile_document({"version": 1, "root": root}, catalog=catalog)

    full = node(0, (node(i) for i in range(1, 60)))
    assert len(compile_root(full).root.children) == 59
    full["children"].append(node(60))
    with pytest.raises(CompositionError, match="node.limit"):
        compile_root(full)
    deep = node(0)
    for i in range(1, 6):
        deep = node(i, [deep])
    assert compile_root(deep).root.id == "n5"
    with pytest.raises(CompositionError, match="node.limit"):
        compile_root(node(6, [deep]))


def test_columns_require_a_sibling_rows_declaration():
    with pytest.raises(ValueError, match="Rows"):
        ObjectProps({"columns": Columns("absent")})


@pytest.mark.parametrize("bad", [0, 101, True])
def test_table_row_budget_can_only_be_narrowed(bad):
    with pytest.raises(ValueError, match="100"):
        Rows(maximum=bad)


def test_missing_fields_and_unscoped_bindings(document, catalog):
    table = document["root"]["children"][1]
    with pytest.raises(CompositionError, match="source.scope"):
        compile_document({"version": 1, "root": table}, catalog=catalog)
    del table["props"]["rows"]
    with pytest.raises(CompositionError) as caught:
        compile_document(document, catalog=catalog)
    assert (caught.value.code, caught.value.path) == (
        "property.required",
        "root.children[1].props.rows",
    )


def test_metric_requires_one_value_from_the_source_root(document):
    source = case_source()
    source = replace(source, fields=(*source.fields, Field("cases[].cost", "number", ("display",))))
    catalog = Catalog(blocks=BUILTIN_BLOCKS, sources=(source,))
    document["root"]["children"][0]["props"]["items"][0]["value"]["path"] = "cases[].cost"
    with pytest.raises(CompositionError) as caught:
        compile_document(document, catalog=catalog)
    assert (caught.value.code, caught.value.path) == (
        "field.type",
        "root.children[0].props.items[0].value.path",
    )
