- **A dict keyed by objects renders as in Django.** `{% for customer, total in totals.items %}`
  with model instances as keys printed nothing for `{{ customer.name }}`, and of two customers
  with the same `__str__` only the last was shown. A key is now the object itself: attributes of
  a model, an enum member or a date can be read, a date key prints as `Feb. 3, 2024`, and
  `{% if customer in totals %}` finds it. A custom filter that is handed such a dict now gets the
  object keys, not their text.
