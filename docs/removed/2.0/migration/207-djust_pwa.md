---
table: settings
covers: DJUST_PWA_NAME, DJUST_PWA_SHORT_NAME, DJUST_PWA_DESCRIPTION, DJUST_PWA_BACKGROUND_COLOR, DJUST_PWA_THEME_COLOR
removed: `DJUST_PWA_NAME`, `DJUST_PWA_SHORT_NAME`, `DJUST_PWA_DESCRIPTION`, `DJUST_PWA_BACKGROUND_COLOR`, `DJUST_PWA_THEME_COLOR`
use: `PWA_NAME`, `PWA_SHORT_NAME`, `PWA_DESCRIPTION`, `PWA_BACKGROUND_COLOR`, `PWA_THEME_COLOR` in `DJUST_CONFIG`, which the PWA tags, `generate_sw` and the manifest view now all read. Without a setting the theme color is `#007bff` everywhere; the manifest view used `#000000`.
---
