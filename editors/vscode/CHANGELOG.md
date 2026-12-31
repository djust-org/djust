# Changelog

## 0.1.0

- Initial release powered by `djust lsp --stdio` (#4532):
  - Inline diagnostics (`T019`, `T020`, `T021`, `T022`, `T030`, `T001`) with live cross-file refresh.
  - Go-to-Definition for `dj-*` handlers, `dj-value-*` parameters, `{{ state }}` fields, and `template_name`.
  - Autocomplete for exposed `state()` / `get_context_data()` keys, `@event_handler` names, typed `dj-value-*` params, and `dj-*` directives.
  - Hover docs, quick-fix code actions, TextMate syntax highlighting for `dj-*` / `dj-value-*`, and starter snippets.
