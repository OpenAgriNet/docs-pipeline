"""
SQLite state persistence for document visibility.

This provides a fallback when Temporal workflow queries fail during
long-running activities, ensuring the dashboard always shows document status.
"""

import sqlite3
import os
import hashlib
import uuid
from datetime import datetime
from pathlib import Path
from contextlib import contextmanager
from typing import Optional
from threading import Lock
import json

from .models import DocumentStage

# Database path - can be configured via environment
DB_PATH = os.environ.get("DOCUMENT_DB_PATH", "/data/documents.db")

# Lock for thread-safe operations
_db_lock = Lock()


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    """Best-effort SQLite migration helper."""
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    except sqlite3.OperationalError:
        pass


def _ensure_db_dir():
    """Ensure the database directory exists."""
    db_dir = Path(DB_PATH).parent
    if not db_dir.exists():
        db_dir.mkdir(parents=True, exist_ok=True)


@contextmanager
def get_connection():
    """Get a database connection with proper cleanup and isolation."""
    _ensure_db_dir()
    conn = sqlite3.connect(
        DB_PATH,
        check_same_thread=False,
        isolation_level="IMMEDIATE",  # Acquire lock immediately on write
        timeout=30.0  # Wait up to 30s for locks
    )
    conn.row_factory = sqlite3.Row
    # Enable WAL mode for better concurrent access
    conn.execute("PRAGMA journal_mode=WAL")
    # Ensure foreign keys are enforced
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
    finally:
        conn.close()


def init_db():
    """Initialize the database schema."""
    with _db_lock:
        with get_connection() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS documents (
                    workflow_id TEXT PRIMARY KEY,
                    document_id TEXT NOT NULL,
                    canonical_document_id TEXT,
                    filename TEXT NOT NULL,
                    display_name TEXT,
                    source_filename TEXT,
                    source_manifest_name TEXT,
                    source_file_fingerprint TEXT,
                    filepath TEXT NOT NULL,
                    stage TEXT NOT NULL DEFAULT 'registered',
                    page_count INTEGER DEFAULT 0,
                    chunk_count INTEGER DEFAULT 0,
                    error_message TEXT,
                    is_demo INTEGER DEFAULT 0,
                    created_at TEXT,
                    updated_at TEXT,
                    ocr_completed_at TEXT,
                    translation_completed_at TEXT,
                    chunks_completed_at TEXT,
                    ingested_at TEXT,
                    source_type TEXT,
                    canonical_input_type TEXT,
                    stop_after_ocr INTEGER DEFAULT 0,
                    reindex_required INTEGER DEFAULT 0,
                    reindex_reason TEXT,
                    original_artifact_id INTEGER,
                    normalized_artifact_id INTEGER,
                    latest_job_id INTEGER
                )
            """)
            _add_column_if_missing(conn, "documents", "is_demo", "INTEGER DEFAULT 0")
            _add_column_if_missing(conn, "documents", "is_disabled", "INTEGER DEFAULT 0")
            _add_column_if_missing(conn, "documents", "display_name", "TEXT")
            _add_column_if_missing(conn, "documents", "canonical_document_id", "TEXT")
            _add_column_if_missing(conn, "documents", "source_filename", "TEXT")
            _add_column_if_missing(conn, "documents", "source_manifest_name", "TEXT")
            _add_column_if_missing(conn, "documents", "source_file_fingerprint", "TEXT")
            _add_column_if_missing(conn, "documents", "translation_completed_at", "TEXT")
            _add_column_if_missing(conn, "documents", "source_type", "TEXT")
            _add_column_if_missing(conn, "documents", "canonical_input_type", "TEXT")
            _add_column_if_missing(conn, "documents", "stop_after_ocr", "INTEGER DEFAULT 0")
            _add_column_if_missing(conn, "documents", "reindex_required", "INTEGER DEFAULT 0")
            _add_column_if_missing(conn, "documents", "reindex_reason", "TEXT")
            _add_column_if_missing(conn, "documents", "original_artifact_id", "INTEGER")
            _add_column_if_missing(conn, "documents", "normalized_artifact_id", "INTEGER")
            _add_column_if_missing(conn, "documents", "latest_job_id", "INTEGER")
            _add_column_if_missing(conn, "documents", "instance", "TEXT")
            _add_column_if_missing(conn, "documents", "uploaded_by_user_id", "TEXT")
            _add_column_if_missing(conn, "documents", "uploaded_by_username", "TEXT")
            _add_column_if_missing(conn, "documents", "uploaded_by_email", "TEXT")
            _add_column_if_missing(conn, "documents", "uploaded_by_roles", "TEXT")
            _add_column_if_missing(conn, "documents", "prod_ready_requested_at", "TEXT")
            _add_column_if_missing(conn, "documents", "prod_ready_requested_by_user_id", "TEXT")
            _add_column_if_missing(conn, "documents", "prod_ready_requested_by_username", "TEXT")
            _add_column_if_missing(conn, "documents", "ocr_approved_at", "TEXT")
            # Stamp NULL/empty rows with the configured default so list filters
            # (which coalesce to DEFAULT_INSTANCE) match migrated data.
            default_instance = (
                (os.environ.get("DEFAULT_INSTANCE") or "default").strip().lower() or "default"
            )
            conn.execute(
                """
                UPDATE documents
                SET instance = ?
                WHERE instance IS NULL OR trim(instance) = ''
                """,
                (default_instance,),
            )
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_documents_stage
                ON documents(stage)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_documents_instance
                ON documents(instance)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_documents_created
                ON documents(created_at DESC)
            """)
            # Audit logs table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    workflow_id TEXT NOT NULL,
                    document_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    entity_type TEXT,
                    entity_id INTEGER,
                    field_name TEXT,
                    old_value TEXT,
                    new_value TEXT,
                    metadata TEXT,
                    timestamp TEXT NOT NULL,
                    actor_user_id TEXT,
                    actor_username TEXT,
                    actor_email TEXT,
                    actor_roles TEXT
                )
            """)
            _add_column_if_missing(conn, "audit_logs", "actor_user_id", "TEXT")
            _add_column_if_missing(conn, "audit_logs", "actor_username", "TEXT")
            _add_column_if_missing(conn, "audit_logs", "actor_email", "TEXT")
            _add_column_if_missing(conn, "audit_logs", "actor_roles", "TEXT")
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_audit_workflow
                ON audit_logs(workflow_id)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_audit_timestamp
                ON audit_logs(timestamp DESC)
            """)
            # Pages table for persistence after workflow completion
            conn.execute("""
                CREATE TABLE IF NOT EXISTS pages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    workflow_id TEXT NOT NULL,
                    page_number INTEGER NOT NULL,
                    original_markdown TEXT,
                    edited_markdown TEXT,
                    is_reviewed INTEGER DEFAULT 0,
                    reviewer_notes TEXT,
                    detected_language TEXT,
                    translated_markdown TEXT,
                    edited_translation TEXT,
                    translation_reviewed INTEGER DEFAULT 0,
                    translation_notes TEXT,
                    translation_provider TEXT,
                    translation_model TEXT,
                    translation_target_language TEXT,
                    translated_at TEXT,
                    UNIQUE(workflow_id, page_number)
                )
            """)
            _add_column_if_missing(conn, "pages", "translation_provider", "TEXT")
            _add_column_if_missing(conn, "pages", "translation_model", "TEXT")
            _add_column_if_missing(conn, "pages", "translation_target_language", "TEXT")
            _add_column_if_missing(conn, "pages", "translated_at", "TEXT")
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_pages_workflow
                ON pages(workflow_id)
            """)
            # Chunks table for persistence after workflow completion
            conn.execute("""
                CREATE TABLE IF NOT EXISTS chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    workflow_id TEXT NOT NULL,
                    chunk_number INTEGER NOT NULL,
                    original_text TEXT,
                    edited_text TEXT,
                    token_count INTEGER DEFAULT 0,
                    page_start INTEGER DEFAULT 1,
                    page_end INTEGER DEFAULT 1,
                    source_page_numbers_json TEXT,
                    source_spans_json TEXT,
                    section_title TEXT,
                    content_type TEXT,
                    is_reference INTEGER DEFAULT 0,
                    chunking_provider TEXT,
                    chunking_model TEXT,
                    chunking_config_json TEXT,
                    chunking_run_id TEXT,
                    chunk_version INTEGER DEFAULT 1,
                    is_reviewed INTEGER DEFAULT 0,
                    is_excluded INTEGER DEFAULT 0,
                    reviewer_notes TEXT,
                    UNIQUE(workflow_id, chunk_number)
                )
            """)
            _add_column_if_missing(conn, "chunks", "source_page_numbers_json", "TEXT")
            _add_column_if_missing(conn, "chunks", "source_spans_json", "TEXT")
            _add_column_if_missing(conn, "chunks", "section_title", "TEXT")
            _add_column_if_missing(conn, "chunks", "content_type", "TEXT")
            _add_column_if_missing(conn, "chunks", "is_reference", "INTEGER DEFAULT 0")
            _add_column_if_missing(conn, "chunks", "chunking_provider", "TEXT")
            _add_column_if_missing(conn, "chunks", "chunking_model", "TEXT")
            _add_column_if_missing(conn, "chunks", "chunking_config_json", "TEXT")
            _add_column_if_missing(conn, "chunks", "chunking_run_id", "TEXT")
            _add_column_if_missing(conn, "chunks", "chunk_version", "INTEGER DEFAULT 1")
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_chunks_workflow
                ON chunks(workflow_id)
            """)
            # Settings table for application configuration
            conn.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    description TEXT,
                    updated_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS document_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    workflow_id TEXT NOT NULL,
                    job_type TEXT NOT NULL,
                    temporal_workflow_id TEXT,
                    temporal_run_id TEXT,
                    status TEXT NOT NULL DEFAULT 'running',
                    current_stage TEXT,
                    started_at TEXT NOT NULL,
                    completed_at TEXT,
                    error_message TEXT,
                    config_json TEXT
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_document_jobs_workflow
                ON document_jobs(workflow_id, started_at DESC)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS document_artifacts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    workflow_id TEXT NOT NULL,
                    job_id INTEGER,
                    artifact_type TEXT NOT NULL,
                    stage TEXT,
                    storage_uri TEXT NOT NULL,
                    mime_type TEXT,
                    filename TEXT,
                    size_bytes INTEGER,
                    metadata_json TEXT,
                    created_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_document_artifacts_workflow
                ON document_artifacts(workflow_id, created_at DESC)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS document_index_status (
                    workflow_id TEXT NOT NULL,
                    index_name TEXT NOT NULL,
                    marqo_doc_id TEXT,
                    chunk_count_indexed INTEGER DEFAULT 0,
                    last_indexed_at TEXT,
                    last_verified_at TEXT,
                    schema_version TEXT,
                    status TEXT NOT NULL DEFAULT 'unknown',
                    details_json TEXT,
                    PRIMARY KEY (workflow_id, index_name)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS document_manifest_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    manifest_filename TEXT NOT NULL UNIQUE,
                    title_en TEXT,
                    title_gu TEXT,
                    doc_language TEXT,
                    category_tags TEXT,
                    description TEXT,
                    quality_score TEXT,
                    priority_rank TEXT,
                    ingestion_status TEXT,
                    feedback TEXT,
                    source_csv_path TEXT,
                    imported_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_manifest_entries_filename
                ON document_manifest_entries(manifest_filename)
            """)
            # Insert default search settings if not exists
            default_settings = [
                ("search_method", "HYBRID", "Search method: TENSOR, LEXICAL, or HYBRID"),
                ("search_limit", "12", "Number of search results to return"),
                ("search_alpha", "0.6", "Hybrid search alpha: 0=lexical, 1=semantic"),
                ("search_ranking_method", "rrf", "Hybrid ranking: rrf or normalize_linear"),
                ("search_show_highlights", "true", "Show highlighted matches in results"),
                ("search_ef_search", "256", "HNSW search accuracy parameter"),
                ("search_index_name", "documents-index", "Default Marqo index name"),
                ("search_candidate_cap", "120", "Candidate retrieval pool cap"),
                ("search_candidate_multiplier", "10", "Candidate pool multiplier before final cut"),
                ("search_max_chunks_per_doc", "2", "Final result diversity cap per document"),
                ("search_use_e5_prefix", "true", "Prefix search queries with e5 query:"),
                ("search_exclude_reference", "true", "Exclude reference chunks when index supports it"),
                ("search_query_expansion_profile", "gu-v1", "Query expansion profile"),
                ("search_rerank_mode", "none", "Post-search reranking mode"),
                ("search_hybrid_rrfk", "60", "RRF tuning parameter for hybrid search"),
            ]
            for key, value, description in default_settings:
                conn.execute("""
                    INSERT OR IGNORE INTO settings (key, value, description, updated_at)
                    VALUES (?, ?, ?, ?)
                """, (key, value, description, datetime.utcnow().isoformat()))
            # Scheme metadata + master catalog tables (AI tool sync)
            init_scheme_catalog_schema(conn=conn)
            # Email-OTP login codes (one live code per email; overwritten on resend).
            conn.execute("""
                CREATE TABLE IF NOT EXISTS email_otps (
                    email TEXT PRIMARY KEY,
                    code_hash TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    last_sent_at TEXT NOT NULL
                )
            """)
            # Generic inbound webhook records (full body kept as JSON text in payload).
            conn.execute("""
                CREATE TABLE IF NOT EXISTS webhook_records (
                    id TEXT PRIMARY KEY,  -- uuid4
                    source TEXT NOT NULL DEFAULT 'webhook',
                    external_id TEXT NOT NULL,
                    title TEXT,
                    slug TEXT,
                    status TEXT,
                    is_published INTEGER,
                    category TEXT,
                    payload TEXT NOT NULL,
                    payload_hash TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (source, external_id)
                )
            """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_webhook_records_source_status "
                "ON webhook_records (source, status)"
            )
            # Advisory indexing state: the payload_hash last written to Qdrant (dev / PROD).
            _add_column_if_missing(conn, "webhook_records", "indexed_hash", "TEXT")
            _add_column_if_missing(conn, "webhook_records", "promoted_hash", "TEXT")
            # One row per advisory chunk the bot returned for a question (retrieval telemetry).
            conn.execute("""
                CREATE TABLE IF NOT EXISTS advisory_retrievals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    question_id TEXT NOT NULL,
                    question TEXT,
                    doc_id TEXT NOT NULL,  -- webhook_records.id
                    chunk_id TEXT NOT NULL,
                    pop_id TEXT NOT NULL,
                    provider_id TEXT,  -- webhook payload instituteName, captured at retrieval time
                    score REAL,
                    created_at TEXT NOT NULL
                )
            """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_advisory_retrievals_pop ON advisory_retrievals (pop_id)"
            )
            conn.commit()


def _webhook_payload_and_hash(rec: dict) -> tuple[str, str]:
    payload = json.dumps(rec, sort_keys=True, ensure_ascii=False, default=str)
    return payload, hashlib.sha256(payload.encode("utf-8")).hexdigest()


def webhook_external_id(rec: dict) -> str:
    """The (source, external_id) key of a webhook record: contentID, else id, else slug, else payload hash."""
    _, payload_hash = _webhook_payload_and_hash(rec)
    for key in ("contentID", "id", "slug"):
        value = rec.get(key)
        if value not in (None, ""):
            return str(value)
    return payload_hash


def upsert_webhook_records(source: str, records: list) -> int:
    """Upsert records by (source, external_id) in one transaction; returns len(records).

    external_id comes from contentID, else id, else slug, else a hash of the payload.
    Unchanged payloads (same payload_hash) are not rewritten but still counted.
    """
    now = datetime.utcnow().isoformat()
    rows = []
    for rec in records:
        if not isinstance(rec, dict):
            raise ValueError("Each record must be a JSON object")
        payload, payload_hash = _webhook_payload_and_hash(rec)
        ext = webhook_external_id(rec)
        pub = rec.get("isPublished")
        rows.append((
            str(uuid.uuid4()), source, str(ext), rec.get("title"), rec.get("slug"), rec.get("status"),
            int(pub) if isinstance(pub, (bool, int)) else None,
            rec.get("domainName"), payload, payload_hash,
            rec.get("createdAt") or now, rec.get("updatedAt") or now,
        ))
    with _db_lock:
        with get_connection() as conn:
            for r in rows:
                conn.execute(
                    """
                    INSERT INTO webhook_records
                        (id, source, external_id, title, slug, status, is_published, category,
                         payload, payload_hash, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source, external_id) DO UPDATE SET
                        title = excluded.title,
                        slug = excluded.slug,
                        status = excluded.status,
                        is_published = excluded.is_published,
                        category = excluded.category,
                        payload = excluded.payload,
                        payload_hash = excluded.payload_hash,
                        created_at = excluded.created_at,
                        updated_at = excluded.updated_at
                    WHERE webhook_records.payload_hash IS NOT excluded.payload_hash
                    """,
                    r,
                )
            conn.commit()
    return len(rows)


_WEBHOOK_RECORD_COLUMNS = (
    "id, source, external_id, title, slug, status, is_published, category, payload, "
    "payload_hash, created_at, updated_at, indexed_hash, promoted_hash"
)


def get_webhook_record(record_id: str) -> Optional[dict]:
    """One webhook_records row as a dict, with ``payload`` parsed from JSON (None if missing)."""
    with get_connection() as conn:
        row = conn.execute(
            f"SELECT {_WEBHOOK_RECORD_COLUMNS} FROM webhook_records WHERE id = ?", (record_id,)
        ).fetchone()
    if row is None:
        return None
    record = dict(row)
    try:
        record["payload"] = json.loads(record["payload"])
    except (TypeError, ValueError):
        record["payload"] = {}
    return record


def get_unindexed_webhook_record_ids(
    source: str = "webhook", external_ids: Optional[list] = None
) -> list[str]:
    """Ids of rows whose payload changed since they were last indexed (or never indexed).

    ``external_ids`` limits the check to the records of one webhook call.
    """
    sql = (
        "SELECT id FROM webhook_records WHERE source = ? "
        "AND (indexed_hash IS NULL OR indexed_hash != payload_hash)"
    )
    params: list = [source]
    if external_ids is not None:
        if not external_ids:
            return []
        sql += " AND external_id IN (%s)" % ",".join("?" * len(external_ids))
        params.extend(str(e) for e in external_ids)
    with get_connection() as conn:
        return [r["id"] for r in conn.execute(sql + " ORDER BY created_at, id", params)]


def get_webhook_record_ids(source: str = "webhook", published_only: bool = False) -> list[str]:
    """All record ids for a source, optionally only published ones."""
    sql = "SELECT id FROM webhook_records WHERE source = ?"
    if published_only:
        sql += " AND is_published = 1 AND status = 'Published'"
    with get_connection() as conn:
        return [r["id"] for r in conn.execute(sql + " ORDER BY created_at, id", (source,))]


def _mark_webhook_record(column: str, record_id: str, payload_hash: str) -> None:
    with _db_lock:
        with get_connection() as conn:
            conn.execute(f"UPDATE webhook_records SET {column} = ? WHERE id = ?", (payload_hash, record_id))
            conn.commit()


def mark_webhook_record_indexed(record_id: str, payload_hash: str) -> None:
    """Record the payload_hash that was written to the dev collection."""
    _mark_webhook_record("indexed_hash", record_id, payload_hash)


def mark_webhook_record_promoted(record_id: str, payload_hash: str) -> None:
    """Record the payload_hash that was written to the PROD collection."""
    _mark_webhook_record("promoted_hash", record_id, payload_hash)


def advisory_status_counts(source: str = "webhook") -> dict:
    """Counts for the advisory status endpoint."""
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM(is_published = 1 AND status = 'Published'), 0) AS published,
                COALESCE(SUM(indexed_hash = payload_hash), 0) AS indexed,
                COALESCE(SUM(promoted_hash = payload_hash), 0) AS promoted
            FROM webhook_records WHERE source = ?
            """,
            (source,),
        ).fetchone()
    total = int(row["total"])
    indexed = int(row["indexed"])
    return {
        "total": total,
        "published": int(row["published"]),
        "indexed": indexed,
        "unindexed": total - indexed,
        "promoted": int(row["promoted"]),
    }


