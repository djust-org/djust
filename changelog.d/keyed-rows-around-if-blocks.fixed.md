- **Keyed rows with an `{% if %}` block between them could end up in the wrong order.**
  In a list such as `{% for m in messages %}{% if m.new_day %}<h3>…</h3>{% endif %}<p
  dj-key="{{ m.id }}">…</p>{% endfor %}`, deleting the first row, adding one at the top or
  reordering rows left a header above the wrong row, and it stayed there. Rows and blocks are
  now placed together. Rows that share a `dj-key` also keep separate ids, so a later update no
  longer changes the wrong one.
