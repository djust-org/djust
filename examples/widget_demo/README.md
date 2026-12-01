# Native widget verification demo

Run this standalone Django project to check native djust widgets against collected static files.
The app uses the prebuilt `djust/widgets/notes.js` shipped with djust.

From the repository root, use the checkout's djust environment with Uvicorn, pytest and Playwright installed.
Install Chromium once with `uv run --no-sync python -m playwright install chromium`.

```sh
uv run --no-sync python examples/widget_demo/manage.py migrate
uv run --no-sync python examples/widget_demo/manage.py collectstatic --noinput
uv run --no-sync python -m uvicorn --app-dir examples/widget_demo widget_demo.asgi:application --host 127.0.0.1 --port 64747
```

The demo serves collected files from `STATIC_ROOT` on loopback. It keeps SQLite and the collected files in
`examples/widget_demo/` by default. To put them elsewhere, set `WIDGET_DEMO_DATA_DIR` to an existing directory
before running all three commands.

To verify a release wheel, install it and `uvicorn[standard]` in a fresh virtual
environment. Run the same commands with that environment's Python.
The consuming app needs only the wheel and Django staticfiles.

| Route | What to check |
| --- | --- |
| `/tutorial/` | Follow the HTML tutorial and try the editor while reading the Django template and LiveView code. |
| `/` | Update the left editor's revision, save both drafts, and remove and restore the right editor. |
| `/bare/` | Increment the LiveView counter without requesting the notes asset. |
| `/late/` | Insert the first editor and watch the browser request the hashed notes asset. |

With the server running, run the matrix from the repository root.

```sh
uv run --no-sync python -m pytest tests/playwright/test_native_widgets.py -q
```

Set `DJUST_BASE_URL` to use a different address for this demo server. Set `DJUST_BROWSER_CHANNEL` to use an
installed Chromium channel. The tests check WebSocket and HTTP events, WebSocket HTML recovery, and the
nonce-based script policy.
