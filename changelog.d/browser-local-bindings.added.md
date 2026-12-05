- **Browser-local state bindings in LiveView templates.** Declare state with
  `data-dj-local` and derive presentation attributes with `data-dj-local-bind`.
  Native `set_local` and `toggle_local` commands update the nearest scope without
  a server event. Django checks and `djust_audit` inspect literal declarations.