def record_advisory_retrievals(question_id: str, question: str, hits: list[dict]) -> int:
    """Store the POP-bearing hits returned for one question; returns how many were stored.

    provider_id is the webhook payload's ``instituteName`` for the hit's doc_id, read now so
    the stats keep it even after the record is deleted. Hits without a pop_id are skipped.
    """
    hits = [h for h in hits if h.get("pop_id") not in (None, "")]
    if not hits:
        return 0
    now = datetime.utcnow().isoformat()
    doc_ids = sorted({str(h["doc_id"]) for h in hits})
    with _db_lock:
        with get_connection() as conn:
            providers = {
                r["id"]: r["provider_id"]
                for r in conn.execute(
                    "SELECT id, json_extract(payload, '$.instituteName') AS provider_id "
                    "FROM webhook_records WHERE id IN (%s)" % ",".join("?" * len(doc_ids)),
                    doc_ids,
                )
            }
            conn.executemany(
                """
                INSERT INTO advisory_retrievals
                    (question_id, question, doc_id, chunk_id, pop_id, provider_id, score, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        question_id, question, str(h["doc_id"]), str(h["chunk_id"]), str(h["pop_id"]),
                        providers.get(str(h["doc_id"])), h.get("score"), now,
                    )
                    for h in hits
                ],
            )
            conn.commit()
    return len(hits)


def advisory_pop_stats(provider_id: Optional[str] = None, limit: int = 100, offset: int = 0) -> dict:
    """Per POP_ID: distinct questions, times returned, distinct chunks returned, last retrieval."""
    where, params = "", []
    if provider_id:
        where, params = "WHERE r.provider_id = ?", [provider_id]
    with get_connection() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) FROM (SELECT 1 FROM advisory_retrievals r {where} GROUP BY r.pop_id, r.provider_id)",
            params,
        ).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT r.pop_id, r.provider_id, MAX(w.title) AS title,
                   COUNT(DISTINCT r.question_id) AS questions,
                   COUNT(*) AS times_called,
                   COUNT(DISTINCT r.chunk_id) AS chunks_answered,
                   MAX(r.created_at) AS last_called_at
            FROM advisory_retrievals r LEFT JOIN webhook_records w ON w.id = r.doc_id
            {where}
            GROUP BY r.pop_id, r.provider_id
            ORDER BY times_called DESC, r.pop_id
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()
    return {"items": [dict(r) for r in rows], "total": int(total), "limit": limit, "offset": offset}


def list_advisory_pop_questions(pop_id: str, limit: int = 100, offset: int = 0) -> list[dict]:
    """The questions that returned one POP_ID, newest first, with the chunk that answered each."""
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT question_id, question, chunk_id, doc_id, provider_id, score, created_at
            FROM advisory_retrievals WHERE pop_id = ?
            ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?
            """,
            (str(pop_id), limit, offset),
        ).fetchall()
    return [dict(r) for r in rows]


def store_email_otp(
    *, email: str, code_hash: str, expires_at: str, created_at: str, last_sent_at: str
) -> None:
    """Upsert the one live OTP for an email, resetting attempts on resend."""
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                """
                INSERT INTO email_otps (email, code_hash, expires_at, attempts, created_at, last_sent_at)
                VALUES (?, ?, ?, 0, ?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    code_hash = excluded.code_hash,
                    expires_at = excluded.expires_at,
                    attempts = 0,
                    created_at = excluded.created_at,
                    last_sent_at = excluded.last_sent_at
                """,
                (email, code_hash, expires_at, created_at, last_sent_at),
            )
            conn.commit()


def get_email_otp(email: str) -> Optional[sqlite3.Row]:
    with get_connection() as conn:
        return conn.execute(
            "SELECT * FROM email_otps WHERE email = ?", (email,)
        ).fetchone()


def increment_email_otp_attempts(email: str) -> None:
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                "UPDATE email_otps SET attempts = attempts + 1 WHERE email = ?", (email,)
            )
            conn.commit()


def delete_email_otp(email: str) -> None:
    with _db_lock:
        with get_connection() as conn:
            conn.execute("DELETE FROM email_otps WHERE email = ?", (email,))
            conn.commit()


