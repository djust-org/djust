- **Saving a djust admin change page no longer clears related rows or seconds you did not touch.** The
  foreign-key and many-to-many selects offered the first 100 rows, so a value past them was missing
  from the page and Save stored it as empty. The current values are now always among the options, the
  options follow the form field (its queryset and `limit_choices_to`), and date-time and time fields
  keep their seconds.
