---
table: settings
removed: Any key of `DJUST_CONFIG` that djust does not read
use: Correct the spelling, or keep a setting of your own outside the dictionary. djust ignored such a key before; it now raises `ImproperlyConfigured` at startup and names the nearest known key.
---
