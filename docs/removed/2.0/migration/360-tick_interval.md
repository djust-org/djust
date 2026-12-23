---
table: python
covers: tick_interval
removed: `tick_interval` on a view, in milliseconds
use: `tick_every`, in seconds like every other interval in the Python API: `tick_interval = 2000` becomes `tick_every = 2`. Refused with `ImproperlyConfigured` when the class is created and on the mount path.
---
