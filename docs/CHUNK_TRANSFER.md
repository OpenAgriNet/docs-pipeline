# Chunk export and import (#63)

## Focused slices

| Slice | Issue | Scope / dependency |
|---|---|---|
| 1 | [#183](https://github.com/OpenAgriNet/docs-pipeline/issues/183) | Portable format and complete, tenant-scoped export API |
| 2 | [#184](https://github.com/OpenAgriNet/docs-pipeline/issues/184) | Authenticated document / filtered-result downloads; depends on 1 |
| 3 | [#185](https://github.com/OpenAgriNet/docs-pipeline/issues/185) | Whole-file validation, create-only SQL records, tags and optional PDF; depends on 1 |
| 4 | [#186](https://github.com/OpenAgriNet/docs-pipeline/issues/186) | DEV-only import API, ingestion/job orchestration and verification; depends on 3 |
| 5 | [#187](https://github.com/OpenAgriNet/docs-pipeline/issues/187) | Upload form, progress and optional PDF navigation; depends on 4 |

Imports finish as `completed` after verification in an explicitly configured DEV
destination. Production approval is separate work; main does not currently have
an `approval_for_prod` stage. This feature does not choose or deploy a backend.

## Export API (slice 1)

- `GET /documents/{workflow_id}/chunks/export?format=json|csv`
- `GET /chunks/export?format=json|csv&q=...&tags=...&stage=...`
- Both support `include_excluded=true` (default false).
- Both require the same search permission and tenant scope as chunk reads.
- The cross-document endpoint applies the same keyword, inline-tag, repeated-tag,
  stage and exclusion predicates as `/chunks/search`. It exports **all** matches;
  there is no limit or offset. Rows and their tags come from one SQLite snapshot.
- Results stream as attachments named `chunks.json` or `chunks.csv`. These are
  saved SQL chunks, not pending browser edits or backend embedding payloads.
- Search/export filters use the same effective text as chunk reads: a non-empty
  saved edit, otherwise the original text. Interrupted downloads release their
  SQLite snapshot, including cancellation during a row fetch. Storage or
  serialization errors abort the transfer; clients must finish reading/parsing
  the response before treating it as a successful download.
- The older `/documents/{workflow_id}/export/chunks` remains compatible.

## Portable format, version 2

JSON is the canonical, exact transfer format: an array of objects with unmodified
Unicode text, JSON types and null/empty-string distinctions. `text` is the
authoritative editable content; `domain_tags` is the authoritative editable tag
list. `original_text`, `edited_text` and `domain_tag_metadata` preserve history.
They must not overwrite edits to those authoritative fields on import.
Existing `*_json` provenance fields remain their original JSON strings.

| Fields | Meaning |
|---|---|
| `schema_version` | `2` |
| `chunk_number`, `text` | Original numbering (including gaps), effective saved edited/original text |
| `original_text`, `edited_text`, `token_count` | Saved text history and stored count |
| `section_title`, `content_type`, `is_reference`, `is_excluded` | Content metadata and exclusion flag |
| `page_start`, `page_end`, `source_page_numbers_json`, `source_spans_json` | Source location |
| `domain_tags` | Sorted `dimension:value` strings |
| `domain_tag_metadata` | Tag objects including dimension, value, source and timestamps |
| `is_reviewed`, `reviewer_notes`, `chunk_version` | Review/version provenance |
| `chunking_provider`, `chunking_model`, `chunking_config_json`, `chunking_run_id` | Chunk-generation provenance |
| `source_workflow_id`, `source_document_id`, `source_filename`, `source_instance` | Source ownership/provenance, never authority for import |
| `source_display_name`, `source_stage` | Saved display name and processing stage, including work still in progress |
| `source_query_enabled`, `source_is_disabled` | Document search/deletion context; distinct from chunk exclusion |
| `exported_at` | One UTC ISO timestamp for the entire download |

Document context, chunk rows and tags come from the same database snapshot.
`exported_at` identifies the download time, not the time the document was indexed.
This exports SQL's saved chunks, not a Qdrant backup or proof of searchability.

### CSV encoding

CSV has the same fields plus `csv_encoding=backslash-v1`, UTF-8 with a BOM and all
cells quoted by the CSV writer. Booleans, numbers and nested values use JSON
encoding; existing `*_json` string fields remain strings. Formula-like textual
cells are prefixed with a **visible, literal backslash** instead of relying on
spreadsheet-specific quote/tab escapes. The database and JSON text never change.

The prefix applies to strings beginning with `=`, `+`, `-`, `@`, their full-width
variants, a quote, whitespace or a control/format character. Literal leading
backslashes are also escaped, making the encoding unambiguous. A lone backslash
encodes an empty string; a blank CSV cell encodes null.

| Saved string | CSV cell value (after CSV parsing) | Decoded value |
|---|---|---|
| `=1+1` | `\=1+1` | `=1+1` |
| `\literal` | `\\literal` | `\literal` |
| empty string | `\` | empty string |
| null | blank | null |

`pipeline.services.chunk_transfer.decode_csv_record` reverses this encoding and
checks its marker/version. It is a file-format helper, not an upload endpoint or
import validator. CSV import code must decode marked rows before validation;
third-party unmarked CSV needs its own explicit parsing path. Do not remove
backslashes indiscriminately from ordinary files.

[OWASP documents spreadsheet-dependent CSV interpretation and save/reopen
limitations](https://owasp.org/www-community/attacks/CSV_Injection). Prefer JSON
when text and provenance must remain exact. CSV quoting does not force a
spreadsheet to preserve a cell's type or length.

#### Editing in a spreadsheet

Use **JSON for exact transfer**, including long chunk text. The download menu and
prepared-chunk upload form show this recommendation and expandable CSV guidance.
CSV remains available for deliberate spreadsheet edits; the app does not truncate
values or change the transfer format to fit a spreadsheet.

1. Keep an untouched export. Import CSV with UTF-8 and a comma separator, rather
   than relying on automatic opening. Set text/provenance columns to **Text** so
   IDs, dates and numeric-looking text are not converted. In Google Sheets, use
   **File → Import**, choose **Comma** and turn off **Convert text to numbers,
   dates, and formulas**. Merely opening an uploaded CSV through automatic Drive
   conversion does not apply this setting. In Calc, enable
   **Format quoted field as text**. In Excel, use **Data → From Text/CSV**, then
   **Transform Data** to set text columns to Text before loading; remove or adjust
   automatic type-conversion steps. [Microsoft explains text import and automatic
   conversion](https://support.microsoft.com/en-us/excel/keeping-leading-zeros-and-large-numbers).
2. Edit `text` and `domain_tags`, not historical `original_text` or `edited_text`.
   For pipeline exports, retain every header, `csv_encoding=backslash-v1`, JSON
   syntax in structured cells and existing leading backslashes. Booleans must
   remain `true`/`false`, not spreadsheet-specific values. A blank cell is null;
   a lone backslash encodes an empty string. Plain CSV files do not use these
   backslash markers.
3. Save as **UTF-8 CSV with commas**, reopen with the same text settings and check
   edited values before importing. Do not upload XLSX renamed to CSV. Preserve
   chunk numbers, or deliberately supply distinct numbers within the import
   limits. Mixed-document exports must be split before importing.

[Excel allows 32,767 characters per cell](https://support.microsoft.com/en-us/excel/excel-specifications-and-limits).
[Google documents a 50,000-character conversion limit](https://support.google.com/drive/answer/37603);
our CSV test also found oversized cells removed in Sheets. The tested Calc
versions allow 65,535. Those are cell limits, not this API's chunk
size limit (256 KiB of UTF-8 text). Text import does not remove cell-length limits
or guarantee exact line endings. Use JSON when **any** field exceeds the intended
spreadsheet's limit or exact preservation matters.

Import validation checks structure, types, sizes, numbering and permissions.
It cannot recover text a spreadsheet already removed, identify every converted
number or determine whether an edit was intentional. A successful import means
the supplied values were accepted and verified in the index; it does not prove
that a spreadsheet preserved the original export. Excel's documented limits are
guidance, not a native Excel compatibility claim: native Excel save/reopen testing
is still pending.

A native LibreOffice Calc 25.2.3.2 audit on 2026-11-30 loaded the real export API's
CSV, edited a text cell, saved CSV, reopened and saved again. All 27 rows remained
readable by the transfer decoder. Gujarati/Unicode, quotes, LF multiline text,
tabs, escaped prefixes, nested tags, booleans and empty/null markers survived.
The edited Gujarati/multiline cell survived both saves.

Automatic column typing changed `00123` to `123` and rounded a 20-digit textual
number. Importing UTF-8 with **Format quoted field as text** prevented those
changes. [LibreOffice documents these import settings](https://help.libreoffice.org/latest/en-US/text/shared/guide/csv_params.html).
Even with text import, Calc changed CRLF inside cells to LF and truncated the
195,000-character test field to 65,535 characters. A 65,535-character field
survived, while 65,536 characters were shortened to 65,535. Spreadsheet resaving is
therefore not a lossless transfer path. Excel is not installed in the audit
environment and its native save/reopen behavior remains unverified.

Legacy NUL-containing strings can be exported without breaking the download,
but Python 3.10's CSV reader rejects NUL bytes. Use JSON for those legacy values;
prepared imports reject NUL in active chunk text on every supported runtime.

The audit used synthetic data and disposable containers. It did not publish
chunks, modify live services or reimport into SQL/Qdrant. One-time app-automation
scripts and fixture files are not part of the PR.

A separate 2026-12-04 end-to-end audit used native Calc 26.8.3.1 and Google Sheets,
plus an authenticated browser, real API, temporary SQLite, MinIO, Temporal and
Qdrant. Direct JSON/CSV preserved all 23 test rows, including 195,000-character
text. Both spreadsheet engines retained a native Gujarati/multiline edit after
reopening. Calc reproduced the limits above. Sheets' automatic import changed a
leading-zero ID, a date-like string and boolean casing. Disabling conversion
preserved those values, escaped text, tags, flags and null/empty markers, but
still normalized CRLF to LF and blanked the three oversized fields (65,535,
65,536 and 195,000 characters). The damaged full CSV was rejected before saving;
a deliberate 20-row sample within Sheets' limits imported and was verified in
SQL/Qdrant. A separate native Sheets API boundary check accepted 50,000 characters
and rejected 50,001. This verifies the supplied edited values, not lossless spreadsheet
preservation of the original export. Native Excel remains unverified.

First import scope is **one new document per file**. A mixed-document export is
useful for QA, but must be split by source document before import because chunk
numbers repeat across documents. Imports will take effective `text`, create fresh
internal identities and will not inherit approval/tenant permissions from the
file. Source document status, reviewer and generation fields are provenance, not
automatic approval or instructions to enable a new document for search.

## Internal prepared import (slice 3)

`pipeline.services.chunk_import.create_prepared_import` accepts one new logical
`document_id`, a JSON/CSV filename and bytes, the acting user/tenant, and an
optional PDF with its filename. It requires upload permission in the target
tenant. The API below calls this service before reserving publication work.

Minimal JSON (gaps in numbering are kept):

```json
[
  {"chunk_number": 3, "text": "First prepared chunk", "domain_tags": ["species:cattle"]},
  {"chunk_number": 8, "text": "Second prepared chunk", "is_excluded": true}
]
```

Plain UTF-8 CSV requires `chunk_number,text`; optional columns use the export
field names. Integers, booleans and tag/metadata lists use JSON cell values
(`true`/`false`, or `0`/`1` for CSV flags). Plain CSV backslashes are literal.
Marked v2 CSV uses the exact export header and `backslash-v1` decoder above.
JSON is an array, not a document wrapper; unknown fields, unsupported versions,
duplicate numbers and conflicting source identities are rejected.

The importer validates the complete file and PDF before any persistent writes.
Chunk numbers must be 1–10,000, matching the existing read/edit/delete routes;
the row limit also applies independently to gapped numbering.
Page bounds are required for every chunk when a PDF is attached, including
excluded chunks. Without a PDF they are optional but must be paired/ordered
when supplied. All supplied page references must fit an attached PDF. Source spans use `page_number`
(legacy `page` also accepted), with optional ordered `start_char`/`end_char`.
Offsets are structurally validated; they are not checked against OCR text.
Missing token counts use the existing `cl100k_base` counter. Explicit reference
and exclusion flags, section/content fields, spans and tags are retained. Strict
taxonomy mode rejects unknown tags rather than silently losing them; permissive
mode keeps normalized custom tags. No automatic tagging runs. Strict imports propagate taxonomy database failures
instead of applying the shared fallback taxonomy.

Server-owned `ImportLimits` defaults: 25 MiB transfer, 10,000 chunks, 256 KiB UTF-8
text per chunk, 64 tags per chunk, and a 100 MiB/10,000-page PDF. Empty, malformed
or encrypted PDFs are rejected. The API below enforces request/file byte limits;
this internal service receives bytes already in memory.

The exact input file is saved as a tenant-scoped `original_upload` artifact for
source IDs, text history and other provenance. An attached PDF is stored as
`normalized_pdf` for the existing preview path, without conversion. Workflow and
object identities are generated server-side. The displayed document filename is
the PDF's name when attached, otherwise the transfer filename. Active text comes
from `text`, active tags from `domain_tags`; imported review/history, generation IDs and source search
flags do not grant approval. New chunks are unreviewed, and the new document is
`ready_for_ingestion` with `query_enabled=false`, with no job/index-status row.

Prepared imports cannot run OCR, translation or rechunking retries, even with a
PDF attached or stale page rows present. Their JSON/CSV is input for ingestion,
not a raw source to process again. Existing retry routes reject these operations
before changes or workflow starts, and the UI action list hides them. Pipeline
approval signals are also rejected: there is no `DocumentPipelineWorkflow`
waiting on these IDs. The API below uses a separate tracked DEV publication/retry
flow; ordinary reingestion cannot bypass it. Stored records without a pinned
publication remain blocked, including bulk dry runs. Search enablement requires
verified publication. Document list/detail responses report persisted search,
disabled and demo flags. Payload preparation preserves exact curated text and
explicit reference flags; regular OCR/chunking retains its cleanup and inference.

Known identity conflicts are rejected before upload; a second check inside
`BEGIN IMMEDIATE` also protects concurrent imports across processes. Existing
tenant document/canonical IDs (even disabled ones) cannot be replaced; live exact
input-file duplicates are rejected using the existing fingerprint mechanism.
Different tenants may import the same source. The transaction saves the document,
chunks, tags, fingerprint claim and artifact records together.

Uploads use unique new object paths before the SQL transaction, so network I/O
does not hold a SQLite writer lock. On upload/SQL failure, only this import's
attempted keys are deleted, including a possibly completed upload that timed out.
`ImportCleanupError.orphaned_uris` reports cleanup failures. A process crash
between upload and SQL commit can still leave an unreferenced object; this is
compensation, not a distributed transaction or a crash-recovery system.

## DEV import API and publication (slice 4)

Imports are disabled by default. Set the same server-owned configuration on API
and workers, using an existing tenant-owned logical index with the passage schema:

```dotenv
CHUNK_IMPORT_DEPLOYMENT=dev
CHUNK_IMPORT_DEV_TARGETS={"amul":"import_dev"}
```

The mapping is the operator's explicit DEV destination selection. The code does
not infer deployment purpose from an index name or discover its external users;
never map it to an index serving production. There is no tenant-default fallback,
automatic index creation, or caller-selected physical destination. A default
index can be used when explicitly mapped. The logical name, resolved physical
collection, backend kind and URL are pinned durably; registry/config/endpoint drift fails
closed rather than redirecting a retry.

On Qdrant, `QDRANT_INDEX_MAP` / the normal backend resolver translates the
registry's legacy `marqo_index` name before it is pinned. API and worker need the
same `VECTOR_STORE_BACKEND=qdrant`, Qdrant mapping and embedding configuration.
The H100 configuration contract is recorded in
[`h100-qdrant-pipeline.md`](h100-qdrant-pipeline.md). Do not copy live credentials
or point a local test at that collection. Older Marqo import receipts remain
pinned to Marqo and are rejected after a backend switch.

`POST /documents/import-chunks` requires upload permission in the selected tenant.
Multipart fields: `chunks` (JSON/CSV), optional `source_pdf`, `instance`,
`document_id` and `filename` (the document's display/citation filename). The
transfer artifact keeps its uploaded filename separately. An attached PDF's name
and page bounds are validated independently. An ASGI body cap runs before
multipart spooling (also for chunked requests); individual file limits are then
enforced while reading each upload, before the whole-file validator runs.

The response is HTTP 202 with `workflow_id`, `job_id`, `import_status`, `stage`
and `status_url`. `GET /documents/{workflow_id}/import-status` uses the normal
tenant search permission. It reports verification time, errors and the logical
destination; it does not treat a Temporal outage as a failed execution.
Duplicate creates return HTTP 409 and, for a matching prepared document, its
receipt. Only an exact same-file duplicate is offered a retry URL; uploads never
replace existing documents or chunks.

After storage, a job/attempt reservation is committed atomically before shared
job orchestration starts `ReingestionWorkflow`. The new optional workflow input
preserves old call shapes/history. Prepared imports run only ingestion: no OCR,
translation, chunking, retagging or pipeline approval signals. They finish as
`completed` only after all expected non-excluded IDs and their indexed metadata
have been read back. Booleans/text are compared strictly; backend omission of
optional empty strings and equivalent integer/float numeric representations are
allowed. Exact source bytes and metadata remain in SQL/artifacts.

Publication states are `prepared` → `queued` → `indexing` → `verified`, with
`start_unknown`, `failed` and `cleanup_failed` recovery states. Query enablement
stays false until verification succeeds. API mutations are blocked while an
attempt is in progress; a source fingerprint is checked again before committing
success. Per-document POSIX locks on the shared SQLite volume serialize publication,
retry reservation and upload recovery without holding a SQLite writer lock during
network calls.
API and workers must run matching feature code with the same DB volume and target
configuration before enabling the endpoint. Do not enable only the API while old
workers still consume the same queue.

`POST /documents/{workflow_id}/retry-import` requires tenant upload permission and
reuses saved chunks/artifacts. It never asks for the file again or changes the
pinned target. An unconfirmed start restarts the same deterministic Temporal ID;
a known running execution is not duplicated. Terminal failures get a new tracked
attempt. Explicit retries also repair previously verified data removed externally.
Turning queries off or disabling a prepared document preserves its curated chunk
exclusions. After restore/query-off, retry the import to republish and verify;
the generic query-enable toggle cannot mark a purged import searchable. Available
actions expose the retry path, and both retry/reingest routes return HTTP 503
without changing a verified receipt when Temporal cannot be reached.
Generic reingestion of prepared documents delegates to the same pinned path;
untracked prepared records cannot bypass it. Each prepared activity has one
execution attempt; failures are explicit and retried through this endpoint.

On indexing/readback failure, cleanup matches document ID, generated workflow and
owning tenant exactly. Other tenants can publish the same logical document ID into
the shared collection. This stricter mode never falls back to a document-ID-only
purge; existing legacy ambiguity guards remain unchanged. Qdrant deletes the actual
matched point IDs rather than trusting a payload's `record_id`. After failure,
exact expected IDs are checked for absence as well: damaged ownership metadata
must not hide remaining records behind a successful filter purge. Failed or
unconfirmable cleanup stays `cleanup_failed`; batch counts never prove success.
A crashed worker is reconciled against its execution before retry. A crashed
pre-document upload has a durable object-key journal: reposting after a five-minute
grace period can remove only those abandoned keys, subject to actor/admin checks
and the document lock. Committed documents' objects are never reclaimed this way.

**Visibility boundary:** a shared DEV backend can expose in-flight records to
direct searches before readback finishes. This backend has no atomic multi-record
publication primitive. SQL/query flags are not a substitute for a backend search
filter. Use a dedicated test destination when that transient visibility is
unacceptable. Failed writes are cleaned up or clearly reported as cleanup failures;
the service does not promise a distributed transaction across the index, SQL,
object storage and Temporal.

Publication uses the selected vector-store adapter, including Qdrant batch-ID
readback of every written chunk. This branch builds on Qdrant PR #169; no live
routing is changed. Slice 5 adds the upload UI and PDF navigation handling.
Production approval/promotion is separate.

## Prepared import UI (slice 5)

`/ingest` offers separate **Source document** and **Prepared chunks** modes.
Prepared imports ask for a tenant, new document ID, display filename, JSON/CSV
chunks and optional source PDF. The filename does not create a PDF. Files are
bounded to the same 25 MiB/100 MiB chunk/PDF limits as the API; complete schema,
row, taxonomy and page validation remains server-side.

A successful submission opens the document's Chunks tab. Validation errors retain
row/field information. A saved-upload or duplicate receipt links to the existing
document instead of uploading again. An unconfirmed network response directs the
operator to check Documents before submitting again.

Prepared documents open on Chunks and hide the skipped source-processing stages.
Document Ops reads the import-status endpoint and distinguishes saved, queued,
indexing, unconfirmed-start, failed/cleanup-required and verified states. Only a
verified, query-enabled receipt confirms DEV publication. Retry uses the saved
chunks and pinned destination; job history stays in the existing Debug tab.
Polling is sequential and aborts/ignores stale reads after navigation or retry.

Document detail exposes `has_source_pdf` using the same source-resolution logic
as the PDF endpoint. Without a source, chunks/downloads work and page jumps are
disabled. With a source, navigation uses the PDF page count even though prepared
imports have no OCR page records. No deployment or production promotion is part
of this UI feature.
