- **Islands: a region of the page that loads its own data and updates alone.**
  `@island("app/_revenue.html", lazy=True, poll=30)` from `djust.islands` turns a
  LiveView method into a region the page places with `{{ revenue }}`. djust keeps
  its markup, and loads it again when a view value the method reads changes, when
  a table it read is written, or on `self.revenue.refresh()`, a poll or
  `dj-click="refresh_island"`. When only islands are out of date the page is not
  rendered: `get_context_data()` does not run and each island is patched in
  place. A lazy island loads when it scrolls into view. No new `dj-*` attribute,
  setting or client code. Tests in `python/djust/tests/test_islands.py`; see the
  [Islands guide](docs/website/guides/islands.md).
