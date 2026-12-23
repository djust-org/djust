---
table: settings
covers: DJUST_WS_COMPRESSION, websocket_compression
removed: `DJUST_WS_COMPRESSION`, and `websocket_compression` in the settings dictionary
use: Delete it; djust never read it. The ASGI server negotiates WebSocket compression: `uvicorn --ws-per-message-deflate false` turns it off.
---