def init_scheme_catalog_schema(conn: Optional[sqlite3.Connection] = None) -> None:
    """Idempotent: scheme document columns + scheme_catalog_* tables."""

    def _apply(c: sqlite3.Connection) -> None:
        for column, definition in (
            ("document_kind", "TEXT DEFAULT 'document'"),
            ("scheme_code", "TEXT"),
            ("scheme_name", "TEXT"),
            ("scheme_aliases_json", "TEXT"),
            ("tool_routing", "TEXT"),
            ("catalog_visible", "INTEGER DEFAULT 1"),
            ("network_visible", "INTEGER DEFAULT 1"),
        ):
            _add_column_if_missing(c, "documents", column, definition)

        c.execute("""
            CREATE TABLE IF NOT EXISTS scheme_catalog_meta (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                version INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT,
                notes TEXT
            )
        """)
        c.execute("""
            INSERT OR IGNORE INTO scheme_catalog_meta (id, version, updated_at, notes)
            VALUES (1, 0, ?, ?)
        """, (datetime.utcnow().isoformat(), "init"))

        c.execute("""
            CREATE TABLE IF NOT EXISTS scheme_catalog_entries (
                scheme_code TEXT PRIMARY KEY,
                scheme_name TEXT,
                scheme_aliases_json TEXT,
                instances_json TEXT,
                workflow_ids_json TEXT,
                collection_name TEXT,
                chunk_count INTEGER DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'disabled',
                network_visible INTEGER DEFAULT 0,
                promoted_at TEXT,
                content_hash TEXT,
                source TEXT,
                updated_at TEXT
            )
        """)
        c.execute("""
            CREATE INDEX IF NOT EXISTS idx_scheme_catalog_status
            ON scheme_catalog_entries(status)
        """)
        c.execute("""
            CREATE INDEX IF NOT EXISTS idx_documents_scheme_code
            ON documents(scheme_code)
        """)

    if conn is not None:
        _apply(conn)
        return

    with _db_lock:
        with get_connection() as c:
            _apply(c)
            c.commit()


def get_catalog_meta() -> dict:
    init_scheme_catalog_schema()
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM scheme_catalog_meta WHERE id = 1").fetchone()
        if not row:
            return {"id": 1, "version": 0, "updated_at": None, "notes": None}
        return dict(row)


def bump_catalog_version(reason: str = "") -> int:
    """Monotonic catalog version bump. Returns new version."""
    now = datetime.utcnow().isoformat()
    init_scheme_catalog_schema()
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                """
                UPDATE scheme_catalog_meta
                SET version = version + 1, updated_at = ?, notes = ?
                WHERE id = 1
                """,
                (now, (reason or "")[:500]),
            )
            conn.commit()
            row = conn.execute(
                "SELECT version FROM scheme_catalog_meta WHERE id = 1"
            ).fetchone()
            return int(row["version"]) if row else 0


def upsert_catalog_entry(
    *,
    scheme_code: str,
    scheme_name: str,
    scheme_aliases: list,
    instances: list,
    workflow_ids: list,
    collection_name: str,
    chunk_count: int,
    status: str,
    network_visible: int,
    promoted_at: Optional[str],
    content_hash: str,
    source: str,
    updated_at: str,
) -> None:
    init_scheme_catalog_schema()
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                """
                INSERT INTO scheme_catalog_entries (
                    scheme_code, scheme_name, scheme_aliases_json, instances_json,
                    workflow_ids_json, collection_name, chunk_count, status,
                    network_visible, promoted_at, content_hash, source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scheme_code) DO UPDATE SET
                    scheme_name = excluded.scheme_name,
                    scheme_aliases_json = excluded.scheme_aliases_json,
                    instances_json = excluded.instances_json,
                    workflow_ids_json = excluded.workflow_ids_json,
                    collection_name = excluded.collection_name,
                    chunk_count = excluded.chunk_count,
                    status = excluded.status,
                    network_visible = excluded.network_visible,
                    promoted_at = excluded.promoted_at,
                    content_hash = excluded.content_hash,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (
                    scheme_code,
                    scheme_name,
                    json.dumps(scheme_aliases or []),
                    json.dumps(instances or []),
                    json.dumps(workflow_ids or []),
                    collection_name,
                    int(chunk_count or 0),
                    status,
                    int(network_visible or 0),
                    promoted_at,
                    content_hash,
                    source,
                    updated_at,
                ),
            )
            conn.commit()


def list_catalog_entries(status: Optional[str] = None) -> list[dict]:
    init_scheme_catalog_schema()
    with get_connection() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM scheme_catalog_entries WHERE status = ? ORDER BY scheme_code",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM scheme_catalog_entries ORDER BY scheme_code"
            ).fetchall()
        return [dict(r) for r in rows]


def get_catalog_entry(scheme_code: str) -> Optional[dict]:
    init_scheme_catalog_schema()
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM scheme_catalog_entries WHERE scheme_code = ?",
            (scheme_code,),
        ).fetchone()
        return dict(row) if row else None


def list_scheme_documents_for_catalog() -> list[dict]:
    """All documents that look scheme-related (for rebuild)."""
    init_scheme_catalog_schema()
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT * FROM documents
            WHERE document_kind = 'scheme'
               OR (scheme_code IS NOT NULL AND trim(scheme_code) != '')
            """
        ).fetchall()
        return [dict(r) for r in rows]


def list_used_scheme_codes(exclude_workflow_id: Optional[str] = None) -> set[str]:
    """Every scheme_code currently in use, across both the live documents table
    and the scheme_catalog_entries registry (PROD-published codes may outlive
    the document row that first defined them) — the full collision domain for
    auto-generating a new code from a title."""
    init_scheme_catalog_schema()
    with get_connection() as conn:
        doc_rows = conn.execute(
            "SELECT scheme_code, workflow_id FROM documents "
            "WHERE scheme_code IS NOT NULL AND trim(scheme_code) != ''"
        ).fetchall()
        entry_rows = conn.execute("SELECT scheme_code FROM scheme_catalog_entries").fetchall()
    codes = {
        row["scheme_code"].strip().lower()
        for row in doc_rows
        if row["workflow_id"] != exclude_workflow_id
    }
    codes.update(row["scheme_code"].strip().lower() for row in entry_rows)
    return codes


def upsert_document(
    workflow_id: str,
    document_id: str,
    filename: str,
    filepath: str,
    canonical_document_id: Optional[str] = None,
    display_name: Optional[str] = None,
    source_filename: Optional[str] = None,
    source_manifest_name: Optional[str] = None,
    source_file_fingerprint: Optional[str] = None,
    stage: str = "registered",
    page_count: int = 0,
    chunk_count: int = 0,
    error_message: Optional[str] = None,
    ocr_completed_at: Optional[str] = None,
    translation_completed_at: Optional[str] = None,
    chunks_completed_at: Optional[str] = None,
    ingested_at: Optional[str] = None,
    source_type: Optional[str] = None,
    canonical_input_type: Optional[str] = None,
    stop_after_ocr: bool = False,
    original_artifact_id: Optional[int] = None,
    normalized_artifact_id: Optional[int] = None,
    latest_job_id: Optional[int] = None,
    instance: Optional[str] = None,
    uploaded_by_user_id: Optional[str] = None,
    uploaded_by_username: Optional[str] = None,
    uploaded_by_email: Optional[str] = None,
    uploaded_by_roles: Optional[str] = None,
):
    """Insert or update a document record.

    ``instance`` is applied on INSERT only. Updates leave the existing tenant
    stamp alone so a re-upload / restart cannot silently reassign tenants.
    Uploader identity is set on INSERT, and filled on UPDATE only when currently null.
    """
    now = datetime.utcnow().isoformat()
    instance_value = (instance or os.environ.get("DEFAULT_INSTANCE") or "default").strip().lower() or "default"

    with _db_lock:
        with get_connection() as conn:
            # Check if exists
            row = conn.execute(
                "SELECT created_at FROM documents WHERE workflow_id = ?",
                (workflow_id,)
            ).fetchone()

            if row:
                # Update existing — do not overwrite instance (tenant ownership).
                conn.execute("""
                    UPDATE documents SET
                        document_id = ?,
                        canonical_document_id = COALESCE(?, canonical_document_id),
                        filename = ?,
                        display_name = COALESCE(?, display_name),
                        source_filename = COALESCE(?, source_filename),
                        source_manifest_name = COALESCE(?, source_manifest_name),
                        source_file_fingerprint = COALESCE(?, source_file_fingerprint),
                        filepath = ?,
                        stage = ?,
                        page_count = ?,
                        chunk_count = ?,
                        error_message = ?,
                        updated_at = ?,
                        ocr_completed_at = COALESCE(?, ocr_completed_at),
                        translation_completed_at = COALESCE(?, translation_completed_at),
                        chunks_completed_at = COALESCE(?, chunks_completed_at),
                        ingested_at = COALESCE(?, ingested_at),
                        source_type = COALESCE(?, source_type),
                        canonical_input_type = COALESCE(?, canonical_input_type),
                        stop_after_ocr = COALESCE(?, stop_after_ocr),
                        original_artifact_id = COALESCE(?, original_artifact_id),
                        normalized_artifact_id = COALESCE(?, normalized_artifact_id),
                        latest_job_id = COALESCE(?, latest_job_id),
                        uploaded_by_user_id = COALESCE(uploaded_by_user_id, ?),
                        uploaded_by_username = COALESCE(uploaded_by_username, ?),
                        uploaded_by_email = COALESCE(uploaded_by_email, ?),
                        uploaded_by_roles = COALESCE(uploaded_by_roles, ?)
                    WHERE workflow_id = ?
                """, (
                    document_id, canonical_document_id, filename, display_name,
                    source_filename, source_manifest_name, source_file_fingerprint,
                    filepath, stage,
                    page_count, chunk_count, error_message, now,
                    ocr_completed_at, translation_completed_at, chunks_completed_at, ingested_at,
                    source_type, canonical_input_type, 1 if stop_after_ocr else 0,
                    original_artifact_id, normalized_artifact_id, latest_job_id,
                    uploaded_by_user_id, uploaded_by_username, uploaded_by_email, uploaded_by_roles,
                    workflow_id
                ))
            else:
                # Insert new
                conn.execute("""
                    INSERT INTO documents (
                        workflow_id, document_id, filename, filepath,
                        canonical_document_id, display_name, source_filename, source_manifest_name,
                        source_file_fingerprint,
                        stage, page_count, chunk_count, error_message,
                        created_at, updated_at,
                        ocr_completed_at, translation_completed_at, chunks_completed_at, ingested_at,
                    source_type, canonical_input_type, stop_after_ocr,
                    reindex_required, reindex_reason,
                    original_artifact_id, normalized_artifact_id, latest_job_id,
                    instance,
                    uploaded_by_user_id, uploaded_by_username, uploaded_by_email, uploaded_by_roles
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    workflow_id, document_id, filename, filepath,
                    canonical_document_id, display_name, source_filename, source_manifest_name,
                    source_file_fingerprint,
                    stage, page_count, chunk_count, error_message,
                    now, now,
                    ocr_completed_at, translation_completed_at, chunks_completed_at, ingested_at,
                    source_type, canonical_input_type, 1 if stop_after_ocr else 0,
                    0, None,
                    original_artifact_id, normalized_artifact_id, latest_job_id,
                    instance_value,
                    uploaded_by_user_id, uploaded_by_username, uploaded_by_email, uploaded_by_roles,
                ))

            conn.commit()


def update_document_stage(
    workflow_id: str,
    stage: str,
    page_count: Optional[int] = None,
    chunk_count: Optional[int] = None,
    error_message: Optional[str] = None
):
    """Update just the stage and counts for a document."""
    now = datetime.utcnow().isoformat()

    with _db_lock:
        with get_connection() as conn:
            # Get previous state for audit logging
            row = conn.execute(
                "SELECT stage, document_id FROM documents WHERE workflow_id = ?",
                (workflow_id,)
            ).fetchone()
            old_stage = row["stage"] if row else None
            document_id = row["document_id"] if row else workflow_id

            # Build dynamic update
            updates = ["stage = ?", "updated_at = ?"]
            values = [stage, now]

            if page_count is not None:
                updates.append("page_count = ?")
                values.append(page_count)

            if chunk_count is not None:
                updates.append("chunk_count = ?")
                values.append(chunk_count)

            if error_message is not None:
                updates.append("error_message = ?")
                values.append(error_message)

            # Set timestamp based on stage
            if stage == "ocr_review":
                updates.append("ocr_completed_at = ?")
                values.append(now)
            elif stage == "translation_review":
                updates.append("translation_completed_at = ?")
                values.append(now)
            elif stage == "chunk_review":
                updates.append("chunks_completed_at = ?")
                values.append(now)
            elif stage == "completed":
                updates.append("ingested_at = ?")
                values.append(now)

            values.append(workflow_id)

            # Note: updates list contains only hardcoded field names, not user input
            # Values are properly parameterized via ?
            conn.execute(
                f"UPDATE documents SET {', '.join(updates)} WHERE workflow_id = ?",
                values
            )
            conn.commit()

    # Log stage transition if stage changed (outside lock to avoid deadlock)
    if old_stage and old_stage != stage:
        log_audit(
            workflow_id=workflow_id,
            document_id=document_id,
            action_type="stage_change",
            field_name="stage",
            old_value=old_stage,
            new_value=stage,
            metadata={"page_count": page_count, "chunk_count": chunk_count}
        )


def reconcile_materialized_state(workflow_id: str) -> Optional[dict]:
    """
    Reconcile a document row against already-persisted page/chunk content.

    This is intentionally conservative: it only moves a document forward into
    review states when the corresponding materialized content already exists.
    """
    doc = get_document(workflow_id)
    if not doc:
        return None

    with get_connection() as conn:
        page_stats = conn.execute(
            """
            SELECT COUNT(*) AS page_rows, COALESCE(MAX(page_number), 0) AS max_page_number
            FROM pages
            WHERE workflow_id = ?
            """,
            (workflow_id,),
        ).fetchone()
        chunk_stats = conn.execute(
            """
            SELECT COUNT(*) AS chunk_rows
            FROM chunks
            WHERE workflow_id = ?
            """,
            (workflow_id,),
        ).fetchone()

    page_count = int((page_stats["page_rows"] if page_stats else 0) or 0)
    max_page_number = int((page_stats["max_page_number"] if page_stats else 0) or 0)
    materialized_pages = max(page_count, max_page_number, int(doc.get("page_count") or 0))
    chunk_count = int((chunk_stats["chunk_rows"] if chunk_stats else 0) or 0)

    current_stage = doc.get("stage")
    latest_job = get_latest_document_job(workflow_id)
    updated = False
    now = datetime.utcnow().isoformat()

    # Highest-confidence reconciliation first: if chunks exist, the document has
    # already reached chunk review materiality even if the workflow stalled.
    if chunk_count > 0 and current_stage not in {
        "chunk_review",
        "ready_for_ingestion",
        "ingesting",
        "approval_for_prod",
        "completed",
    }:
        update_document_stage(
            workflow_id=workflow_id,
            stage="chunk_review",
            page_count=materialized_pages,
            chunk_count=chunk_count,
            error_message=None,
        )
        if latest_job:
            update_document_job(
                latest_job["id"],
                current_stage="chunk_review",
                status="waiting_review",
                error_message=None,
            )
        doc = get_document(workflow_id) or doc
        current_stage = doc.get("stage")
        updated = True

    # Lower-confidence but still safe: if OCR pages exist and the document is
    # somehow still marked as pre-review, move it into OCR review.
    elif materialized_pages > 0 and current_stage in {"registered", "ocr_processing"}:
        update_document_stage(
            workflow_id=workflow_id,
            stage="ocr_review",
            page_count=materialized_pages,
            chunk_count=int(doc.get("chunk_count") or 0),
            error_message=None,
        )
        if latest_job:
            update_document_job(
                latest_job["id"],
                current_stage="ocr_review",
                status="waiting_review",
                error_message=None,
            )
        updated = True

    # Even when stage is already correct, keep counts truthful.
    elif materialized_pages != int(doc.get("page_count") or 0) or chunk_count != int(doc.get("chunk_count") or 0):
        update_document_stage(
            workflow_id=workflow_id,
            stage=current_stage,
            page_count=materialized_pages,
            chunk_count=chunk_count,
            error_message=doc.get("error_message"),
        )
        updated = True

    if not updated:
        return {
            "workflow_id": workflow_id,
            "updated": False,
            "stage": current_stage,
            "page_count": int(doc.get("page_count") or 0),
            "chunk_count": int(doc.get("chunk_count") or 0),
        }

    refreshed = get_document(workflow_id) or doc
    refreshed_job = get_latest_document_job(workflow_id)
    return {
        "workflow_id": workflow_id,
        "updated": True,
        "stage": refreshed.get("stage"),
        "page_count": int(refreshed.get("page_count") or 0),
        "chunk_count": int(refreshed.get("chunk_count") or 0),
        "job_status": refreshed_job.get("status") if refreshed_job else None,
        "job_stage": refreshed_job.get("current_stage") if refreshed_job else None,
        "reconciled_at": now,
    }


def get_document(workflow_id: str) -> Optional[dict]:
    """Get a single document by workflow ID."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM documents WHERE workflow_id = ?",
            (workflow_id,)
        ).fetchone()

        return dict(row) if row else None


