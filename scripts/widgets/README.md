# Build the notes editor

The notes editor is a Svelte 5 widget. The build writes `notes.js` and
`notes.LICENSE.txt` under `python/djust/static/djust/widgets/`.

From the repository root, run:

```sh
npm --prefix scripts/widgets ci --ignore-scripts
npm --prefix scripts/widgets run build
```

If needed, install Chromium for Playwright:

```sh
uv run --no-project --with playwright==1.65.2 playwright install chromium
```

Run the browser checks against the generated asset:

```sh
uv run --no-project --with playwright==1.65.2 python scripts/widgets/test_notes.py
```

Load `notes.js` after the djust widget registry is available. The asset registers
`notes-editor` as a classic browser script. The `text` prop sets the initial
draft. Later prop snapshots refresh the visible label and revision.
