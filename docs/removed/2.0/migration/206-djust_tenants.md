---
table: settings
covers: DJUST_TENANTS
removed: `DJUST_TENANTS`
use: `DJUST_CONFIG`, with `TENANT_` before each key: `RESOLVER`, `REQUIRED`, `STRICT_MODE`, `AUDIT_BACKEND`, `AUDIT_CALLBACK`, `SECURITY_HEADERS` and `CSP_DEFAULT` become `TENANT_RESOLVER`, `TENANT_REQUIRED` and so on. Any `TENANT_*` key turns tenancy on; before, `DJUST_CONFIG` did so only with `TENANT_RESOLVER`.
---