def list_documents(
    stage: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    include_demo: bool = False,
    include_disabled: bool = False,
    instances: Optional[list[str]] = None,
) -> list[dict]:
    """List documents with optional stage / instance filters.

    Args:
        stage: Filter by document stage
        limit: Max documents to return
        offset: Pagination offset
        include_demo: If False (default), excludes demo documents from results
        include_disabled: If False (default), excludes soft-deleted documents from results
        instances: If provided, only return docs whose instance is in this list
                   (NULL/empty instance treated as DEFAULT_INSTANCE / 'default')
    """
    default_instance = (os.environ.get("DEFAULT_INSTANCE") or "default").strip().lower() or "default"
    with get_connection() as conn:
        # Note: filters are hardcoded SQL fragments based on boolean flags, not user input
        demo_filter = "" if include_demo else "AND (is_demo = 0 OR is_demo IS NULL)"
        disabled_filter = "" if include_disabled else "AND (is_disabled = 0 OR is_disabled IS NULL)"
        instance_filter = ""
        params: list = []

        if instances is not None:
            normalized = sorted({(i or "").strip().lower() or default_instance for i in instances})
            if not normalized:
                return []
            placeholders = ",".join("?" for _ in normalized)
            instance_filter = (
                f"AND lower(COALESCE(NULLIF(trim(instance), ''), ?)) IN ({placeholders})"
            )
            params.append(default_instance)
            params.extend(normalized)

        if stage:
            rows = conn.execute(f"""
                SELECT * FROM documents
                WHERE stage = ? {demo_filter} {disabled_filter} {instance_filter}
                ORDER BY created_at DESC
                LIMIT ? OFFSET ?
            """, (stage, *params, limit, offset)).fetchall()
        else:
            rows = conn.execute(f"""
                SELECT * FROM documents
                WHERE 1=1 {demo_filter} {disabled_filter} {instance_filter}
                ORDER BY created_at DESC
                LIMIT ? OFFSET ?
            """, (*params, limit, offset)).fetchall()

        return [dict(row) for row in rows]


def get_document_summary_counts(
    include_demo: bool = False,
    include_disabled: bool = False,
    instances: Optional[list[str]] = None,
) -> dict:
    """Return aggregate document counts for dashboard and migration planning."""
    default_instance = (os.environ.get("DEFAULT_INSTANCE") or "default").strip().lower() or "default"
    with get_connection() as conn:
        demo_filter = "" if include_demo else "AND (is_demo = 0 OR is_demo IS NULL)"
        disabled_filter = "" if include_disabled else "AND (is_disabled = 0 OR is_disabled IS NULL)"
        job_demo_filter = "" if include_demo else "AND (d.is_demo = 0 OR d.is_demo IS NULL)"
        job_disabled_filter = "" if include_disabled else "AND (d.is_disabled = 0 OR d.is_disabled IS NULL)"
        instance_filter = ""
        job_instance_filter = ""
        params: list = []
        job_params: list = []

        if instances is not None:
            normalized = sorted({(i or "").strip().lower() or default_instance for i in instances})
            if not normalized:
                return {
                    "total_documents": 0,
                    "authoritative_documents": 0,
                    "legacy_documents": 0,
                    "completed_documents": 0,
                    "review_queue": 0,
                    "ocr_review_documents": 0,
                    "translation_review_documents": 0,
                    "chunk_review_documents": 0,
                    "translation_processing_documents": 0,
                    "chunking_documents": 0,
                    "ready_for_ingestion_documents": 0,
                    "failed_documents": 0,
                    "needs_reindex": 0,
                    "running_jobs": 0,
                }
            placeholders = ",".join("?" for _ in normalized)
            instance_filter = (
                f"AND lower(COALESCE(NULLIF(trim(instance), ''), ?)) IN ({placeholders})"
            )
            job_instance_filter = (
                f"AND lower(COALESCE(NULLIF(trim(d.instance), ''), ?)) IN ({placeholders})"
            )
            params = [default_instance, *normalized]
            job_params = [default_instance, *normalized]

        row = conn.execute(f"""
            SELECT
                COUNT(*) AS total_documents,
                -- SQLite SUM() returns NULL when no rows match; COALESCE keeps response ints valid.
                COALESCE(SUM(CASE WHEN source_manifest_name IS NOT NULL THEN 1 ELSE 0 END), 0) AS authoritative_documents,
                COALESCE(SUM(CASE WHEN source_manifest_name IS NULL THEN 1 ELSE 0 END), 0) AS legacy_documents,
                COALESCE(SUM(CASE WHEN stage = 'completed' THEN 1 ELSE 0 END), 0) AS completed_documents,
                COALESCE(SUM(CASE WHEN stage IN ('ocr_review', 'translation_review', 'chunk_review', 'approval_for_prod') THEN 1 ELSE 0 END), 0) AS review_queue,
                COALESCE(SUM(CASE WHEN stage = 'ocr_review' THEN 1 ELSE 0 END), 0) AS ocr_review_documents,
                COALESCE(SUM(CASE WHEN stage = 'translation_review' THEN 1 ELSE 0 END), 0) AS translation_review_documents,
                COALESCE(SUM(CASE WHEN stage = 'chunk_review' THEN 1 ELSE 0 END), 0) AS chunk_review_documents,
                COALESCE(SUM(CASE WHEN stage = 'translation_processing' THEN 1 ELSE 0 END), 0) AS translation_processing_documents,
                COALESCE(SUM(CASE WHEN stage = 'chunking' THEN 1 ELSE 0 END), 0) AS chunking_documents,
                COALESCE(SUM(CASE WHEN stage = 'ready_for_ingestion' THEN 1 ELSE 0 END), 0) AS ready_for_ingestion_documents,
                COALESCE(SUM(CASE WHEN stage = 'failed' THEN 1 ELSE 0 END), 0) AS failed_documents,
                COALESCE(SUM(CASE WHEN reindex_required = 1 THEN 1 ELSE 0 END), 0) AS needs_reindex,
                (
                    SELECT COUNT(*)
                    FROM document_jobs j
                    JOIN documents d ON d.workflow_id = j.workflow_id
                    WHERE j.status = 'running' {job_demo_filter} {job_disabled_filter} {job_instance_filter}
                ) AS running_jobs
            FROM documents
            WHERE 1=1 {demo_filter} {disabled_filter} {instance_filter}
        """, (*job_params, *params)).fetchone()
        result = dict(row) if row else {}
        # Defensive: every count field must be an int for DocumentCohortsResponse.
        int_keys = (
            "total_documents",
            "authoritative_documents",
            "legacy_documents",
            "completed_documents",
            "review_queue",
            "ocr_review_documents",
            "translation_review_documents",
            "chunk_review_documents",
            "translation_processing_documents",
            "chunking_documents",
            "ready_for_ingestion_documents",
            "failed_documents",
            "needs_reindex",
            "running_jobs",
        )
        return {key: int(result.get(key) or 0) for key in int_keys}


def get_document_counts_by_instance(
    include_demo: bool = False,
    include_disabled: bool = False,
    instances: Optional[list[str]] = None,
) -> list[dict]:
    """Return document counts grouped by instance (state), for dashboard breakdowns."""
    default_instance = (os.environ.get("DEFAULT_INSTANCE") or "default").strip().lower() or "default"
    with get_connection() as conn:
        demo_filter = "" if include_demo else "AND (is_demo = 0 OR is_demo IS NULL)"
        disabled_filter = "" if include_disabled else "AND (is_disabled = 0 OR is_disabled IS NULL)"
        instance_filter = ""
        params: list = [default_instance]

        if instances is not None:
            normalized = sorted({(i or "").strip().lower() or default_instance for i in instances})
            if not normalized:
                return []
            placeholders = ",".join("?" for _ in normalized)
            instance_filter = (
                f"AND lower(COALESCE(NULLIF(trim(instance), ''), ?)) IN ({placeholders})"
            )
            params.append(default_instance)
            params.extend(normalized)

        rows = conn.execute(f"""
            SELECT
                lower(COALESCE(NULLIF(trim(instance), ''), ?)) AS instance,
                COUNT(*) AS count,
                COALESCE(SUM(CASE WHEN stage = 'completed' THEN 1 ELSE 0 END), 0) AS success,
                COALESCE(SUM(CASE WHEN stage = 'failed' THEN 1 ELSE 0 END), 0) AS failed,
                COALESCE(SUM(CASE WHEN stage IN ('ocr_review', 'translation_review', 'chunk_review', 'approval_for_prod') THEN 1 ELSE 0 END), 0) AS dev_approval
            FROM documents
            WHERE 1=1 {demo_filter} {disabled_filter} {instance_filter}
            GROUP BY instance
            ORDER BY count DESC, instance ASC
        """, params).fetchall()
        return [
            {
                "instance": row["instance"],
                "count": int(row["count"] or 0),
                "success": int(row["success"] or 0),
                "failed": int(row["failed"] or 0),
                "dev_approval": int(row["dev_approval"] or 0),
            }
            for row in rows
        ]


