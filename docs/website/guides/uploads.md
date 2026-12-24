---
title: "File Uploads"
slug: uploads
section: guides
order: 3
level: intermediate
description: "Chunked file uploads over WebSocket with progress tracking and drag-and-drop"
---

# File Uploads

djust provides chunked binary file uploads over WebSocket, with client-side previews, progress tracking, drag-and-drop support, and server-side validation.

## What You Get

- **UploadMixin** -- Server-side configuration with `allow_upload()` and `consume_uploaded_entries()`
- **Chunked transfer** -- Files are split into 63KB chunks as binary WebSocket frames
- **Template directives** -- `dj-upload`, `dj-upload-drop`, `dj-upload-preview`, `dj-upload-progress`
- **Validation** -- File size limits, extension filtering, MIME type checking, magic byte verification
- **Progress tracking** -- Real-time updates via `djust:upload:progress` DOM events

Event parameters travel in a single WebSocket frame, which the server caps at `DJUST_CONFIG["max_message_size"]` (64 KB by default); a larger event is refused with the error code `message_too_large`. Send files, images and other large payloads with `UploadMixin`, whose chunks fit under that limit, instead of putting them in event parameters.

## Quick Start

### 1. Configure Uploads in Your View

```python
from uuid import uuid4

from djust import LiveView, state
from djust.uploads import UploadMixin
from djust.decorators import event_handler
from django.core.files.storage import default_storage

class ProfileView(UploadMixin, LiveView):
    template_name = 'profile.html'
    avatar_url = state("")

    def mount(self, request, **kwargs):
        self.allow_upload('avatar',
            accept='.jpg,.png,.webp',
            max_entries=1,
            max_file_size=5_000_000,  # 5MB
        )

    @event_handler()
    def save_avatar(self):
        for entry in self.consume_uploaded_entries('avatar'):
            # safe_client_name, never client_name: see the note below.
            path = default_storage.save(
                f'avatars/{uuid4().hex}/{entry.safe_client_name}', entry.file
            )
            self.avatar_url = default_storage.url(path)
```

> **Security: build storage paths from `entry.safe_client_name`, never `entry.client_name`.**
> `client_name` is the raw filename the browser sent and is attacker-controlled. A name like `../../x` raises `SuspiciousFileOperation` on `FileSystemStorage` and is a valid key on object stores (S3, GCS, Azure), where it can overwrite or misplace other objects (CWE-22 / CWE-73). `safe_client_name` is a basename with directory components, control bytes and `..`/dotfile tricks removed. Two users can still upload the same name, and some stores (S3 with django-storages' default settings, for example) overwrite an existing key, so the examples also add a server-generated `uuid4()` directory. Use `client_name` only for display, through normal auto-escaping.

### 2. Add Upload Elements to Your Template

```html
<form dj-submit="save_avatar">
    <input type="file" dj-upload="avatar">
    <div dj-upload-preview="avatar"></div>
    <div dj-upload-progress="avatar"></div>
    <button type="submit">Save</button>
</form>
```

### 3. Add Drag-and-Drop

```html
<div dj-upload-drop="avatar" class="drop-zone">
    <p>Drag and drop your avatar here</p>
    <input type="file" dj-upload="avatar">
    <div dj-upload-preview="avatar"></div>
</div>

<style>
.drop-zone { border: 2px dashed #ccc; padding: 2rem; text-align: center; }
.drop-zone.upload-dragover { border-color: #007bff; background: #f0f8ff; }
</style>
```

### Or use the `ImageUploadPreview` component

`ImageUploadPreview` wraps these directives for images: pass the slot name as `upload` and it renders the `dj-upload-drop` zone and the `dj-upload` input for you, and adds what a reader sees around them: a thumbnail per file the moment it is chosen or dropped (a browser object URL: nothing is read into memory or sent for the preview), a progress bar and Cancel while it uploads, Remove afterwards, and announcements for screen readers. The transfer, the progress events, the cancellation and every server-side check are the ones described on this page; the component adds no transport.

```python
class PhotosView(UploadMixin, LiveView):
    def mount(self, request, **kwargs):
        self.allow_upload("photos", accept="image/*", max_entries=5, max_file_size=5_000_000)
        self._upload = ImageUploadPreview(
            name="photos", upload="photos", max=5, max_size=5_000_000, event="photos_uploaded"
        )

    def get_context_data(self, **kwargs):
        return {**super().get_context_data(**kwargs), "upload": self._upload}

    @event_handler()
    def photos_uploaded(self, count: int):
        for entry in self.consume_uploaded_entries("photos"):
            ...  # as above: entry.safe_client_name, never entry.client_name
```

`accept`, `max` and `max_size` on the component are UX pre-checks only: a file that fails one is listed with the reason and never sent, which spares a wasted upload. The server still enforces what `allow_upload` says (and refuses SVG and other active content unless `allow_active_content=True`); keep the two in step. The component's `event` fires once a selection has finished uploading, with `count` (the browser's claim: display only; read what arrived with `consume_uploaded_entries`). If your Content-Security-Policy restricts `img-src`, allow `blob:` for the thumbnails (a blocked thumbnail falls back to a name-and-size row; uploads are unaffected).

