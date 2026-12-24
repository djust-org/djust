- **Reads through a model method on the rows of a list work on a LiveView.**
  `{{ item.get_owner.name }}`, `{% for s in item.siblings %}{{ s.name }}{% endfor %}` and
  `{{ item.siblings.count }}` printed nothing when the rows came from a QuerySet or a list of
  models, and a loop printing a method's own items could fail the render with
  `'method' object is not iterable`. The method is now called and its result read as Django reads
  it, also for a property that returns models, and in the two loop forms that were empty on
  `DjustTemplateBackend`. A method marked `alters_data` is still never called.
