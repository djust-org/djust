- **`{% theme_input %}`, `{% theme_textarea %}` and `{% theme_checkbox %}` keep `value=0`.** They dropped it,
  so an edit form showed a stored 0 as an empty field and saved it as empty.