def set_document_demo(workflow_id: str, is_demo: bool = True):
    """Mark a document as demo (filtered from UI by default)."""
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                "UPDATE documents SET is_demo = ? WHERE workflow_id = ?",
                (1 if is_demo else 0, workflow_id)
            )
            conn.commit()


def set_document_disabled(workflow_id: str, is_disabled: bool = True):
    """Soft delete a document (filtered from all queries by default).

    Unlike hard delete, this preserves the document record for audit purposes.
    Use X-Include-Disabled: true header in API to see disabled documents.
    """
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                "UPDATE documents SET is_disabled = ?, updated_at = ? WHERE workflow_id = ?",
                (1 if is_disabled else 0, datetime.utcnow().isoformat(), workflow_id)
            )
            conn.commit()


def delete_document(workflow_id: str):
    """Delete a document record."""
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                "DELETE FROM documents WHERE workflow_id = ?",
                (workflow_id,)
            )
            conn.commit()


# Every table holding per-document rows, child-first so a partial failure never
# strands parent rows. `chunk_tags` is legacy — created by an older tagging
# build and absent from fresh databases — so it is probed rather than assumed.
_PURGE_TABLES = (
    "chunk_tags",
    "chunks",
    "pages",
    "document_artifacts",
    "document_index_status",
    "document_jobs",
    "documents",
)


def purge_document(workflow_id: str, keep_audit: bool = True) -> dict:
    """Hard delete every SQLite row belonging to a document.

    Unlike :func:`set_document_disabled` this is irreversible — there is
    nothing left for ``POST /documents/{id}/restore`` to bring back.

    Audit rows are kept by default: they are the record that the deletion
    happened, not part of the document itself.

    Returns a per-table count of deleted rows.
    """
    deleted: dict[str, int] = {}
    with _db_lock:
        with get_connection() as conn:
            existing = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            for table in _PURGE_TABLES:
                if table not in existing:
                    continue
                columns = {r[1] for r in conn.execute(f"PRAGMA table_info([{table}])")}
                if "workflow_id" not in columns:
                    continue
                cursor = conn.execute(
                    f"DELETE FROM [{table}] WHERE workflow_id = ?", (workflow_id,)
                )
                if cursor.rowcount > 0:
                    deleted[table] = cursor.rowcount

            if not keep_audit and "audit_logs" in existing:
                cursor = conn.execute(
                    "DELETE FROM audit_logs WHERE workflow_id = ?", (workflow_id,)
                )
                if cursor.rowcount > 0:
                    deleted["audit_logs"] = cursor.rowcount

            conn.commit()
    return deleted


def list_scheme_catalog_entries_for_workflow(workflow_id: str) -> list[dict]:
    """Scheme catalog rows that still reference this workflow."""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT scheme_code, workflow_ids_json FROM scheme_catalog_entries"
        ).fetchall()
    matches = []
    for row in rows:
        try:
            ids = json.loads(row["workflow_ids_json"] or "[]")
        except (ValueError, TypeError):
            ids = []
        if workflow_id in ids:
            matches.append({"scheme_code": row["scheme_code"], "workflow_ids": ids})
    return matches


def get_document_count(stage: Optional[str] = None) -> int:
    """Get count of documents, optionally filtered by stage."""
    with get_connection() as conn:
        if stage:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM documents WHERE stage = ?",
                (stage,)
            ).fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) as cnt FROM documents").fetchone()

        return row["cnt"] if row else 0


def upsert_manifest_entry(
    manifest_filename: str,
    title_en: Optional[str] = None,
    title_gu: Optional[str] = None,
    doc_language: Optional[str] = None,
    category_tags: Optional[str] = None,
    description: Optional[str] = None,
    quality_score: Optional[str] = None,
    priority_rank: Optional[str] = None,
    ingestion_status: Optional[str] = None,
    feedback: Optional[str] = None,
    source_csv_path: Optional[str] = None,
) -> dict:
    imported_at = datetime.utcnow().isoformat()
    with _db_lock:
        with get_connection() as conn:
            conn.execute("""
                INSERT INTO document_manifest_entries (
                    manifest_filename, title_en, title_gu, doc_language,
                    category_tags, description, quality_score, priority_rank,
                    ingestion_status, feedback, source_csv_path, imported_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(manifest_filename) DO UPDATE SET
                    title_en = COALESCE(excluded.title_en, document_manifest_entries.title_en),
                    title_gu = COALESCE(excluded.title_gu, document_manifest_entries.title_gu),
                    doc_language = COALESCE(excluded.doc_language, document_manifest_entries.doc_language),
                    category_tags = COALESCE(excluded.category_tags, document_manifest_entries.category_tags),
                    description = COALESCE(excluded.description, document_manifest_entries.description),
                    quality_score = COALESCE(excluded.quality_score, document_manifest_entries.quality_score),
                    priority_rank = COALESCE(excluded.priority_rank, document_manifest_entries.priority_rank),
                    ingestion_status = COALESCE(excluded.ingestion_status, document_manifest_entries.ingestion_status),
                    feedback = COALESCE(excluded.feedback, document_manifest_entries.feedback),
                    source_csv_path = COALESCE(excluded.source_csv_path, document_manifest_entries.source_csv_path),
                    imported_at = excluded.imported_at
            """, (
                manifest_filename, title_en, title_gu, doc_language,
                category_tags, description, quality_score, priority_rank,
                ingestion_status, feedback, source_csv_path, imported_at
            ))
            conn.commit()
    return get_manifest_entry(manifest_filename) or {}


def get_manifest_entry(manifest_filename: str) -> Optional[dict]:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM document_manifest_entries WHERE manifest_filename = ?",
            (manifest_filename,),
        ).fetchone()
        return dict(row) if row else None


def list_manifest_entries(limit: int = 1000, offset: int = 0) -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT * FROM document_manifest_entries
            ORDER BY manifest_filename
            LIMIT ? OFFSET ?
        """, (limit, offset)).fetchall()
        return [dict(row) for row in rows]


def update_document_fields(workflow_id: str, **updates: object) -> Optional[dict]:
    """Update selected document fields and return the document."""
    if not updates:
        return get_document(workflow_id)

    allowed_fields = {
        "stage", "page_count", "chunk_count", "error_message", "updated_at",
        "ocr_completed_at", "ocr_approved_at", "translation_completed_at",
        "chunks_completed_at", "ingested_at",
        "source_type", "canonical_input_type", "original_artifact_id", "normalized_artifact_id",
        "latest_job_id", "filepath", "filename", "display_name", "document_id",
        "canonical_document_id", "source_filename", "source_manifest_name",
        "source_file_fingerprint", "stop_after_ocr", "reindex_required", "reindex_reason",
        "uploaded_by_user_id", "uploaded_by_username", "uploaded_by_email", "uploaded_by_roles",
        # Scheme / master catalog fields
        "document_kind", "scheme_code", "scheme_name", "scheme_aliases_json",
        "tool_routing", "catalog_visible", "network_visible",
        "prod_ready_requested_at", "prod_ready_requested_by_user_id", "prod_ready_requested_by_username",
    }
    set_clauses = []
    values: list[object] = []
    for key, value in updates.items():
        if key not in allowed_fields:
            continue
        set_clauses.append(f"{key} = ?")
        values.append(value)

    if not set_clauses:
        return get_document(workflow_id)

    if "updated_at" not in updates:
        set_clauses.append("updated_at = ?")
        values.append(datetime.utcnow().isoformat())

    values.append(workflow_id)
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                f"UPDATE documents SET {', '.join(set_clauses)} WHERE workflow_id = ?",
                values,
            )
            conn.commit()
    return get_document(workflow_id)


def create_document_job(
    workflow_id: str,
    job_type: str,
    temporal_workflow_id: Optional[str] = None,
    temporal_run_id: Optional[str] = None,
    status: str = "running",
    current_stage: Optional[str] = None,
    config: Optional[dict] = None,
) -> int:
    now = datetime.utcnow().isoformat()
    config_json = json.dumps(config) if config else None
    with _db_lock:
        with get_connection() as conn:
            cursor = conn.execute("""
                INSERT INTO document_jobs (
                    workflow_id, job_type, temporal_workflow_id, temporal_run_id,
                    status, current_stage, started_at, config_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                workflow_id, job_type, temporal_workflow_id, temporal_run_id,
                status, current_stage, now, config_json
            ))
            job_id = cursor.lastrowid
            conn.execute(
                "UPDATE documents SET latest_job_id = ?, updated_at = ? WHERE workflow_id = ?",
                (job_id, now, workflow_id),
            )
            conn.commit()
            return job_id


def update_document_job(job_id: int, **updates: object) -> Optional[dict]:
    if not updates:
        return get_document_job(job_id)
    allowed_fields = {
        "status", "current_stage", "completed_at", "error_message", "temporal_run_id", "config_json"
    }
    set_clauses = []
    values: list[object] = []
    for key, value in updates.items():
        if key not in allowed_fields:
            continue
        if key == "config_json" and isinstance(value, dict):
            value = json.dumps(value)
        set_clauses.append(f"{key} = ?")
        values.append(value)
    if not set_clauses:
        return get_document_job(job_id)
    values.append(job_id)
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                f"UPDATE document_jobs SET {', '.join(set_clauses)} WHERE id = ?",
                values,
            )
            conn.commit()
    return get_document_job(job_id)


def get_document_job(job_id: int) -> Optional[dict]:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM document_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        return dict(row) if row else None


def get_latest_document_job(workflow_id: str) -> Optional[dict]:
    with get_connection() as conn:
        row = conn.execute("""
            SELECT * FROM document_jobs
            WHERE workflow_id = ?
            ORDER BY started_at DESC, id DESC
            LIMIT 1
        """, (workflow_id,)).fetchone()
        return dict(row) if row else None


def list_document_jobs(workflow_id: str, limit: int = 50) -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT * FROM document_jobs
            WHERE workflow_id = ?
            ORDER BY started_at DESC, id DESC
            LIMIT ?
        """, (workflow_id, limit)).fetchall()
        return [dict(row) for row in rows]


def list_operations_queue(
    limit: int = 100,
    offset: int = 0,
    include_demo: bool = False,
    include_disabled: bool = False,
    instances: Optional[list[str]] = None,
) -> tuple[list[dict], int]:
    """List documents needing action, optionally scoped to tenant instances.

    ``instances``:
      - ``None`` — unrestricted (super admin / bypass)
      - ``[]`` — restricted user with no states → empty result
      - non-empty — only those document.instance values
    """
    default_instance = (os.environ.get("DEFAULT_INSTANCE") or "default").strip().lower() or "default"
    with get_connection() as conn:
        demo_filter = "" if include_demo else "AND (d.is_demo = 0 OR d.is_demo IS NULL)"
        disabled_filter = "" if include_disabled else "AND (d.is_disabled = 0 OR d.is_disabled IS NULL)"
        instance_filter = ""
        instance_params: list = []
        if instances is not None:
            normalized = sorted({(i or "").strip().lower() or default_instance for i in instances})
            if not normalized:
                return [], 0
            placeholders = ",".join("?" for _ in normalized)
            instance_filter = (
                f"AND lower(COALESCE(NULLIF(trim(d.instance), ''), ?)) IN ({placeholders})"
            )
            instance_params = [default_instance, *normalized]
        where_clause = f"""
            (
                d.stage IN ('ocr_review', 'translation_review', 'chunk_review', 'ready_for_ingestion', 'approval_for_prod', 'failed')
                OR d.reindex_required = 1
                OR (j.status = 'running')
            ) {demo_filter} {disabled_filter} {instance_filter}
        """
        total_row = conn.execute(
            f"""
            SELECT COUNT(*) AS count
            FROM documents d
            LEFT JOIN document_jobs j ON j.id = d.latest_job_id
            WHERE {where_clause}
            """,
            instance_params,
        ).fetchone()
        rows = conn.execute(
            f"""
            SELECT
                d.workflow_id,
                d.filename,
                d.stage,
                d.instance,
                d.error_message,
                d.reindex_required,
                d.reindex_reason,
                j.id AS job_id,
                j.job_type,
                j.status AS job_status,
                j.started_at
            FROM documents d
            LEFT JOIN document_jobs j ON j.id = d.latest_job_id
            WHERE {where_clause}
            ORDER BY COALESCE(j.started_at, d.updated_at, d.created_at) DESC
            LIMIT ? OFFSET ?
            """,
            (*instance_params, limit, offset),
        ).fetchall()
        return [dict(row) for row in rows], (total_row["count"] if total_row else 0)


def list_runs(
    limit: int = 100,
    offset: int = 0,
    status: Optional[str] = None,
    instances: Optional[list[str]] = None,
) -> list[dict]:
    """List jobs with document title fields for the Runs UI.

    Joins ``documents`` so the UI can show filename / display_name instead of
    falling back to "Untitled document".

    Args:
        instances: If provided, only return jobs whose document instance is in
                   this list (NULL/empty instance treated as DEFAULT_INSTANCE).
                   Empty list returns no rows. None = unrestricted (all tenants).
    """
    default_instance = (os.environ.get("DEFAULT_INSTANCE") or "default").strip().lower() or "default"
    with get_connection() as conn:
        # Prefer document identity columns for list labels.
        select_sql = """
            SELECT
                j.*,
                d.filename AS filename,
                d.display_name AS display_name,
                d.source_filename AS source_filename,
                d.stage AS document_stage,
                d.instance AS instance
            FROM document_jobs j
            LEFT JOIN documents d ON d.workflow_id = j.workflow_id
        """
        where_parts: list[str] = []
        params: list = []

        if status:
            where_parts.append("j.status = ?")
            params.append(status)

        if instances is not None:
            normalized = sorted({(i or "").strip().lower() or default_instance for i in instances})
            if not normalized:
                return []
            placeholders = ",".join("?" for _ in normalized)
            # Scope via owning document.instance (legacy NULL/empty → default).
            where_parts.append(
                f"lower(COALESCE(NULLIF(trim(d.instance), ''), ?)) IN ({placeholders})"
            )
            params.append(default_instance)
            params.extend(normalized)

        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        rows = conn.execute(
            select_sql
            + f"""
            {where_sql}
            ORDER BY j.started_at DESC, j.id DESC
            LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        ).fetchall()
        return [dict(row) for row in rows]


