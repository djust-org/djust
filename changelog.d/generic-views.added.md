- **Ready-made list, detail and form views: `LiveListView`, `LiveDetailView`, `LiveCreateView`,
  `LiveUpdateView` and `LiveFormView` in `djust.generic`.** Django's generic views as LiveViews.
  Declare the model and its fields and each page works with its default template. The list keeps
  search, filters, sorting and paging in the URL, so it can be bookmarked and walked with Back and
  Forward, and it accepts only the fields it declares. The detail and update views look up and
  authorize their record before every event, as `ModelFormMixin` does. Put them in your own layout
  by overriding one base template. See `docs/website/guides/generic-views.md`.
