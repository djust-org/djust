- **`DjustTemplateBackend` compares a `Decimal` and a `UUID` on a QuerySet's rows.** They were
  turned into text, so `{% if row.price > 5 %}` and `{% if row.ref == ref %}` were false for
  every row and `|add` and `|stringformat:".2f"` printed nothing. A row now keeps its `Decimal`
  (a custom filter handed `row.price` receives it, as in Django), and a `UUID` equals its text.
