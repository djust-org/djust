---
table: settings
covers: jit_cache_backend, jit_cache_dir, jit_redis_url, debug_components, component_wrapper_class, component_loading_class, loading_grouping_classes, PWA_ENABLED, PWA_SERVICE_WORKER_PATH, PWA_CONNECTION_TIMEOUT, PWA_MAX_OFFLINE_ACTIONS, PWA_RETRY_INTERVAL
removed: `loading_grouping_classes`, `PWA_ENABLED`, `PWA_SERVICE_WORKER_PATH`, `PWA_CONNECTION_TIMEOUT`, `PWA_MAX_OFFLINE_ACTIONS`, `PWA_RETRY_INTERVAL`, `jit_cache_backend`, `jit_cache_dir`, `jit_redis_url`, `debug_components`, `component_wrapper_class`, `component_loading_class` in the settings dictionary
use: Delete the key; djust never read it.
---
