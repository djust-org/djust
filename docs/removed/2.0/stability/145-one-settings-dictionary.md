### `LIVEVIEW_CONFIG`, `DJUST_TENANTS` and `DJUST_PWA_*` → `DJUST_CONFIG`

djust `2.0.0` reads one settings dictionary. Startup raises
`ImproperlyConfigured` while an old name is set, and for any key of
`DJUST_CONFIG` that djust does not read. The keys nothing read
(`websocket_compression`, `loading_grouping_classes`, `service_worker`) and the
second name `csp_strict_styles` are refused too. The system checks
`djust.C301`, `djust.C302`, `djust.C303` and `djust.C039`, which looked at those
keys, are retired; their IDs are not reused.

<!-- doc-snippet-check: anti-pattern -->
```python
# Before (removed: raises ImproperlyConfigured)
LIVEVIEW_CONFIG = {"worker_threads": True}
DJUST_TENANTS = {"REQUIRED": True}
DJUST_PWA_NAME = "Orders"
```

```python
# After
DJUST_CONFIG = {"worker_threads": True, "TENANT_REQUIRED": True, "PWA_NAME": "Orders"}
```
