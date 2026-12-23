---
table: settings
covers: DJUST_VDOM_CACHE_ENABLED, DJUST_VDOM_CACHE_TTL_SECONDS, DJUST_VDOM_CACHE_MAX_ENTRIES, service_worker
removed: `DJUST_VDOM_CACHE_ENABLED`, `DJUST_VDOM_CACHE_TTL_SECONDS`, `DJUST_VDOM_CACHE_MAX_ENTRIES`, and `service_worker` in the settings dictionary
use: Delete it; the values never reached the service worker. `djust.registerServiceWorker({vdomCache: true})` in the page turns the cache on, and `DJUST_STATE_SNAPSHOT_ENABLED = False` turns signed client snapshots off. System checks `djust.C301`, `djust.C302` and `djust.C303` are retired.
---
