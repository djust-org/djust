# Islands: regions that load and update alone (djust 2.0+)

Use an island when one region of a page has slow or frequent queries and the rest should not
pay for them. Not for reusable UI with its own state: that is a component.

```python
from djust import LiveView, state
from djust.islands import island

class Dashboard(LiveView):
    template_name = "shop/dashboard.html"      # places it with {{ revenue }}
    period = state("week")

    @island("shop/_revenue.html", lazy=True, placeholder="shop/_wait.html", poll=30)
    def revenue(self):                         # returns the whole context of its template
        return {"rows": Order.objects.for_period(self.period)}
```

Rules:

- It loads again when a `self` value the method reads changes, when a table it read is written in
  this view, on `self.revenue.refresh()`, on `poll`, and on
  `dj-click="refresh_island" dj-value-name="revenue"`. With `live_queries = True` it also does
  when another request or a task writes the table. Do not write a refresh handler or a flag.
- When only islands changed, `get_context_data()` does not run. Do not rely on it for them.
- `lazy=True`: loads when scrolled into view, always after the event's answer. The placeholder
  gets `failed`.
- `lazy=True, stream=True, stream_timeout=5.0`: load while the page is being sent, and send the
  island at the end of the same response. The page answers no event until its last island is in or
  its `stream_timeout` has passed (then the connection loads it), so use it for loads under a few
  seconds. The method runs on its own thread: return data, set no state in it. With several server
  processes, Django's default cache must be shared, or the island loads twice.
- The method is sync, returns a dict, and never assigns to `self`.
- Use `select_related` / `prefetch_related` in it. Its template sees no page state and no request.
- Keep `dj-model` inputs in the page's template. Place each island once.
- `depends_on=["name"]` only for a value read through `getattr(self, name)`.

Full guide: `docs/website/guides/islands.md`.
