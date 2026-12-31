---
table: templates
removed: `window.setCacheConfig`, `window.djust.setCacheConfig()`, `window.djust.clearCache()`, `window.djust.invalidateCache()`
use: Delete the call. `@cache` keeps its results on the server, and drops them when the view's other state changes or it writes to the database.
---
