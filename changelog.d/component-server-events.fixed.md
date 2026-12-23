- **`push_toast()`, `{% streaming_text %}`, `{% live_counter %}`, `{% connection_status %}`,
  `{% infinite_scroll %}` and `{% countdown %}` work.** Their scripts waited for browser events the client
  never sends. Server pushes now reach them, the status bar follows the connection, infinite scroll sends
  its load event when the end of the list comes into view, and a countdown sends its event when it
  reaches zero on the page.
