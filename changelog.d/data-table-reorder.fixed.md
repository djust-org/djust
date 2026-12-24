- **Dragging a `{% data_table %}` column leaves it where you dropped it.** The browser moved the column and
  the server's update moved it again. The browser now only sends the new order, and the table changes when
  the view renders it. `DataTableMixin` now renders its columns in the new order; a view with its own
  reorder handler must do the same.
