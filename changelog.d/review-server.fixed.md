- **Server fixes from a full code review**:
  - When an event handler raises, its queued redirect, push events and background work are dropped.
    They used to go out with the user's next event.
  - Presence: a user whose connection was silent for over a minute (a sleeping laptop, a throttled
    tab) returns to the list with the next ping. `untrack_presence()` leaves the room that was
    joined even if the attributes in `presence_key` changed since.
  - `consume_uploaded_entries()` consumes an entry also when the loop stops early (`break`,
    `return`, `next()`). The entry a handler raised on goes back to its slot.
  - `restart_tutorial` works.
  - `stream_to(target=...)` without `html=` sends the whole element when it contains elements of
    the same name.
  - A channel-layer error while a WebSocket closes no longer skips `disconnected()`.
  - A page with `live_queries = [Model]` refreshes after the live-query listener reconnects.
  - Database notifications work with a password that contains a space, quote or backslash, and
    `self.listen()` works from an `async def` handler.
