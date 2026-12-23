---
table: templates
removed: The browser events `dj:stale-assets`, `dj-mutation-fire`, `dj-viewport`, `dj-reorder` and `dj-resize`
use: `djust:stale-assets`, `djust:mutation`, `djust:viewport`, `djust:reorder` and `djust:resize`, prefixed like djust's other events. Change the name in each `addEventListener`; `detail` is unchanged. Nothing reports a listener on an old name, so search your JavaScript for them.
---