def list_index_summaries(include_demo: bool = False, include_disabled: bool = False) -> list[dict]:
    with get_connection() as conn:
        demo_filter = "" if include_demo else "AND (d.is_demo = 0 OR d.is_demo IS NULL)"
        disabled_filter = "" if include_disabled else "AND (d.is_disabled = 0 OR d.is_disabled IS NULL)"
        rows = conn.execute(f"""
            SELECT
                s.index_name,
                COUNT(*) AS documents,
                SUM(COALESCE(s.chunk_count_indexed, 0)) AS indexed_chunks,
                SUM(CASE WHEN d.reindex_required = 1 THEN 1 ELSE 0 END) AS stale_documents,
                MAX(s.last_indexed_at) AS last_indexed_at,
                GROUP_CONCAT(DISTINCT s.status) AS statuses
            FROM document_index_status s
            JOIN documents d ON d.workflow_id = s.workflow_id
            WHERE 1=1 {demo_filter} {disabled_filter}
            GROUP BY s.index_name
            ORDER BY s.index_name
        """).fetchall()
        result: list[dict] = []
        for row in rows:
            item = dict(row)
            item["statuses"] = [part for part in (item.get("statuses") or "").split(",") if part]
            result.append(item)
        return result


def mark_document_reindex_required(
    workflow_id: str,
    required: bool = True,
    reason: Optional[str] = None,
) -> Optional[dict]:
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                """
                UPDATE documents
                SET reindex_required = ?, reindex_reason = ?, updated_at = ?
                WHERE workflow_id = ?
                """,
                (
                    1 if required else 0,
                    reason if required else None,
                    datetime.utcnow().isoformat(),
                    workflow_id,
                ),
            )
            conn.commit()
    return get_document(workflow_id)


def mark_prod_ready_requested(
    workflow_id: str,
    user_id: Optional[str] = None,
    username: Optional[str] = None,
) -> Optional[dict]:
    """Flag that a state_admin has asked a super_admin to review this document
    for prod promotion. Purely informational — does not fire the approve_prod
    signal itself; the super_admin still makes that call separately."""
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                """
                UPDATE documents
                SET prod_ready_requested_at = ?,
                    prod_ready_requested_by_user_id = ?,
                    prod_ready_requested_by_username = ?,
                    updated_at = ?
                WHERE workflow_id = ?
                """,
                (
                    datetime.utcnow().isoformat(),
                    user_id,
                    username,
                    datetime.utcnow().isoformat(),
                    workflow_id,
                ),
            )
            conn.commit()
    return get_document(workflow_id)


def clear_prod_ready_requested(workflow_id: str) -> Optional[dict]:
    """Reset the request flag once prod approval actually happens (or the
    document leaves the approval_for_prod gate for any other reason)."""
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                """
                UPDATE documents
                SET prod_ready_requested_at = NULL,
                    prod_ready_requested_by_user_id = NULL,
                    prod_ready_requested_by_username = NULL,
                    updated_at = ?
                WHERE workflow_id = ?
                """,
                (datetime.utcnow().isoformat(), workflow_id),
            )
            conn.commit()
    return get_document(workflow_id)


def add_document_artifact(
    workflow_id: str,
    artifact_type: str,
    storage_uri: str,
    stage: Optional[str] = None,
    job_id: Optional[int] = None,
    mime_type: Optional[str] = None,
    filename: Optional[str] = None,
    size_bytes: Optional[int] = None,
    metadata: Optional[dict] = None,
) -> int:
    created_at = datetime.utcnow().isoformat()
    metadata_json = json.dumps(metadata) if metadata else None
    with _db_lock:
        with get_connection() as conn:
            cursor = conn.execute("""
                INSERT INTO document_artifacts (
                    workflow_id, job_id, artifact_type, stage, storage_uri,
                    mime_type, filename, size_bytes, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                workflow_id, job_id, artifact_type, stage, storage_uri,
                mime_type, filename, size_bytes, metadata_json, created_at
            ))
            artifact_id = cursor.lastrowid
            if artifact_type == "original_upload":
                conn.execute("UPDATE documents SET original_artifact_id = ? WHERE workflow_id = ?", (artifact_id, workflow_id))
            elif artifact_type in {"normalized_pdf", "normalized_spreadsheet"}:
                conn.execute("UPDATE documents SET normalized_artifact_id = ? WHERE workflow_id = ?", (artifact_id, workflow_id))
            conn.commit()
            return artifact_id


def list_document_artifacts(workflow_id: str) -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT * FROM document_artifacts
            WHERE workflow_id = ?
            ORDER BY created_at DESC, id DESC
        """, (workflow_id,)).fetchall()
        return [dict(row) for row in rows]


def get_document_artifact(workflow_id: str, artifact_id: int) -> Optional[dict]:
    with get_connection() as conn:
        row = conn.execute("""
            SELECT * FROM document_artifacts
            WHERE workflow_id = ? AND id = ?
        """, (workflow_id, artifact_id)).fetchone()
        return dict(row) if row else None


def upsert_document_index_status(
    workflow_id: str,
    index_name: str,
    marqo_doc_id: Optional[str] = None,
    chunk_count_indexed: Optional[int] = None,
    last_indexed_at: Optional[str] = None,
    last_verified_at: Optional[str] = None,
    schema_version: Optional[str] = None,
    status: str = "unknown",
    details: Optional[dict] = None,
) -> dict:
    details_json = json.dumps(details) if details else None
    with _db_lock:
        with get_connection() as conn:
            conn.execute("""
                INSERT INTO document_index_status (
                    workflow_id, index_name, marqo_doc_id, chunk_count_indexed,
                    last_indexed_at, last_verified_at, schema_version, status, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(workflow_id, index_name) DO UPDATE SET
                    marqo_doc_id = COALESCE(excluded.marqo_doc_id, document_index_status.marqo_doc_id),
                    chunk_count_indexed = COALESCE(excluded.chunk_count_indexed, document_index_status.chunk_count_indexed),
                    last_indexed_at = COALESCE(excluded.last_indexed_at, document_index_status.last_indexed_at),
                    last_verified_at = COALESCE(excluded.last_verified_at, document_index_status.last_verified_at),
                    schema_version = COALESCE(excluded.schema_version, document_index_status.schema_version),
                    status = excluded.status,
                    details_json = COALESCE(excluded.details_json, document_index_status.details_json)
            """, (
                workflow_id, index_name, marqo_doc_id, chunk_count_indexed,
                last_indexed_at, last_verified_at, schema_version, status, details_json
            ))
            conn.commit()
    return get_document_index_status(workflow_id, index_name) or {}


def get_document_index_status(workflow_id: str, index_name: str) -> Optional[dict]:
    with get_connection() as conn:
        row = conn.execute("""
            SELECT * FROM document_index_status
            WHERE workflow_id = ? AND index_name = ?
        """, (workflow_id, index_name)).fetchone()
        return dict(row) if row else None


def list_document_index_status(workflow_id: str) -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT * FROM document_index_status
            WHERE workflow_id = ?
            ORDER BY last_verified_at DESC, last_indexed_at DESC
        """, (workflow_id,)).fetchall()
        return [dict(row) for row in rows]


def find_document_by_doc_identifier(identifier: str) -> Optional[dict]:
    """Resolve a Marqo/chat doc identifier to a SQLite document row."""
    if not identifier:
        return None

    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM documents WHERE workflow_id = ?",
            (identifier,),
        ).fetchone()
        if row:
            return dict(row)

        row = conn.execute(
            "SELECT * FROM documents WHERE document_id = ?",
            (identifier,),
        ).fetchone()
        if row:
            return dict(row)

        row = conn.execute(
            "SELECT * FROM documents WHERE filename = ?",
            (identifier,),
        ).fetchone()
        if row:
            return dict(row)

        row = conn.execute(
            """
            SELECT d.*
            FROM document_index_status s
            JOIN documents d ON d.workflow_id = s.workflow_id
            WHERE s.marqo_doc_id = ?
            LIMIT 1
            """,
            (identifier,),
        ).fetchone()
        if row:
            return dict(row)

        legacy_marqo_id = hashlib.md5(identifier.encode()).hexdigest()
        if legacy_marqo_id != identifier:
            row = conn.execute(
                """
                SELECT d.*
                FROM document_index_status s
                JOIN documents d ON d.workflow_id = s.workflow_id
                WHERE s.marqo_doc_id = ?
                LIMIT 1
                """,
                (legacy_marqo_id,),
            ).fetchone()
            if row:
                return dict(row)

        rows = conn.execute("SELECT * FROM documents").fetchall()
        for candidate in rows:
            document_id = candidate["document_id"]
            if hashlib.md5(document_id.encode()).hexdigest() == identifier:
                return dict(candidate)

    return None


def resolve_chunk_provenance(
    *,
    doc_id: Optional[str] = None,
    chunk_num: Optional[int] = None,
) -> Optional[dict]:
    """Resolve workflow + chunk metadata for provenance links."""
    if not doc_id or chunk_num is None:
        return None

    doc = find_document_by_doc_identifier(doc_id)
    if not doc:
        return None

    workflow_id = doc["workflow_id"]
    chunk = get_chunk(workflow_id, int(chunk_num))
    if not chunk:
        return None

    text = chunk.get("edited_text") or chunk.get("original_text") or ""
    excerpt = text[:320] + ("..." if len(text) > 320 else "")
    page_start = int(chunk.get("page_start") or 1)
    page_end = int(chunk.get("page_end") or page_start)
    display_name = doc.get("display_name") or doc.get("filename") or workflow_id

    return {
        "workflow_id": workflow_id,
        "doc_id": doc.get("document_id"),
        "filename": workflow_id,
        "doc_name": display_name,
        "chunk_num": int(chunk_num),
        "page_start": page_start,
        "page_end": page_end,
        "page_range": f"{page_start}-{page_end}" if page_end != page_start else str(page_start),
        "section": "",
        "excerpt": excerpt,
    }


# =============================================================================
# Audit Log Functions
# =============================================================================

def log_audit(
    workflow_id: str,
    document_id: str,
    action_type: str,
    entity_type: Optional[str] = None,
    entity_id: Optional[int] = None,
    field_name: Optional[str] = None,
    old_value: Optional[str] = None,
    new_value: Optional[str] = None,
    metadata: Optional[dict] = None,
    actor_user_id: Optional[str] = None,
    actor_username: Optional[str] = None,
    actor_email: Optional[str] = None,
    actor_roles: Optional[str] = None,
) -> int:
    """
    Log an audit entry.

    Args:
        workflow_id: The Temporal workflow ID
        document_id: The document hash ID
        action_type: Type of action (stage_change, page_edit, chunk_edit, approval, reset)
        entity_type: Type of entity (page, chunk, document)
        entity_id: ID of the entity (page_number or chunk_number)
        field_name: Name of the field that changed
        old_value: Previous value (as string or JSON)
        new_value: New value (as string or JSON)
        metadata: Additional context as dict (will be JSON serialized)
        actor_*: Identity of the human/system that performed the action

    Returns:
        The ID of the created audit log entry
    """
    now = datetime.utcnow().isoformat()
    metadata_json = json.dumps(metadata) if metadata else None

    with _db_lock:
        with get_connection() as conn:
            cursor = conn.execute("""
                INSERT INTO audit_logs (
                    workflow_id, document_id, action_type,
                    entity_type, entity_id, field_name,
                    old_value, new_value, metadata, timestamp,
                    actor_user_id, actor_username, actor_email, actor_roles
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                workflow_id, document_id, action_type,
                entity_type, entity_id, field_name,
                old_value, new_value, metadata_json, now,
                actor_user_id, actor_username, actor_email, actor_roles,
            ))
            conn.commit()
            return cursor.lastrowid


