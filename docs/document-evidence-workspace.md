# Document and Evidence Workspace

MailOps adapts the useful evidence-review patterns from the MIT-licensed
[`extend-hq/ui`](https://github.com/extend-hq/ui) project without migrating the existing dashboard
to React. The resulting surface is an evidence desk, not a generic file drive: every file is tied
to its source email or CRM record, current case/Beads work, revision, extraction, and human decision.

## Ingestion and identity

The normal Outlook sync reads attachment metadata for Inbox and Sent Items after the source message
is stored. It does not fetch attachment bytes during scheduled ingestion. Each attachment receives a
tenant-bound opaque `att_…` document ID derived from the company, Graph message ID, and Graph
attachment ID. The API never returns the Graph attachment ID.

`outlook_attachments` stores filename, reported MIME type, size, inline state, provider revision,
reconciliation status, and a SHA-256 only after bytes are explicitly inspected. The unique
`(company_id, message_id, provider_attachment_id)` constraint makes page replay and retry
idempotent. Inline images and disappeared attachments remain reconcilable but do not clutter the
business document browser.

Connected CRM metadata already normalized into `sales_documents` appears in the same workspace.
CRM storage references, signed URLs and raw provider payloads stay server-side. A CRM file remains
metadata-only until its connector implements the same bounded-content contract as Outlook.

## Secure previews

Opening an Outlook preview is an explicit local action:

1. The dashboard requests a 90-second ticket bound to company, opaque document ID, and loopback
   client address.
2. The server checks the declared size before contacting Graph and enforces a 15 MB maximum.
3. The bytes are fetched in memory with a bounded read.
4. Magic bytes—not the extension or Graph header—must identify PDF, JPEG, PNG, or WebP.
5. A conflicting declared MIME type blocks the preview.
6. The response is same-origin and includes `no-store`, `nosniff`, `SAMEORIGIN`, a same-origin
   resource policy, no referrer, and a restrictive CSP.
7. The service worker ignores every `/api/` request, including preview bytes.

SVG, HTML, scripts, unknown formats, item/reference attachments, and oversized files are explicitly
unavailable. Preview tickets are redacted from HTTP logs. Provider URLs, tokens, attachment bytes,
and attachment IDs are not written to logs or audit events.

## Local extraction and citations

Extraction runs only when the operator chooses **Extract facts**. It uses local tools when present:

- `pdftotext -bbox` for machine-readable PDF layout;
- `tesseract` TSV output for image OCR.
- optional `FrankenOCR` structured JSON as an offline fallback when a scanned PDF or complex image
  yields no usable text. MailOps does not download its model automatically.
- optional **vision OCR** as the last lane: a local model (e.g. `frob/unlimited-ocr:Q8_0`)
  served by the loopback Ollama daemon. Off unless configured with
  `document-ocr-configure --model <tag> --by <operator>` (loopback endpoint enforced;
  `--disable` turns it off; every change is audited as `document.ocr.configure`).
  Scanned PDFs are rasterized page by page with `pdftoppm` (first 10 pages) before
  entering this lane.

No document is sent to a cloud OCR service. Initial field patterns cover invoice number, unit,
amount, and due date. Every proposal records confidence, page, normalized bounding rectangle,
source excerpt, extractor/version, document revision, and extraction revision.

Vision-OCR grounding and citability: the model's `ocr` task prompt returns grounded
lines (`text [x1, y1, x2, y2]…` in a 0–1000 space), so facts from grounded output carry
a real **line-level** box and remain citable (extractor `unlimited-ocr-ollama`). Output
with no parseable boxes degrades to extractor `unlimited-ocr-ollama-text`: its facts
have an empty bbox and `citable: false`, and must be treated like Loci answers without
source-level citations — leads that require human verification, never proof of a
business fact.

The evidence review surface follows a source-and-facts split:

- a provenance ribbon identifies source, document revision, extraction revision, and authority;
- selecting a fact opens the cited PDF page or highlights the image region;
- financial, identity, legal, and commitment fields show their sensitivity;
- an operator may approve an exact value or reject it.

Approved extraction is still evidence—not an Outlook send, CRM mutation, payment instruction,
signature, legal commitment, or authoritative invoice transition. Each decision is stored in
`document_review_events` and bound to the exact document and extraction revisions. A changed
provider revision or content hash supersedes the extraction and forces fresh review.

## API surface

- `GET /api/documents` — sanitized tenant document index and current extraction proposals.
- `POST /api/documents/{id}/preview-ticket` — short-lived same-origin preview grant.
- `GET /api/documents/{id}/preview?ticket=…` — validated, no-store PDF/image bytes.
- `POST /api/documents/{id}/extract` — local cited extraction proposal.
- `POST /api/documents/{id}/facts/{fact_id}/review` — exact revision-bound approval/rejection.

Every POST requires the dashboard mutation-session token. No endpoint uploads, shares, sends,
moves, deletes, signs, pays, or writes to a CRM.

## Verification and operations

Run:

```bash
PYTHONPYCACHEPREFIX=/private/tmp/codex_pycache \
  python3 -m unittest discover -s tests -v
node --check velora_mailops/web/app.js
```

Before deployment, take an online SQLite backup, apply migration 5, verify `PRAGMA
integrity_check`, copy the runtime, add the non-secret Graph tenant/client/mailbox variables to the
dashboard launch agent, restart it, and confirm `/api/documents` reports `secure_preview: true`.

Local extraction is optional. If `pdftotext` or `tesseract` is unavailable, the UI presents a clear
manual-review state; it does not silently invent values. FrankenOCR is discovered only from an
already-installed local `focr` executable. Each run uses a mode-`0600` temporary input and a private
`FOCR_RUN_STORE`, deletes both after parsing, records the local binary version plus model metadata
when the CLI reports it, and never uploads the document. Its roughly 4.16 GB default model must be installed or
placed on another volume by an operator after storage and redistribution-license review.