## `allow_upload()` Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `name` | `str` | required | Upload slot name, referenced in templates as `dj-upload="name"` |
| `accept` | `str` | `""` | Comma-separated extensions or MIME types (e.g., `".jpg,.png"` or `"image/*"`) |
| `max_entries` | `int` | `1` | Maximum files the slot holds at once: uploads in flight and finished uploads not yet consumed (or cancelled) both count; a failed upload does not. Sets `multiple` automatically if > 1. |
| `max_file_size` | `int` | `10_000_000` | Maximum file size in bytes (default 10MB) |
| `chunk_size` | `int` | `64512` | Chunk size for transfer (default 63KB; clamped so a chunk frame, header included, fits `max_message_size`) |
| `auto_upload` | `bool` | `True` | Start upload immediately when files are selected |
| `timeout` | `float` or `None` | `None` | Seconds an upload may take from its registration (from the resume, for a resumed upload). An upload unfinished by then is cancelled: its writer is aborted with a `TimeoutError`, its entry dropped, and the browser told ("Upload timed out after N seconds."). `None` sets no limit. |
| `progress_hook` | `bool` | `False` | Call the view's `handle_upload_progress(name, entry)` at each 10% step the browser is sent (each step once). Needs that method on the view (`allow_upload` raises `ImproperlyConfigured` without it). See [Upload hooks](#upload-hooks-in-the-view). |

```python
# Single image
self.allow_upload('avatar', accept='.jpg,.png,.webp',
                  max_entries=1, max_file_size=5_000_000)

# Multiple documents
self.allow_upload('documents', accept='.pdf,.docx',
                  max_entries=10, max_file_size=20_000_000)

# An image that must arrive within a minute
self.allow_upload('photo', accept='image/*', max_file_size=5_000_000, timeout=60)
```

A finished upload holds its place in `max_entries` until your handler consumes it with `consume_uploaded_entries()` or drops it with `cancel_upload()`, so consume what you keep and cancel what you don't.

### Cancelling from the view

`self.cancel_upload(name, ref)` aborts the upload's writer and drops its entry. At the end of the turn the browser is told: `djust:upload:progress` fires with status `cancelled` and `error` "Upload cancelled by the server.", the client stops sending chunks, and a pending `djust.uploads.uploadFile()` promise rejects with that message.

## Upload hooks in the view

A view hears its uploads through optional methods. Define the ones you need; a view that defines none pays nothing (no turn, no render).

