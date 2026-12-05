"""Author-input contracts for the first three read-only composition blocks."""

from .contracts import Binding, Block, Columns, ListOf, ObjectProps, Rows, SourceAlias, Text

BUILTIN_BLOCKS = (
    Block(
        "SourcePanel",
        1,
        ObjectProps({"title": Text(), "source": SourceAlias()}),
        children=("Metrics", "DataTable"),
        max_children=8,
        source_scope="source",
    ),
    Block(
        "Metrics",
        1,
        ObjectProps(
            {
                "items": ListOf(
                    ObjectProps({"label": Text(80), "value": Binding("number", "display")}), 6
                )
            }
        ),
    ),
    Block(
        "DataTable",
        1,
        ObjectProps(
            {
                "title": Text(),
                "rows": Rows(),
                "columns": Columns(relative_to="rows"),
            }
        ),
    ),
)
