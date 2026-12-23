- **Optimistic updates that roll back.** `JS.set_local(..., optimistic=True)` and
  `JS.toggle_local(..., optimistic=True)` show the result of the chain's next
  `push()` before the server answers. The answer settles the value to what the
  template declares in `data-dj-local`. An error, a refusal, a rate limit, a lost
  connection or no answer within 10 seconds restores the previous value and fires
  `djust:local-rollback`. Works over WebSocket, SSE and the HTTP fallback, with no
  wire change. System check `djust.T031` reports an optimistic write with no later
  push. The optimistic-updates tutorial now uses it.
