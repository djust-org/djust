- **`DjustTemplateBackend` renders the rows of a `.values()` QuerySet.** `{{ row.name }}` over
  `Model.objects.values("name")` printed nothing, with no error, and looping over `row.items`
  raised. The rows now reach the template as Django hands them out, as they already did on a
  LiveView.
