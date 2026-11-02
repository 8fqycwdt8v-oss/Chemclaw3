# D-2026-11-01-an-image-upload-keeps-its-bytes-for-the-structure-reader — a PNG or JPEG upload is kept as bytes so a structure in it can be read; documents stay text

**Status:** accepted · **Date:** 2026-11-01 · **Decided by:** the owner (option 3, PNG and JPEG only, the 360,000-byte cap, and the name-to-bytes table)

## Context

A chemist often has a structure only as a picture: a crop from a paper, a patent, a slide or a
whiteboard photo. The fleet's `ocsr` server (Chemclaw3-mcp) exposes
`structure_from_image(image_base64, hand_drawn=False)`, which reads ONE drawn structure into SMILES
with the DECIMER model and grades it (`needs_review`, `min_token_confidence`). Two things stood in
the way here:

- An upload kept only its parsed text, and an image was refused at parse ("Spectra and image
  formats need OCR/vision ingestion"). The bytes a reader needs were never stored, by
  [D-2026-10-04-an-upload-is-session-state-not-pod-state](D-2026-10-04-an-upload-is-session-state-not-pod-state.md),
  whose revisit trigger is exactly this: "a deployment needs to keep the original bytes of an
  upload".
- Nothing passes an attachment's bytes into a connector tool's argument. The model must never type
  base64 itself: a 300 kB image is about 400 k characters of output, billed, slow and corruptible.

Sizes that bound the choice: a queued call's arguments travel in the Temporal workflow input, where
the SDK warns above 512 KB per payload, and the fleet server caps a request body at 1 MB. Base64
grows bytes by 4/3, so 360,000 image bytes encode to at most 480,000 characters, leaving about 32 KB
for the JSON envelope, the tool name and `hand_drawn` under the 512 KB warning.

## Options

1. **Keep refusing images.** Nothing changes; the capability the fleet now ships stays unreachable,
   and the chemist retypes a structure as a SMILES the model guesses from a description.
2. **Keep image bytes in an object store** (S3/ODF bucket), referenced from `session_attachments`.
   New infrastructure and a credential, an egress or in-cluster dependency, and a second place that
   session delete, erasure, eviction and retention must each reach — for at most ten files of at
   most 360 kB per conversation.
3. **Keep image bytes in Postgres, in a nullable `bytea` column on `session_attachments`.** Same
   row, same database as the transcript, so the four disposals the text already has (eviction,
   session delete, erasure, retention) take the bytes with no new code path; the per-session byte
   bound counts the image bytes. Documents keep text-only storage.
4. **Let the model pass base64 it reads from `read_attachment`.** Rejected without a prototype: the
   model would copy hundreds of thousands of characters through its context and its output.

## Decision

**Option 3, for PNG and JPEG only, with the attachment resolved to bytes inside the call.**

- **What is kept.** An upload is an image when its *bytes* start with the PNG or JPEG signature and
  carry a readable header (`ingest/documents/image.py`); the extension or declared type alone never
  decides. Its bytes go into `session_attachments.image` (migration 136), its `body` holds a one-line
  description written here (format and pixel size), never parsed content. Cap:
  `attachment_max_image_bytes` = 360,000, the derivation above. A file named `.png`/`.jpg` whose
  bytes are not one is refused; other image formats keep the parse refusal.
- **The model names the image; the call carries the bytes.** A small table in
  `connectors/attached_image.py` maps `("ocsr", "structure_from_image")`'s `image_base64` to a
  model-facing `image_attachment` (the upload's name, as `list_attachments` shows it). The bound
  tool's schema shows `image_attachment`, and an interceptor placed **outermost**, before the queue,
  replaces it with the base64 of that upload's stored bytes in the turn's session. A missing,
  dropped or non-image name is refused as a tool error; no call is made with empty bytes.
- **Before the queue, so dedup is by content.** `queued_workflow_id` hashes the arguments and is
  shared across a tenant's sessions; resolving first makes it a function of the image, never of a
  session-local file name.
- **The record keeps the name.** Middleware, audit and checkpoints see the model's call, so they
  record `image_attachment`, never the bytes.
- **A reading is untrusted, machine-read data, never evidence.** The server's answer is framed like
  every other out-of-process result and carries its own `needs_review`; it is a transcription of a
  picture, not an identification of what was in the flask.
- `list_attachments` lists an image with its type, byte size and pixel size; `read_attachment`
  refuses it and points to `structure_from_image`.

This supersedes D-2026-10-04 **in part**: for images only, the bytes are stored. Its sentence "the
parsed text is stored, not the uploaded bytes" still holds for every document.

## Declined

- **Refusing images (option 1)**: declined, the capability is real and graded.
- **An object store (option 2)**: declined at this size.
  Revisit when: an image cap above what one Temporal payload carries is needed, or
  `session_attachments` shows up as a material share of the session database in
  `pg_total_relation_size`.
- **Model-typed base64 (option 4)**: declined.
  Revisit when: never as a path for bytes the system already holds.
- **Other image formats (GIF, TIFF, WebP, BMP)** and spectra images: declined for now; the server
  reads them, but PNG and JPEG are what a screenshot or phone gives.
  Revisit when: a chemist's upload in another format is refused and the server's reading of it is
  measured.

## Consequences

- `tests/test_attachments.py` holds the store half (bytes kept, dropped on eviction, deleted with the
  session, an erasure and retention) and the tool half (listing, refusal to read);
  `tests/test_attached_image.py` holds the interceptor (resolves, refuses, runs before the queue so
  the workflow id follows the bytes, the model's call keeps the name).
- A rollback to a pre-136 image leaves the column unread: an image upload lists as an empty
  document there, and its bytes stay until the row goes (the runbook's rollback table).
- When the `ocsr` connector arrives with the `chemclaw-contracts` pin, it binds through this table
  with no further edit here.

Revisit when: the fleet adds a second tool taking an image argument (it joins the table), or a
connector's advertised schema stops naming `image_base64` (the rewrite then logs and the call is
refused until the table follows).