# Keycloak attaches these to every account regardless of what the user can
# actually do here. Rendering them made the actor column a wall of noise
# ("…manage-account,manage-account-links,offline_access,uma_authorization…")
# that buried the one role a reviewer cares about.
_NOISE_ROLES = {
    "manage-account",
    "manage-account-links",
    "offline_access",
    "uma_authorization",
    "view-profile",
    "account",
}

# Most-privileged first, so a multi-role account is labelled by what it can do.
_ROLE_PRECEDENCE = (
    "superadmin",
    "super_admin",
    "master_admin",
    "admin",
    "content_curator",
    "reviewer",
    "contributor",
    "viewer",
)


def meaningful_roles(raw: Optional[str]) -> list[str]:
    """Application roles from a stored role list, Keycloak built-ins removed."""
    parts = [p.strip() for p in (raw or "").split(",") if p.strip()]
    kept = [p for p in parts if p.lower() not in _NOISE_ROLES and not p.lower().startswith("default-roles")]
    ranked = [r for r in _ROLE_PRECEDENCE if r in {k.lower() for k in kept}]
    if ranked:
        # Preserve original casing of the first matching role.
        first = next(k for k in kept if k.lower() == ranked[0])
        return [first]
    return kept[:1]


def _normalize_audit_row(row) -> dict:
    entry = dict(row)
    email = (entry.get("actor_email") or "").strip()
    username = (entry.get("actor_username") or "").strip()
    roles = meaningful_roles(entry.get("actor_roles"))
    role_label = roles[0] if roles else ""

    who = email or username
    if who and role_label:
        entry["actor"] = f"{who} ({role_label})"
    elif who:
        entry["actor"] = who
    else:
        entry["actor"] = "system"

    # Split out so the UI can render identity and role separately rather than
    # parsing the combined string back apart.
    entry["actor_display"] = who or "System"
    entry["actor_role"] = role_label
    entry["is_system"] = not who
    return entry


def get_audit_logs(
    workflow_id: str,
    action_type: Optional[str] = None,
    limit: int = 100,
    offset: int = 0
) -> list[dict]:
    """
    Get audit logs for a document.

    Args:
        workflow_id: The Temporal workflow ID
        action_type: Optional filter by action type
        limit: Maximum number of entries to return
        offset: Offset for pagination

    Returns:
        List of audit log entries as dicts
    """
    with get_connection() as conn:
        if action_type:
            rows = conn.execute("""
                SELECT * FROM audit_logs
                WHERE workflow_id = ? AND action_type = ?
                ORDER BY timestamp DESC
                LIMIT ? OFFSET ?
            """, (workflow_id, action_type, limit, offset)).fetchall()
        else:
            rows = conn.execute("""
                SELECT * FROM audit_logs
                WHERE workflow_id = ?
                ORDER BY timestamp DESC
                LIMIT ? OFFSET ?
            """, (workflow_id, limit, offset)).fetchall()

        return [_normalize_audit_row(row) for row in rows]


def get_audit_log_count(workflow_id: str, action_type: Optional[str] = None) -> int:
    """Get count of audit logs for a document."""
    with get_connection() as conn:
        if action_type:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM audit_logs WHERE workflow_id = ? AND action_type = ?",
                (workflow_id, action_type)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM audit_logs WHERE workflow_id = ?",
                (workflow_id,)
            ).fetchone()

        return row["cnt"] if row else 0


def get_all_audit_logs(
    action_type: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    instances: Optional[list[str]] = None,
) -> list[dict]:
    """
    Get all audit logs across all documents.

    Args:
        action_type: Optional filter by action type
        limit: Maximum number of entries to return
        offset: Offset for pagination
        instances: Tenant scope (None = all, [] = none)

    Returns:
        List of audit log entries as dicts, with document filename included
    """
    default_instance = (os.environ.get("DEFAULT_INSTANCE") or "default").strip().lower() or "default"
    with get_connection() as conn:
        where_parts: list[str] = []
        params: list = []
        if action_type:
            where_parts.append("a.action_type = ?")
            params.append(action_type)
        if instances is not None:
            normalized = sorted({(i or "").strip().lower() or default_instance for i in instances})
            if not normalized:
                return []
            placeholders = ",".join("?" for _ in normalized)
            where_parts.append(
                f"lower(COALESCE(NULLIF(trim(d.instance), ''), ?)) IN ({placeholders})"
            )
            params.append(default_instance)
            params.extend(normalized)
        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        rows = conn.execute(
            f"""
            SELECT a.*, d.filename, d.display_name, d.instance,
                   d.uploaded_by_username, d.uploaded_by_email
            FROM audit_logs a
            LEFT JOIN documents d ON a.workflow_id = d.workflow_id
            {where_sql}
            ORDER BY a.timestamp DESC
            LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        ).fetchall()

        return [_normalize_audit_row(row) for row in rows]


def get_all_audit_log_count(
    action_type: Optional[str] = None,
    instances: Optional[list[str]] = None,
) -> int:
    """Get total count of all audit logs (optionally tenant-scoped)."""
    default_instance = (os.environ.get("DEFAULT_INSTANCE") or "default").strip().lower() or "default"
    with get_connection() as conn:
        where_parts: list[str] = []
        params: list = []
        if action_type:
            where_parts.append("a.action_type = ?")
            params.append(action_type)
        if instances is not None:
            normalized = sorted({(i or "").strip().lower() or default_instance for i in instances})
            if not normalized:
                return 0
            placeholders = ",".join("?" for _ in normalized)
            where_parts.append(
                f"lower(COALESCE(NULLIF(trim(d.instance), ''), ?)) IN ({placeholders})"
            )
            params.append(default_instance)
            params.extend(normalized)
        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        # Join documents when instance-scoped so tenant filter applies.
        if instances is not None:
            row = conn.execute(
                f"""
                SELECT COUNT(*) as cnt
                FROM audit_logs a
                LEFT JOIN documents d ON a.workflow_id = d.workflow_id
                {where_sql}
                """,
                params,
            ).fetchone()
        elif action_type:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM audit_logs a WHERE a.action_type = ?",
                (action_type,),
            ).fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) as cnt FROM audit_logs").fetchone()

        return row["cnt"] if row else 0


# =============================================================================
# Page Functions (for persistence after workflow completion)
# =============================================================================

def save_pages(workflow_id: str, pages: list[dict]):
    """
    Save all pages for a document (bulk upsert).
    Called when workflow completes to persist data.
    """
    with _db_lock:
        with get_connection() as conn:
            for page in pages:
                conn.execute("""
                    INSERT OR REPLACE INTO pages (
                        workflow_id, page_number, original_markdown, edited_markdown,
                        is_reviewed, reviewer_notes, detected_language,
                        translated_markdown, edited_translation,
                        translation_reviewed, translation_notes,
                        translation_provider, translation_model,
                        translation_target_language, translated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    workflow_id,
                    page.get("page_number"),
                    page.get("original_markdown"),
                    page.get("edited_markdown"),
                    1 if page.get("is_reviewed") else 0,
                    page.get("reviewer_notes"),
                    page.get("detected_language"),
                    page.get("translated_markdown"),
                    page.get("edited_translation"),
                    1 if page.get("translation_reviewed") else 0,
                    page.get("translation_notes"),
                    page.get("translation_provider"),
                    page.get("translation_model"),
                    page.get("translation_target_language"),
                    page.get("translated_at"),
                ))
            conn.commit()


def persist_document_content(workflow_id: str, pages: list[dict], chunks: list[dict]):
    """Backward-compatible helper to persist pages and chunks in one call."""
    save_pages(workflow_id, pages)
    save_chunks(workflow_id, chunks)


def get_pages(workflow_id: str) -> list[dict]:
    """Get all pages for a document from SQLite."""
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT * FROM pages
            WHERE workflow_id = ?
            ORDER BY page_number
        """, (workflow_id,)).fetchall()

        pages = []
        for row in rows:
            page = dict(row)
            # Convert SQLite integers back to booleans
            page["is_reviewed"] = bool(page.get("is_reviewed"))
            page["translation_reviewed"] = bool(page.get("translation_reviewed"))
            pages.append(page)
        return pages


def count_translated_pages(workflow_id: str) -> int:
    """Count pages with translation text without loading full page bodies."""
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS n
            FROM pages
            WHERE workflow_id = ?
              AND (
                (translated_markdown IS NOT NULL AND TRIM(translated_markdown) != '')
                OR (edited_translation IS NOT NULL AND TRIM(edited_translation) != '')
              )
            """,
            (workflow_id,),
        ).fetchone()
        return int(row["n"] if row else 0)


def get_saved_page_numbers(workflow_id: str) -> list[int]:
    """Get saved page numbers for a document without loading full page content."""
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT page_number
            FROM pages
            WHERE workflow_id = ?
            ORDER BY page_number
            """,
            (workflow_id,),
        ).fetchall()
        return [int(row["page_number"]) for row in rows]


def get_page(workflow_id: str, page_num: int) -> Optional[dict]:
    """Get a specific page from SQLite."""
    with get_connection() as conn:
        row = conn.execute("""
            SELECT * FROM pages
            WHERE workflow_id = ? AND page_number = ?
        """, (workflow_id, page_num)).fetchone()

        if row:
            page = dict(row)
            page["is_reviewed"] = bool(page.get("is_reviewed"))
            page["translation_reviewed"] = bool(page.get("translation_reviewed"))
            return page
        return None


def update_page(
    workflow_id: str,
    page_num: int,
    edited_markdown: Optional[str] = None,
    is_reviewed: Optional[bool] = None,
    reviewer_notes: Optional[str] = None,
    edited_translation: Optional[str] = None,
    translation_reviewed: Optional[bool] = None,
    translation_notes: Optional[str] = None,
) -> Optional[dict]:
    """Update a page in SQLite. Returns updated page or None if not found."""
    with _db_lock:
        with get_connection() as conn:
            # Check if page exists
            existing = conn.execute(
                "SELECT id FROM pages WHERE workflow_id = ? AND page_number = ?",
                (workflow_id, page_num)
            ).fetchone()

            if not existing:
                return None

            # Build dynamic update
            updates = []
            values = []

            if edited_markdown is not None:
                updates.append("edited_markdown = ?")
                values.append(edited_markdown)

            if is_reviewed is not None:
                updates.append("is_reviewed = ?")
                values.append(1 if is_reviewed else 0)

            if reviewer_notes is not None:
                updates.append("reviewer_notes = ?")
                values.append(reviewer_notes)

            if edited_translation is not None:
                updates.append("edited_translation = ?")
                values.append(edited_translation)

            if translation_reviewed is not None:
                updates.append("translation_reviewed = ?")
                values.append(1 if translation_reviewed else 0)

            if translation_notes is not None:
                updates.append("translation_notes = ?")
                values.append(translation_notes)

            if updates:
                values.extend([workflow_id, page_num])
                # Note: updates list contains only hardcoded field names, not user input
                conn.execute(
                    f"UPDATE pages SET {', '.join(updates)} WHERE workflow_id = ? AND page_number = ?",
                    values
                )
                conn.commit()

    return get_page(workflow_id, page_num)


def reset_page(workflow_id: str, page_num: int) -> Optional[dict]:
    """Reset a page to original markdown in SQLite."""
    with _db_lock:
        with get_connection() as conn:
            conn.execute("""
                UPDATE pages SET
                    edited_markdown = NULL,
                    is_reviewed = 0,
                    reviewer_notes = NULL
                WHERE workflow_id = ? AND page_number = ?
            """, (workflow_id, page_num))
            conn.commit()

    return get_page(workflow_id, page_num)


# =============================================================================
# Chunk Functions (for persistence after workflow completion)
# =============================================================================

def save_chunks(workflow_id: str, chunks: list[dict]):
    """
    Save all chunks for a document (bulk upsert).
    Called when workflow completes to persist data.
    """
    with _db_lock:
        with get_connection() as conn:
            existing_version = conn.execute(
                "SELECT COALESCE(MAX(chunk_version), 0) AS max_version FROM chunks WHERE workflow_id = ?",
                (workflow_id,),
            ).fetchone()
            next_version = int(existing_version["max_version"] or 0) + 1
            conn.execute("DELETE FROM chunks WHERE workflow_id = ?", (workflow_id,))
            for chunk in chunks:
                chunk_version = int(chunk.get("chunk_version") or next_version)
                conn.execute("""
                    INSERT INTO chunks (
                        workflow_id, chunk_number, original_text, edited_text,
                        token_count, page_start, page_end,
                        source_page_numbers_json, source_spans_json,
                        section_title, content_type, is_reference,
                        chunking_provider, chunking_model, chunking_config_json,
                        chunking_run_id, chunk_version,
                        is_reviewed, is_excluded, reviewer_notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    workflow_id,
                    chunk.get("chunk_number"),
                    chunk.get("original_text"),
                    chunk.get("edited_text"),
                    chunk.get("token_count", 0),
                    chunk.get("page_start", 1),
                    chunk.get("page_end", 1),
                    chunk.get("source_page_numbers_json"),
                    chunk.get("source_spans_json"),
                    chunk.get("section_title"),
                    chunk.get("content_type"),
                    1 if chunk.get("is_reference") else 0,
                    chunk.get("chunking_provider"),
                    chunk.get("chunking_model"),
                    chunk.get("chunking_config_json"),
                    chunk.get("chunking_run_id"),
                    chunk_version,
                    1 if chunk.get("is_reviewed") else 0,
                    1 if chunk.get("is_excluded") else 0,
                    chunk.get("reviewer_notes")
                ))
            conn.commit()


