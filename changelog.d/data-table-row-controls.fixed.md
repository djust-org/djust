- **Checkboxes and expand buttons work in clickable `{% data_table %}` rows.** With `row_click_event` or
  `row_url` set, clicks on the row's own controls were swallowed before they sent anything. They now send
  their event, and still do not open the row.
