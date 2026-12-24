- **Security hardening from the pre-2.0 review.**
  - HTTP API and `@server_function` calls check view access and run the `on_mount` hooks before
    `mount()`, as the other transports do.
  - WebSocket: a refused connection no longer frees another one's per-IP slot, frames that do not
    parse or are too large count towards the rate limit, and a `mount_batch` mounts at most
    `max_views_per_connection` views, each target once. Upload frames are refused once the session
    has ended.
  - Uploads: a slot that lists only MIME types checks the extension of a file sent without a type.
    A page view no longer leaves an empty temporary directory.
  - `DjustMainOnlyMiddleware` answers `Vary: X-Djust-Main-Only`.
  - Admin: `AdminPage(permission=...)` is enforced on the page itself, the Social Accounts page
    requires `socialaccount.view_socialaccount`, and logging out takes a POST.
  - The route map leaves out gated `live_session()` routes, and entries with a wrong prefix.
  - The component gallery is open under `DEBUG` or to staff (`DJUST_THEMING_GALLERY_PUBLIC`).
  - Service workers store no response that depends on the session, take pages from the network and
    leave event streams alone. `PWA_PRECACHE_URLS` are fetched without a session. Run
    `manage.py generate_sw` again to update a generated `sw.js`.
  - Nested defaults in `temporary_assigns` and in class-level components are copied for each view;
    a view that sets state before `super().__init__()` is no longer rendered once for several
    visitors; rows of two models in one list keep their own related objects.
  - `render_slot` escapes the `content` of a dict that is not a slot. Markup of a dict you build
    yourself needs `mark_safe`.
  - Presence keys that differ only in punctuation no longer share a channel group, and keys with
    spaces or `@` can be broadcast to.
  - A template that includes itself without end raises `RecursionError` instead of crashing the
    process.
  - A page served over HTTP is freed also when an object of its context holds the view.
  - Redis passwords are not logged, and `djust deploy --server` does not send a login saved for
    another server.