| Method | Called |
|--------|--------|
| `handle_upload_started(name, entry)` | After the server accepts the file's registration, and again after a resume (a resumed upload starts again; `entry.progress` shows what already arrived). |
| `handle_upload_progress(name, entry)` | Only on a slot with `progress_hook=True`: at each 10% step the browser is sent. A step is reported once, at the first chunk that reaches it (an upload in 3-byte chunks of 40 bytes reports 15, 22, 30, 45, 52, 60, 75, 82, 90, 100), so an upload calls it at most ten times however many chunks it has. |
| `handle_upload_finished(name, entry)` | After the upload completes (the writer closed, or the file was validated and written). `entry.writer_result` is set. |
| `handle_upload_failed(name, entry, reason)` | When the upload fails. `reason` is one of `"refused"` (the writer raised `UploadRefused`; its message is `entry.error`), `"too_large"` (over `max_file_size` or the announced size), `"timeout"` (the slot's `timeout=`), `"cancelled"` (the browser cancelled an upload in flight) or `"error"` (anything else: a writer fault, a content check, an upload stopped because its view was too busy to queue more of it, a second register of the same ref). |

`name` is the slot name. Each hook runs as a turn of the view, like a server push: in order with the view's other frames, under the render lock, followed by a render and the usual end-of-turn work (`push_event`, flash messages, `start_async`). Set `self._skip_render = True` in a hook to send no frame. A hook that raises is logged and renders nothing; the upload carries on as if the hook were absent.

When the socket carries several views, a hook is queued on its view's lane, after the frame that called for it: a slow hook holds up its own view's later frames (as a slow event handler does) but never the other views'.

```python
class DocumentView(UploadMixin, LiveView):
    status = state("")

    def mount(self, request, **kwargs):
        self.allow_upload("doc", accept=".pdf", writer=S3Writer, progress_hook=True)

    def handle_upload_started(self, name, entry):
        self.status = "Uploading %s..." % entry.client_name

    def handle_upload_progress(self, name, entry):
        self.status = "%d%%" % entry.progress

    def handle_upload_finished(self, name, entry):
        self.status = "Processing..."
        self.start_async(self._process, entry.writer_result)

    def handle_upload_failed(self, name, entry, reason):
        self.status = entry.error if reason == "refused" else "Upload failed (%s)" % reason
```

What calls no hook:

- The view's own `cancel_upload()`: the view already knows. A started, progress or finished hook also does not run for an upload the view cancelled or consumed before the hook's turn.
- A cancel of an upload that had already finished or failed, and the chunks that still arrive for a failed upload: `handle_upload_failed` runs once per upload.
- An upload refused at registration (type, size, `max_entries`): it never started.
- An upload dropped when the connection closes.

Uploads, and so these hooks, are WebSocket-only: the SSE transport and the HTTP fallback carry no file uploads.

## UploadEntry Properties

| Property | Type | Description |
|----------|------|-------------|
| `client_name` | `str` | Original filename as sent by the client (untrusted; display only) |
| `safe_client_name` | `str` | Path-safe basename of `client_name`; use this for storage paths and keys |
| `client_type` | `str` | MIME type |
| `client_size` | `int` | Expected file size in bytes |
| `data` | `bytes` | Complete file content |
| `file` | `BytesIO` | File-like object for Django's storage API |
| `progress` | `int` | Upload progress percentage (0-100) |
| `complete` | `bool` | Whether the upload is finished |
| `error` | `str` or `None` | Error message if validation failed |

## Template Directives

| Directive | Description |
|-----------|-------------|
| `dj-upload="name"` | Bind a file input to an upload slot. `accept` and `multiple` are set automatically. |
| `dj-upload-drop="name"` | Create a drag-and-drop zone. Adds `upload-dragover` CSS class during drag. |
| `dj-upload-preview="name"` | Container for image previews (auto-populated for image files). |
| `dj-upload-progress="name"` | Progress for the slot's running upload. Leave it empty and the client renders a `<progress>` (file name, bar, percent) per file; or put a bar inside it — a `.upload-progress-bar`, any `[role=progressbar]` track whose first child is the fill, or a `{% theme_progress %}` — and the client drives that bar instead. The container gets `data-upload-ref` / `data-upload-status` while an upload runs. |

With `djust.theming`, `theme_progress` passes extra keyword arguments through to its wrapper (underscores become hyphens), so a themed bar can be wired to a slot:

```html
{% theme_progress value=0 label="Uploading" dj_upload_progress="avatar" %}
```

Only one bar exists per container, so files uploaded one after another reuse it; an empty container renders one item per file.

## Client-Side Events

```javascript
window.addEventListener('djust:upload:progress', (e) => {
    // e.detail: {ref, progress, status, error, uploadName}
    // status: "uploading" | "complete" | "error" | "cancelled"
    // error: the server's reason for "error" / "cancelled", or null
    console.log(`${e.detail.uploadName}: ${e.detail.progress}%`);
});
```

## Example: Image Gallery Upload

```python
class GalleryView(UploadMixin, LiveView):
    template_name = 'gallery.html'
    images = state(default_factory=list)

    def mount(self, request, **kwargs):
        self.allow_upload('photos',
            accept='.jpg,.png,.webp,.gif',
            max_entries=5,
            max_file_size=10_000_000,
        )

    @event_handler()
    def upload_photos(self):
        for entry in self.consume_uploaded_entries('photos'):
            path = default_storage.save(
                f'gallery/{uuid4().hex}/{entry.safe_client_name}', entry.file
            )
            self.images.append({
                'url': default_storage.url(path),
                'name': entry.client_name,
            })
```

```html
<div dj-upload-drop="photos" class="drop-zone">
    <p>Drag photos here or click to browse</p>
    <input type="file" dj-upload="photos">
</div>

<div dj-upload-preview="photos" class="preview-grid"></div>
<div dj-upload-progress="photos"></div>

<button dj-click="upload_photos">Upload All</button>

<div class="gallery">
    {% for img in images %}
    <img src="{{ img.url }}" alt="{{ img.name }}">
    {% endfor %}
</div>
```

## Direct-to-S3 streaming with `UploadWriter`

By default, uploaded chunks are buffered into a temp file on the djust server, then your event handler reads the finished file via `entry.data` / `entry.file`. For large files or server-to-server pipelines (S3, GCS, Azure Blob, a CDN origin), you can bypass the server temp file entirely and pipe each chunk straight to its destination.

Pass an `UploadWriter` subclass to `allow_upload(writer=...)`. When a writer is configured, djust instantiates it lazily on the first chunk, calls `write_chunk(bytes)` for each client chunk, and calls `close()` on completion (or `abort(error)` on any failure path — including client cancellation, size-limit overflow, and WebSocket disconnect).

### The `UploadWriter` contract

```python
from djust.uploads import UploadWriter

class MyWriter(UploadWriter):
    # Constructor is called per-upload on the first chunk:
    #   (upload_id, filename, content_type, expected_size)

    def open(self) -> None:
        """Called exactly once before the first write_chunk.
        Raise to reject the upload (abort() is called with the exception)."""

    def write_chunk(self, chunk: bytes) -> None:
        """Called once per WebSocket binary frame with the raw bytes.
        Raise to abort the upload."""

    def close(self):
        """Called on successful completion. The return value is stored on
        UploadEntry.writer_result and is template-accessible."""
        return {"url": "..."}

    def abort(self, error: BaseException) -> None:
        """Called on ANY failure path with the raw exception.
        Must not raise (any exception is logged and swallowed).
        Use this to release server-side resources, e.g. AbortMultipartUpload."""
```

Guarantees:

- `open()` is called at most once.
- `write_chunk()` is never called before `open()` succeeds.
- After `close()` or `abort()` returns, no further methods are invoked on the instance.
- Writer instances are **isolated per upload** — no shared state across concurrent uploads.
- Writers are **synchronous**. If you need async I/O, use `sync_to_async` / `asyncio.run_coroutine_threadsafe` at the boundary inside your methods.

> **⚠ Security: never use `self.filename` verbatim as a destination path/key.**
> `self.filename` comes from the client-supplied `File.name` and is fully attacker-controlled. Strings like `../../etc/passwd`, absolute paths, URL-encoded nulls, or paths intended to overwrite other users' objects will all flow through verbatim unless you sanitize.
>
> **Always scope the destination to a safe namespace:** derive the S3 key (or filesystem path) from the authenticated user id, a server-generated UUID, and a sanitized basename. Example pattern used in the S3 writer below:
>
> ```python
> from pathlib import Path
> from uuid import uuid4
>
> def _safe_key(self) -> str:
>     safe = Path(self.filename).name  # strip any directory components
>     return f"uploads/user-{self.user_id}/{uuid4()}-{safe}"
> ```
>
> The `self.user_id` comes from your `__init__` override — pass the authenticated user at `allow_upload(writer=...)` time via a closure or factory. Never trust `self.filename` alone for routing.

### S3 multipart upload (full example)

<!-- doc-snippet-check: skip -->
```python
import boto3
from pathlib import Path
from uuid import uuid4
from djust import LiveView
from djust.decorators import event_handler
from djust.uploads import UploadMixin, BufferedUploadWriter

class S3MultipartWriter(BufferedUploadWriter):
    buffer_threshold = 5 * 1024 * 1024  # 5 MB — S3 MPU minimum part size

    def _safe_key(self) -> str:
        # Client-supplied filename is untrusted — strip directory components
        # and scope to a server-generated UUID namespace.
        safe = Path(self.filename).name
        return f"uploads/{uuid4()}-{safe}"

    def open(self):
        self._s3 = boto3.client("s3")
        self._key = self._safe_key()
        self._mpu = self._s3.create_multipart_upload(
            Bucket="my-bucket",
            Key=self._key,
            ContentType=self.content_type,
        )
        self._parts = []

    def on_part(self, part: bytes, part_num: int) -> None:
        resp = self._s3.upload_part(
            Bucket="my-bucket",
            Key=self._key,
            UploadId=self._mpu["UploadId"],
            PartNumber=part_num,
            Body=part,
        )
        self._parts.append({"ETag": resp["ETag"], "PartNumber": part_num})

    def on_complete(self):
        self._s3.complete_multipart_upload(
            Bucket="my-bucket",
            Key=self._key,
            UploadId=self._mpu["UploadId"],
            MultipartUpload={"Parts": self._parts},
        )
        return {
            "bucket": "my-bucket",
            "key": self._key,
            "url": f"https://my-bucket.s3.amazonaws.com/{self._key}",
        }

    def abort(self, error):
        mpu = getattr(self, "_mpu", None)
        if mpu:
            self._s3.abort_multipart_upload(
                Bucket="my-bucket",
                Key=self._key,
                UploadId=mpu["UploadId"],
            )


class UploadView(LiveView, UploadMixin):
    def mount(self, request, **kwargs):
        self.allow_upload(
            "asset",
            writer=S3MultipartWriter,
            max_file_size=500_000_000,  # 500 MB
            accept=".jpg,.png,.mp4",
        )

    @event_handler()
    def save_uploads(self):
        for entry in self.consume_uploaded_entries("asset"):
            # entry.writer_result is whatever on_complete() returned
            url = entry.writer_result["url"]
            # Persist the URL on your model, emit a toast, etc.
```

### Why `BufferedUploadWriter`?

Clients send whatever chunk size they send (djust's default is 64 KB per WebSocket binary frame). S3's multipart upload API requires every part except the last to be at least **5 MB**. `BufferedUploadWriter` accumulates raw client chunks into an internal buffer and emits `on_part(part, part_num)` calls aligned to your threshold — so you write S3-compliant code without thinking about the raw frame size. If you're targeting a destination with no minimum part size (a pure HTTP pipe, a local Ceph, a custom CDN API), subclass `UploadWriter` directly and handle chunks as they arrive.

### Error handling

`abort(error)` is called on **every** failure path with the raw exception object:

| Trigger | Exception passed to `abort()` |
|---------|-------------------------------|
| `open()` raised | the exception raised by `open()` |
| `write_chunk()` raised | the exception raised by `write_chunk()` |
| `close()` raised | the exception raised by `close()` |
| Total bytes exceeds `max_file_size` | `ValueError("File size exceeds limit (N bytes)")` |
| Client sent a cancel frame, or the view called `cancel_upload()` | `ConnectionAbortedError("upload cancelled")` |
| The slot's `timeout=` passed | `TimeoutError("Upload timed out after N seconds.")` |
| WebSocket session closed with upload in flight | `ConnectionAbortedError("session closed")` |

#### Refusing an upload

To refuse an upload with a reason the user should see (a size or content policy, a per-user quota), raise `djust.uploads.UploadRefused` from `open()`, `write_chunk()` or `close()`:

```python
from djust.uploads import UploadRefused, UploadWriter

class ImageWriter(UploadWriter):
    def write_chunk(self, chunk, chunk_index=0):
        if self.expected_size > 2_000_000:
            raise UploadRefused("Images must be under 2 MB.")
        ...
```

djust logs the refusal at WARNING without a traceback, aborts the writer, and sends the browser the exception's `message` (one line, at most 200 characters): it becomes the `error` of the `djust:upload:progress` event and of `entry.error`, and the message of the `uploadFile()` rejection. Only `message` is sent, never `sdk_exc` or anything else on the exception, so write it for the user and keep internal detail (bucket names, ARNs, URLs) out of it.

Any other exception is a fault: logged at ERROR with its traceback, and the browser gets fixed text ("Upload writer rejected chunk"). That includes the other `UploadError` subclasses (`UploadCredentialError`, `UploadNetworkError`, `UploadQuotaError`), which the object-storage backends raise for infrastructure failures and whose messages name the vendor.

If your own `abort()` implementation raises, djust logs the traceback and swallows it — a failing S3 `AbortMultipartUpload` is a cleanup problem, not a correctness problem for the rest of the view.

### Limitations of the writer path

- **No magic-byte validation.** The disk-buffered path runs magic-byte checks (e.g. verify a `.png` really starts with `\x89PNG`) because it has the full file. The writer path streams — if you need content validation, buffer the first N bytes yourself in `write_chunk()` and validate before forwarding.
- **`entry.data` / `entry.file` are empty.** The raw bytes never sat anywhere djust could hand them to you. Use `entry.writer_result` (whatever `close()` returned) instead.
- **No temp file cleanup required.** Because no temp file was created, `entry.cleanup()` is a no-op for writer uploads.

### Key-template convention for `s3_events`

When you use the S3 event webhook (`djust.contrib.uploads.s3_events.s3_event_webhook`) to receive `ObjectCreated` notifications and fire the `on_upload_complete(...)` hook, djust needs a way to map the incoming S3 key back to the `upload_id` that your app registered a hook against.

`parse_s3_event` does this by finding the **first UUID-shaped path segment** (32–36 hex/dash characters) in the object key. That means your presign step must produce keys that follow the convention:

```
uploads/<upload_id_uuid>/<original_filename>
```

or, when bucketing by tenant:

```
<tenant_id>/<upload_id_uuid>/<original_filename>
```

Both work because the parser scans **every** segment, not just the first — the first UUID-shaped segment wins.

**If no path segment looks UUID-shaped**, `upload_id` silently falls back to the full key, a `DEBUG` log entry is emitted on the `djust.contrib.uploads.s3_events` logger, and your hook **will not fire** (because it was registered under a UUID, not the full key). This is the #1 source of "my hook isn't being called" reports.

Debugging a silent hook:

```python
import logging
logging.getLogger("djust.contrib.uploads.s3_events").setLevel(logging.DEBUG)
```

Re-run the webhook delivery. The log will show the key that failed to match and the convention you need to follow.

**Alternative: custom upload-id routing.** If you embed the upload id elsewhere — an `x-amz-meta-upload-id` header, a JWT in the key prefix, a DB lookup keyed on the S3 key — parse the SNS payload yourself and bypass `parse_s3_event` entirely. The helper is a best-effort convention for the common case; it's not mandatory.

## Resumable uploads

Network hiccups, backgrounded mobile tabs, and brief WebSocket disconnects should not kill a long upload. Resumable uploads persist chunk-level state server-side so the page can pick the transfer up where it left off after a reconnect.

### How it works

Add `resumable=True` to an `allow_upload()` slot whose writer is a `ResumableUploadWriter` (see [ResumableUploadWriter](#resumableuploadwriter)). When the WebSocket drops mid-transfer, the upload ends with an error in the browser and the page starts it again with the same `ref` (see [Client-side behavior](#client-side-behavior)): the browser then sends an `upload_resume` message. The server replies with the bytes and chunk indices it has already received, and the client continues from there — no re-sending of already-received chunks.

When the WebSocket drops with an upload in flight, djust **suspends** a `ResumableUploadWriter` instead of aborting it: the state entry stays, and the inner writer (an open S3 multipart upload, say) is not aborted. The suspended upload waits for its client for up to 10 minutes (or the state's TTL, if shorter), at most 32 per process; past that, or when the cap is exceeded, the oldest is aborted as before. On reconnect the same session's `upload_resume` re-attaches it and the remaining chunks continue the same writer. A cancel, a writer error or a size-limit violation still aborts it and deletes the state. (Before 1.2.1 every disconnect aborted it, so resume never worked; #2972.)

Explicit views (the 2.0 default) resume too (#4175). The resume record is bound to the session that registered the upload and to the view's owner: its user, tenant and page (the route, or the slot of a view mounted beside the page). The binding is checked on `upload_resume`, on every chunk, complete and cancel frame, and by `UploadStatusView`. The page is the route the view was mounted on: after a `live_patch` or `live_redirect` that changes the path, a resume from the new path restarts at byte 0. Another session, user, tenant or page gets `not_found` (the same answer as for an unknown id), and a frame from a connection that does not own the upload is refused without affecting the upload. Offsets are kept server-side, and a chunk the server already has is skipped.

Uploads run over the WebSocket only: SSE carries no binary upload frames, and the HTTP fallback POST carries none either. The HTTP part of the protocol is `UploadStatusView` (`GET djust/uploads/<id>/status`), which applies the same owner check.

**Retention.** The resume record lives for `ttl_hours` (default 24 hours) in the state store. A suspended writer waits for its client for up to 10 minutes, at most 32 per process. The record is deleted when the upload finishes, is cancelled or aborted, or its suspended writer expires and is aborted.

Resume continues the live writer, so it works for a reconnect **to the same server process**. When the reconnect lands on another process, or after a server restart, the server answers `not_found` and the client starts over from byte 0 — even with a shared state store such as Redis, which only lets `UploadStatusView` report progress across processes.

### Enable it

```python
from djust.uploads import UploadMixin, ResumableUploadWriter

# MyWriter is any UploadWriter / BufferedUploadWriter subclass.
ResumableMyWriter = ResumableUploadWriter.with_inner(MyWriter)

class VideoUploadView(UploadMixin, LiveView):
    template_name = 'video_upload.html'

    def mount(self, request, **kwargs):
        self.allow_upload(
            'video',
            accept='.mp4,.mov,.webm',
            max_file_size=500_000_000,  # 500 MB
            writer=ResumableMyWriter,
            resumable=True,
        )
```

The client-side `dj-upload` directive handles the resume protocol automatically. Server-side chunk state is recorded only by a `ResumableUploadWriter`: with `resumable=True` and no such writer, nothing is persisted, the server answers the resume request with `not_found`, and the client starts over from byte 0.

### State stores

By default, chunk receipts are held in process memory (`InMemoryUploadState`). This works for single-process servers and the common dev-server case. For multi-process deployments (gunicorn, uvicorn workers), plug in a shared store so any worker can answer `UploadStatusView` and the owner check. A shared store does not by itself let an upload continue on another process: resuming needs the suspended writer, which lives in the process that received the earlier chunks.

#### RedisUploadState

There are no settings for the store. Construct `RedisUploadState` with a Redis client and install it as the process-wide default with `set_default_store()`, typically once in `AppConfig.ready()`:

```python
# apps.py
import redis
from django.apps import AppConfig
from djust.uploads.storage import RedisUploadState, set_default_store

class MyAppConfig(AppConfig):
    name = "myapp"

    def ready(self):
        set_default_store(
            RedisUploadState(redis.Redis.from_url("redis://localhost:6379/0"))
        )
```

`ResumableUploadWriter` uses the default store unless you bind one explicitly: `ResumableUploadWriter.with_inner(MyWriter, state_store=my_store, ttl_hours=48)`. State entries expire after 24 hours by default (`DEFAULT_TTL_SECONDS`).

#### Custom store

Implement the `UploadStateStore` protocol. It is **synchronous**: callers invoke the methods directly, so `async def` methods would return un-awaited coroutines.

```python
from djust.uploads.storage import set_default_store

class MyUploadStateStore:
    def get(self, upload_id: str) -> dict | None:
        # Return the state dict, or None if absent.
        ...

    def set(self, upload_id: str, state: dict, ttl: int) -> None:
        # Overwrite the entry and (re)set its expiry to ttl seconds.
        # Raise UploadStateTooLarge if the JSON-encoded state exceeds
        # MAX_STATE_SIZE_BYTES (16 KB).
        ...

    def update(self, upload_id: str, partial: dict) -> dict | None:
        # Merge partial into the existing entry and return it; return None
        # (and do nothing) if the entry doesn't exist. Keep the old TTL.
        ...

    def delete(self, upload_id: str) -> None:
        # Remove the entry; no-op if absent.
        ...

set_default_store(MyUploadStateStore())
```

Implementations must be thread-safe: chunks of one upload can arrive on different worker threads. `set_default_store()` raises `TypeError` for an object that doesn't satisfy the protocol.

### ResumableUploadWriter

For large files that also use a custom destination (S3, GCS, Azure Blob), wrap your writer with `ResumableUploadWriter.with_inner()`. Don't subclass `ResumableUploadWriter` directly or combine it with another writer by multiple inheritance: a class without a bound inner writer raises `RuntimeError` on the first chunk.

<!-- doc-snippet-check: skip -->
```python
from djust.uploads import ResumableUploadWriter

# S3MultipartWriter is the BufferedUploadWriter subclass from the
# "S3 multipart upload" section above; it needs no changes.
ResumableS3Writer = ResumableUploadWriter.with_inner(S3MultipartWriter, ttl_hours=24)

class VideoUploadView(UploadMixin, LiveView):
    def mount(self, request, **kwargs):
        self.allow_upload(
            "asset",
            writer=ResumableS3Writer,
            resumable=True,
            max_file_size=500_000_000,
        )
```

The wrapper delegates `open()`, `write_chunk()`, `close()` and `abort()` to the inner writer and adds the state-store integration: it forwards each new chunk to the inner writer and, once that succeeds, records the chunk index in the store. Chunks already recorded are skipped when a resumed upload replays them, so the inner writer does no offset handling of its own. It deletes the state entry on `close()` or `abort()`. If the store is unreachable when the writer is created, it logs a warning and the upload continues without resume support.

### Failure-mode matrix

| Failure | With `resumable=True` | Without |
|---------|----------------------|---------|
| WS drops, reconnects to the same process within 10 minutes | Resumes from the last chunk, on legacy and explicit views alike | Upload aborted |
| WS reconnect lands on another process | Restarts from byte 0 (the live writer is in the first process) | Upload aborted |
| Browser tab backgrounded (mobile) | Resumes on foreground if the WebSocket reconnects to the same process within 10 minutes | Upload aborted |
| Another session, user, tenant or page sends `upload_resume` | `not_found`; the owner's upload is not disturbed | n/a |
| Server process restart (in-memory store) | Upload aborted | Upload aborted |
| Server restart (Redis store) | Restarts from byte 0: the record survives, but the live writer does not | Upload aborted |
| Client closes tab | Upload aborted | Upload aborted |
| Second tab tries to resume same upload | Resume refused (`locked`); that tab starts a fresh upload | n/a |

### Client-side behavior

When the connection is lost, the browser client ends the running upload: `uploadFile()` rejects and `djust:upload:error` fires with `{file, uploadName, ref, error}`. The other files of the same selection are sent once the page is connected again. An upload is not resumed on its own. To resume one, call `window.djust.uploads.uploadFile(file, uploadName, {resumeRef: ref})` after the reconnect. The client:

1. Recorded the upload's `ref` in `IndexedDB` when it started, keyed by a file hint (name + size + lastModified), so the page can also find it after a reload (`window.djust.uploads.listResumableRecords()`). Without IndexedDB there is no record.
2. Sends `upload_resume {ref}`
3. Receives `upload_resumed {status, bytes_received, chunks_received}` and, when `status` is `"resumed"`, continues past the chunks the server already has
4. If the server answers `not_found` (state expired, or a different session) or `locked` (another session is resuming the same upload), falls back to starting over from byte 0

There is no separate progress status for the handshake: `djust:upload:progress` keeps reporting `uploading` / `complete` (and `error` / `cancelled`).

## Transfer rate

The server accepts upload frames at `rate_limit.upload_rate` per second (default 200) after a burst of `rate_limit.upload_burst` (default 400), per connection. It names both in its `connect` frame, and the browser client stays below them: with the default 63 KB chunks an upload runs at up to about 11 MB/s. Raise `upload_rate` for faster transfers on a fast network.

An upload that a client sends faster than that is stopped with an `error` ("The upload was sent faster than the server accepts; try again."), and an upload whose last frame arrives while bytes of the announced size are missing fails with "Upload incomplete". Neither is ever reported as complete.

## Best Practices

- **Set `max_file_size`** based on your needs. Client-side validation rejects oversized files before upload begins; server-side validates after all chunks arrive.
- **Use file extensions** (`.jpg,.png`) for simple filtering or MIME types (`image/*`) for broader categories. Server-side magic byte checking prevents extension spoofing.
- **Consume each finished file** with `consume_uploaded_entries()`, or call `cancel_upload()` for unwanted files. Temp files are cleaned up on WebSocket disconnect.
- **For large files**, increase `chunk_size` to reduce the number of WebSocket frames — or better, switch to `UploadWriter` and stream directly to your object store.
- **For direct-to-S3 uploads**, subclass `BufferedUploadWriter` (not `UploadWriter` directly) so you get S3-compliant 5 MB parts without buffering raw client chunks. Always implement `abort()` to call `AbortMultipartUpload` — otherwise failed uploads will leak stranded multipart uploads in your bucket that you'll keep paying for.
