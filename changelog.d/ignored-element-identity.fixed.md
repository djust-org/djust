- **A `dj-update="ignore"` element no longer shows another element's content.** The server
  matched ignored elements by position and tag, so a card added above two ignored cards showed
  the first card's content, a chart that replaced a "Loading" element never appeared, and
  removing an error message above a chart replaced the chart. An ignored element is now matched
  by its `dj-key`, its `id`, or by being the only ignored element of its tag among its siblings.
  An element that becomes ignored shows the content of that render first. An ignored element
  whose `id` or `dj-key` changes is a new element and is replaced, so keep its `id` the same
  across renders.
