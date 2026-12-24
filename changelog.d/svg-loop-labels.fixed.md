- **SVG charts drawn in a loop keep their labels after an update.** With
  `{% for b in bars %}<rect .../><text>{{ b.name }}</text>{% endfor %}` in an `<svg>`, the first
  update put every existing `<text>` inside its `<rect>`, where a browser does not draw it. The
  same reuse of an earlier parse is no longer made for `<math>` or for blocks inside a `<p>`.