def get_chunks(workflow_id: str, include_excluded: bool = False) -> list[dict]:
    """Get all chunks for a document from SQLite."""
    with get_connection() as conn:
        if include_excluded:
            rows = conn.execute("""
                SELECT * FROM chunks
                WHERE workflow_id = ?
                ORDER BY chunk_number
            """, (workflow_id,)).fetchall()
        else:
            rows = conn.execute("""
                SELECT * FROM chunks
                WHERE workflow_id = ? AND is_excluded = 0
                ORDER BY chunk_number
            """, (workflow_id,)).fetchall()

        chunks = []
        for row in rows:
            chunk = dict(row)
            chunk["is_reviewed"] = bool(chunk.get("is_reviewed"))
            chunk["is_excluded"] = bool(chunk.get("is_excluded"))
            chunk["is_reference"] = bool(chunk.get("is_reference"))
            chunks.append(chunk)
        return chunks


def search_chunks(
    *,
    query: str = "",
    limit: int = 100,
    offset: int = 0,
    include_excluded: bool = False,
    stage: Optional[str] = None,
    instances: Optional[list[str]] = None,
) -> tuple[list[dict], int]:
    """Search chunks across documents (SQLite-first) for maintainer workflows.

    instances: If provided, only return chunks whose owning document's instance
    is in this list (tenant scoping). ``None`` means no instance restriction.
    """
    where_clauses = ["1=1"]
    params: list = []

    if not include_excluded:
        where_clauses.append("c.is_excluded = 0")
    if stage:
        where_clauses.append("d.stage = ?")
        params.append(stage)
    if instances is not None:
        default_instance = (os.environ.get("DEFAULT_INSTANCE") or "default").strip().lower() or "default"
        normalized = sorted({(i or "").strip().lower() or default_instance for i in instances})
        if not normalized:
            # Restricted caller with no instances: match nothing.
            where_clauses.append("1 = 0")
        else:
            placeholders = ",".join("?" for _ in normalized)
            where_clauses.append(
                f"LOWER(COALESCE(d.instance, ?)) IN ({placeholders})"
            )
            params.append(default_instance)
            params.extend(normalized)
    if query and query.strip():
        where_clauses.append("LOWER(COALESCE(c.edited_text, c.original_text, '')) LIKE ?")
        params.append(f"%{query.strip().lower()}%")

    where_sql = " AND ".join(where_clauses)
    base_from_sql = f"""
        FROM chunks c
        JOIN documents d ON d.workflow_id = c.workflow_id
        WHERE {where_sql}
    """

    with get_connection() as conn:
        total_row = conn.execute(
            f"SELECT COUNT(*) AS cnt {base_from_sql}",
            params,
        ).fetchone()
        total = int(total_row["cnt"] if total_row and total_row["cnt"] is not None else 0)

        rows = conn.execute(
            f"""
            SELECT
                c.*,
                d.document_id,
                d.filename,
                d.display_name,
                d.stage,
                d.updated_at AS document_updated_at
            {base_from_sql}
            ORDER BY d.updated_at DESC, c.workflow_id ASC, c.chunk_number ASC
            LIMIT ? OFFSET ?
            """,
            [*params, int(limit), int(offset)],
        ).fetchall()

    chunks: list[dict] = []
    for row in rows:
        chunk = dict(row)
        chunk["is_reviewed"] = bool(chunk.get("is_reviewed"))
        chunk["is_excluded"] = bool(chunk.get("is_excluded"))
        chunk["is_reference"] = bool(chunk.get("is_reference"))
        chunks.append(chunk)

    return chunks, total


def get_chunk(workflow_id: str, chunk_num: int) -> Optional[dict]:
    """Get a specific chunk from SQLite."""
    with get_connection() as conn:
        row = conn.execute("""
            SELECT * FROM chunks
            WHERE workflow_id = ? AND chunk_number = ?
        """, (workflow_id, chunk_num)).fetchone()

        if row:
            chunk = dict(row)
            chunk["is_reviewed"] = bool(chunk.get("is_reviewed"))
            chunk["is_excluded"] = bool(chunk.get("is_excluded"))
            chunk["is_reference"] = bool(chunk.get("is_reference"))
            return chunk
        return None


def update_chunk(
    workflow_id: str,
    chunk_num: int,
    edited_text: Optional[str] = None,
    is_reviewed: Optional[bool] = None,
    is_excluded: Optional[bool] = None,
    reviewer_notes: Optional[str] = None
) -> Optional[dict]:
    """Update a chunk in SQLite. Returns updated chunk or None if not found."""
    with _db_lock:
        with get_connection() as conn:
            # Check if chunk exists
            existing = conn.execute(
                "SELECT id FROM chunks WHERE workflow_id = ? AND chunk_number = ?",
                (workflow_id, chunk_num)
            ).fetchone()

            if not existing:
                return None

            # Build dynamic update
            updates = []
            values = []

            if edited_text is not None:
                updates.append("edited_text = ?")
                values.append(edited_text)

            if is_reviewed is not None:
                updates.append("is_reviewed = ?")
                values.append(1 if is_reviewed else 0)

            if is_excluded is not None:
                updates.append("is_excluded = ?")
                values.append(1 if is_excluded else 0)

            if reviewer_notes is not None:
                updates.append("reviewer_notes = ?")
                values.append(reviewer_notes)

            if updates:
                values.extend([workflow_id, chunk_num])
                # Note: updates list contains only hardcoded field names, not user input
                conn.execute(
                    f"UPDATE chunks SET {', '.join(updates)} WHERE workflow_id = ? AND chunk_number = ?",
                    values
                )
                conn.commit()

    return get_chunk(workflow_id, chunk_num)


def reset_chunk(workflow_id: str, chunk_num: int) -> Optional[dict]:
    """Reset a chunk to original text in SQLite."""
    with _db_lock:
        with get_connection() as conn:
            conn.execute("""
                UPDATE chunks SET
                    edited_text = NULL,
                    is_reviewed = 0,
                    is_excluded = 0,
                    reviewer_notes = NULL
                WHERE workflow_id = ? AND chunk_number = ?
            """, (workflow_id, chunk_num))
            conn.commit()

    return get_chunk(workflow_id, chunk_num)


# =============================================================================
# Settings Functions
# =============================================================================

def get_setting(key: str) -> Optional[dict]:
    """Get a single setting by key."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM settings WHERE key = ?",
            (key,)
        ).fetchone()
        return dict(row) if row else None


def get_all_settings() -> dict:
    """Get all settings as a dict of key -> value."""
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM settings").fetchall()
        return {row["key"]: dict(row) for row in rows}


def get_search_settings() -> dict:
    """Get all search-related settings as a simple dict."""
    all_settings = get_all_settings()
    return {
        "searchMethod": all_settings.get("search_method", {}).get("value", "HYBRID"),
        "limit": int(all_settings.get("search_limit", {}).get("value", "12")),
        "alpha": float(all_settings.get("search_alpha", {}).get("value", "0.6")),
        "rankingMethod": all_settings.get("search_ranking_method", {}).get("value", "rrf"),
        "showHighlights": all_settings.get("search_show_highlights", {}).get("value", "true") == "true",
        "efSearch": int(all_settings.get("search_ef_search", {}).get("value", "256")),
        "indexName": all_settings.get("search_index_name", {}).get("value", "documents-index"),
        "candidateCap": int(all_settings.get("search_candidate_cap", {}).get("value", "120")),
        "candidateMultiplier": int(all_settings.get("search_candidate_multiplier", {}).get("value", "10")),
        "maxChunksPerDoc": int(all_settings.get("search_max_chunks_per_doc", {}).get("value", "2")),
        "useE5Prefix": all_settings.get("search_use_e5_prefix", {}).get("value", "true") == "true",
        "excludeReference": all_settings.get("search_exclude_reference", {}).get("value", "true") == "true",
        "queryExpansionProfile": all_settings.get("search_query_expansion_profile", {}).get("value", "gu-v1"),
        "rerankMode": all_settings.get("search_rerank_mode", {}).get("value", "none"),
        "hybridRrfK": int(all_settings.get("search_hybrid_rrfk", {}).get("value", "60")),
    }


def update_setting(key: str, value: str, log_change: bool = True) -> dict:
    """
    Update a setting value.

    Args:
        key: Setting key
        value: New value (as string)
        log_change: Whether to log to audit (default True)

    Returns:
        Updated setting dict
    """
    now = datetime.utcnow().isoformat()
    old_value = None

    with _db_lock:
        with get_connection() as conn:
            # Get old value for audit
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?",
                (key,)
            ).fetchone()
            old_value = row["value"] if row else None

            conn.execute("""
                UPDATE settings SET value = ?, updated_at = ?
                WHERE key = ?
            """, (value, now, key))
            conn.commit()

    # Log the change to audit
    if log_change and old_value != value:
        log_audit(
            workflow_id="__system__",
            document_id="__settings__",
            action_type="settings_change",
            entity_type="setting",
            field_name=key,
            old_value=old_value,
            new_value=value
        )

    return get_setting(key)


def update_search_settings(settings: dict) -> dict:
    """
    Update multiple search settings at once.

    Args:
        settings: Dict with keys like searchMethod, limit, alpha, etc.

    Returns:
        Updated search settings
    """
    # Map UI keys to DB keys
    key_map = {
        "searchMethod": "search_method",
        "limit": "search_limit",
        "alpha": "search_alpha",
        "rankingMethod": "search_ranking_method",
        "showHighlights": "search_show_highlights",
        "efSearch": "search_ef_search",
        "indexName": "search_index_name",
        "candidateCap": "search_candidate_cap",
        "candidateMultiplier": "search_candidate_multiplier",
        "maxChunksPerDoc": "search_max_chunks_per_doc",
        "useE5Prefix": "search_use_e5_prefix",
        "excludeReference": "search_exclude_reference",
        "queryExpansionProfile": "search_query_expansion_profile",
        "rerankMode": "search_rerank_mode",
        "hybridRrfK": "search_hybrid_rrfk",
    }

    for ui_key, db_key in key_map.items():
        if ui_key in settings:
            value = settings[ui_key]
            # Convert to string for storage
            if isinstance(value, bool):
                value = "true" if value else "false"
            else:
                value = str(value)
            update_setting(db_key, value)

    return get_search_settings()


def get_settings_audit_logs(limit: int = 50, offset: int = 0) -> list[dict]:
    """Get audit logs for settings changes."""
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT * FROM audit_logs
            WHERE document_id = '__settings__'
            ORDER BY timestamp DESC
            LIMIT ? OFFSET ?
        """, (limit, offset)).fetchall()
        return [dict(row) for row in rows]


def get_settings_audit_count() -> int:
    """Get count of settings audit logs."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM audit_logs WHERE document_id = '__settings__'"
        ).fetchone()
        return row["cnt"] if row else 0
