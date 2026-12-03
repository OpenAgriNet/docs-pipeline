"""
SQLite state persistence for document visibility.

This provides a fallback when Temporal workflow queries fail during
long-running activities, ensuring the dashboard always shows document status.
"""

import sqlite3
import os
import hashlib
from datetime import datetime
from pathlib import Path
from contextlib import contextmanager
from typing import Optional
from threading import Lock
import json
import logging

from .instances import default_instance, normalize_instance
from .models import DocumentStage
# Physical index NAMING is the vector store's policy (the ``<ns><instance>-<name>``
# formula and the charset that makes its ``-`` unambiguous). The registry TABLE —
# resolution, the one-default-per-tenant invariant — stays here; the adapter never
# imports this module.
from .vector_store import (
    DEFAULT_PHYSICAL_INDEX,
    default_physical_index,
    marqo_physical_default,
    get_legacy_marqo_doc_id,
    is_valid_logical_index_name,
    physical_index_name,
    qdrant_physical_default,
    resolve_backend_index,
    vector_store_backend,
)

# Database path - can be configured via environment
DB_PATH = os.environ.get("DOCUMENT_DB_PATH", "/data/documents.db")

# Lock for thread-safe operations
_db_lock = Lock()
_log = logging.getLogger(__name__)


class LiveFingerprintConflict(Exception):
    """INSERT would create a second live row for the same tenant + file hash."""

    def __init__(self, existing: dict):
        self.existing = existing
        super().__init__(
            f"live fingerprint already claimed by {existing.get('workflow_id')}"
        )


def _backfill_live_fingerprints(conn: sqlite3.Connection) -> None:
    """Claim one winner per live tenant+hash. INSERT OR IGNORE keeps the first
    row in preferred order (completed, then non-failed, then oldest)."""
    conn.execute(
        """
        INSERT OR IGNORE INTO document_live_fingerprints
            (tenant_instance, fingerprint, workflow_id)
        SELECT tenant_instance, fingerprint, workflow_id FROM (
            SELECT
                lower(trim(instance)) AS tenant_instance,
                source_file_fingerprint AS fingerprint,
                workflow_id
            FROM documents
            WHERE (is_disabled IS NULL OR is_disabled = 0)
              AND source_file_fingerprint IS NOT NULL
              AND source_file_fingerprint != ''
            ORDER BY
              CASE stage
                WHEN 'completed' THEN 0
                WHEN 'failed' THEN 2
                ELSE 1
              END,
              created_at ASC
        )
        """
    )


def _claim_live_fingerprint_on_conn(
    conn: sqlite3.Connection,
    instance: Optional[str],
    fingerprint: Optional[str],
    workflow_id: str,
) -> None:
    """Reserve (tenant, fingerprint) for this workflow_id, or raise.

    Independent of ``ux_documents_live_tenant_fingerprint``, which init_db
    skips when legacy duplicate live rows already exist.
    """
    fp = (fingerprint or "").strip()
    if not fp:
        return
    tenant = normalize_instance(instance)
    try:
        conn.execute(
            """
            INSERT INTO document_live_fingerprints
                (tenant_instance, fingerprint, workflow_id)
            VALUES (?, ?, ?)
            """,
            (tenant, fp, workflow_id),
        )
    except sqlite3.IntegrityError:
        claimed = conn.execute(
            """
            SELECT workflow_id FROM document_live_fingerprints
            WHERE tenant_instance = ? AND fingerprint = ?
            """,
            (tenant, fp),
        ).fetchone()
        claimed_id = claimed["workflow_id"] if claimed else None
        if claimed_id == workflow_id:
            return
        existing = None
        if claimed_id:
            row = conn.execute(
                "SELECT * FROM documents WHERE workflow_id = ?",
                (claimed_id,),
            ).fetchone()
            existing = dict(row) if row else {"workflow_id": claimed_id}
        if existing is None:
            existing = _live_document_by_fingerprint_on_conn(conn, instance, fp)
        if existing and existing.get("workflow_id") != workflow_id:
            raise LiveFingerprintConflict(existing) from None
        # No competing claim/document: this was another integrity failure
        # (for example a constraint/trigger), not a duplicate upload.
        raise


def _release_live_fingerprint_on_conn(
    conn: sqlite3.Connection, workflow_id: str
) -> None:
    """Drop this row's live claim so a fresh ingest can take the hash.

    If another live alias still exists (legacy duplicates), re-home the
    claim onto the preferred remaining winner.
    """
    held = conn.execute(
        """
        SELECT tenant_instance, fingerprint
        FROM document_live_fingerprints
        WHERE workflow_id = ?
        """,
        (workflow_id,),
    ).fetchone()
    conn.execute(
        "DELETE FROM document_live_fingerprints WHERE workflow_id = ?",
        (workflow_id,),
    )
    if not held:
        return
    conn.execute(
        """
        INSERT OR IGNORE INTO document_live_fingerprints
            (tenant_instance, fingerprint, workflow_id)
        SELECT tenant_instance, fingerprint, workflow_id FROM (
            SELECT
                lower(trim(instance)) AS tenant_instance,
                source_file_fingerprint AS fingerprint,
                workflow_id
            FROM documents
            WHERE (is_disabled IS NULL OR is_disabled = 0)
              AND lower(trim(instance)) = ?
              AND source_file_fingerprint = ?
            ORDER BY
              CASE stage
                WHEN 'completed' THEN 0
                WHEN 'failed' THEN 2
                ELSE 1
              END,
              created_at ASC
            LIMIT 1
        )
        """,
        (held["tenant_instance"], held["fingerprint"]),
    )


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
            _add_column_if_missing(conn, "documents", "query_enabled", "INTEGER DEFAULT 1")
            conn.execute(
                """
                UPDATE documents
                SET query_enabled = 1
                WHERE query_enabled IS NULL
                """
            )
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
            # Stamp NULL/empty rows with the configured default so list filters
            # (which coalesce to DEFAULT_INSTANCE) match migrated data.
            default_inst = default_instance()
            conn.execute(
                """
                UPDATE documents
                SET instance = ?
                WHERE instance IS NULL OR trim(instance) = ''
                """,
                (default_inst,),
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
            # Always-on uniqueness for NEW live tenant+hash claims, even when
            # historical documents rows already duplicate (legacy #43 DBs).
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS document_live_fingerprints (
                    tenant_instance TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    workflow_id TEXT NOT NULL,
                    PRIMARY KEY (tenant_instance, fingerprint)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_live_fingerprints_workflow
                ON document_live_fingerprints(workflow_id)
                """
            )
            _backfill_live_fingerprints(conn)
            # Best-effort unique index on documents itself. Skipped when
            # legacy duplicate live rows exist; the reservation table above
            # still serializes future first-time uploads.
            try:
                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS ux_documents_live_tenant_fingerprint
                    ON documents (
                        lower(trim(instance)),
                        source_file_fingerprint
                    )
                    WHERE (is_disabled IS NULL OR is_disabled = 0)
                      AND source_file_fingerprint IS NOT NULL
                      AND source_file_fingerprint != ''
                    """
                )
            except sqlite3.IntegrityError:
                _log.warning(
                    "Skipping ux_documents_live_tenant_fingerprint; "
                    "duplicate live tenant+hash rows already exist "
                    "(document_live_fingerprints still enforces new claims)"
                )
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
                    timestamp TEXT NOT NULL
                )
            """)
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
            conn.execute("""
                CREATE TABLE IF NOT EXISTS chunk_tags (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    workflow_id TEXT NOT NULL,
                    chunk_number INTEGER NOT NULL,
                    dimension TEXT NOT NULL,
                    value TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'auto',
                    created_at TEXT,
                    updated_at TEXT,
                    UNIQUE(workflow_id, chunk_number, dimension, value)
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_chunk_tags_workflow
                ON chunk_tags(workflow_id, chunk_number)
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
                    created_at TEXT NOT NULL,
                    purged_at TEXT
                )
            """)
            _add_column_if_missing(conn, "document_artifacts", "purged_at", "TEXT")
            conn.execute("""CREATE TABLE IF NOT EXISTS prepared_imports (
                workflow_id TEXT PRIMARY KEY,
                logical_index TEXT NOT NULL,
                physical_index TEXT NOT NULL,
                backend TEXT NOT NULL DEFAULT 'marqo',
                backend_url TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'prepared',
                attempt_id TEXT,
                job_id INTEGER,
                manifest_hash TEXT,
                error_message TEXT,
                cleanup_required INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )""")
            _add_column_if_missing(conn, "prepared_imports", "cleanup_required", "INTEGER NOT NULL DEFAULT 0")
            # Imports created before backend pinning were Marqo-only. Never
            # silently reinterpret those receipts as Qdrant publications.
            _add_column_if_missing(conn, "prepared_imports", "backend", "TEXT NOT NULL DEFAULT 'marqo'")
            conn.execute("""CREATE TABLE IF NOT EXISTS prepared_uploads (
                workflow_id TEXT PRIMARY KEY,
                instance TEXT NOT NULL,
                actor TEXT NOT NULL,
                document_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                objects_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'uploading',
                error_message TEXT,
                created_at TEXT NOT NULL
            )""")
            conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS ux_prepared_upload_identity
                ON prepared_uploads(instance, document_id)
                WHERE status IN ('uploading', 'cleanup_failed')""")
            conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS ux_prepared_upload_fingerprint
                ON prepared_uploads(instance, fingerprint)
                WHERE status IN ('uploading', 'cleanup_failed')""")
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
            # -----------------------------------------------------------------
            # Tenant registry (Phase 5) — app-side mirror of the identity orgs.
            # id == the internal ``instance`` id (Keycloak Organization 1:1).
            # -----------------------------------------------------------------
            conn.execute("""
                CREATE TABLE IF NOT EXISTS tenants (
                    id TEXT PRIMARY KEY,
                    display_name TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT
                )
            """)
            # -----------------------------------------------------------------
            # Index registry (Phase 4) — the source of truth mapping the
            # *logical* (instance, name) identity to the *physical* Marqo index.
            # One index belongs to exactly one tenant; a tenant may own many.
            # -----------------------------------------------------------------
            conn.execute("""
                CREATE TABLE IF NOT EXISTS tenant_indexes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    instance TEXT NOT NULL,
                    name TEXT NOT NULL,
                    marqo_index TEXT NOT NULL,
                    embedding_model TEXT,
                    settings_json TEXT,
                    is_default INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT,
                    UNIQUE(instance, name)
                )
            """)
            conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_tenant_indexes_marqo
                ON tenant_indexes(marqo_index)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_tenant_indexes_instance
                ON tenant_indexes(instance)
            """)
            # Logical index a document's chunks live in, *within* its tenant.
            # NULL means "the tenant's default index" (resolved at read time).
            _add_column_if_missing(conn, "documents", '"index"', "TEXT")
            # -----------------------------------------------------------------
            # Per-tenant tag taxonomy (Phase 5) — one row per taxonomy node
            # (a ``domain.dimension`` value). A dimension with no values is kept
            # as a single placeholder row with ``value = ''`` so an empty
            # vocabulary (e.g. ``crop: []``) survives a round-trip. Values keep
            # their original casing for display; the tagging path lowercases at
            # match time (see ``flatten_taxonomy_values``). Each tenant's rows are
            # seeded once from ``taxonomy.json`` so nothing regresses.
            # -----------------------------------------------------------------
            conn.execute("""
                CREATE TABLE IF NOT EXISTS tenant_taxonomy_nodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    instance TEXT NOT NULL,
                    domain TEXT NOT NULL,
                    dimension TEXT NOT NULL,
                    value TEXT NOT NULL DEFAULT '',
                    created_at TEXT,
                    UNIQUE(instance, domain, dimension, value)
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_taxonomy_nodes_instance
                ON tenant_taxonomy_nodes(instance)
            """)
            # Explicit "this tenant has been seeded" marker. Row COUNT must never
            # be the idempotency key: an admin curating a bespoke vocabulary can
            # legitimately delete every node, and a count-based check would then
            # re-insert the shipped default on the very next read (or on the next
            # ``init_db``), silently fighting the admin. The marker survives an
            # empty taxonomy, so "seeded and then emptied" stays emptied.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS tenant_taxonomy_seeded (
                    instance TEXT PRIMARY KEY,
                    seeded_at TEXT
                )
            """)
            # Migration: a tenant that already carries node rows from before the
            # marker existed is by definition seeded — backfill it so the upgrade
            # never re-seeds a curated taxonomy.
            conn.execute("""
                INSERT OR IGNORE INTO tenant_taxonomy_seeded (instance, seeded_at)
                SELECT DISTINCT instance, ? FROM tenant_taxonomy_nodes
            """, (datetime.utcnow().isoformat(),))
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
            # Migration: register the existing physical index as the default
            # tenant's default so the current single-index deployment maps
            # cleanly (empty registry -> today's behaviour, zero change).
            _seed_tenant_indexes(conn)
            _seed_tenant_taxonomies(conn)
            conn.commit()


# =============================================================================
# Tenant registry (Phase 5)
# =============================================================================


def ensure_tenant_default_index(instance: str, name: Optional[str] = None) -> str:
    """Provision (idempotently) and return the physical Marqo index for THIS
    tenant's OWN default (or named) index.

    Used by the INGEST path when the registry has no entry for the document's
    tenant yet. Ingest legitimately writes data, so a fresh tenant must get its
    OWN index — a write must always land in the tenant's own namespace
    (``<ns><instance>-<name>``), NEVER the legacy / default-tenant physical index
    (which would be a cross-tenant data write). This function therefore never
    returns another tenant's physical index.

    * DEFAULT instance, ``default`` index -> the legacy physical index (kept
      identical to today's single-tenant deployment).
    * any other (tenant, logical name) with no registry row -> compute
      ``<ns><instance>-<name>`` and register it (as the tenant default when the
      logical name is ``default``). The physical Marqo index itself is created by
      the ingest activity when it doesn't yet exist.

    An already-registered (instance, name) is returned unchanged (idempotent).
    """
    inst = normalize_instance(instance)
    logical = (name or "").strip().lower() or "default"
    if not is_valid_logical_index_name(logical):
        # A malformed logical name can never alias another tenant's physical index;
        # fall back to the tenant's own default rather than propagating it. The API
        # 400s the same input instead — it was typed by a caller there. Only the
        # naming RULE is shared (``pipeline.vector_store``); the reaction is not.
        logical = "default"

    existing = get_index(inst, logical)
    if existing:
        return existing["marqo_index"]

    if inst == default_instance() and logical == "default":
        physical = marqo_physical_default()
    else:
        physical = physical_index_name(inst, logical)

    create_index_row(
        instance=inst,
        name=logical,
        marqo_index=physical,
        is_default=(logical == "default"),
    )
    return physical


def create_tenant(instance: str, display_name: Optional[str] = None, status: str = "active") -> dict:
    """Insert (or update the display name of) a tenant registry row."""
    tenant_id = (instance or "").strip().lower()
    if not tenant_id:
        raise ValueError("instance is required")
    now = datetime.utcnow().isoformat()
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                """
                INSERT INTO tenants (id, display_name, status, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    display_name = COALESCE(excluded.display_name, tenants.display_name),
                    status = excluded.status
                """,
                (tenant_id, display_name, status, now),
            )
            conn.commit()
    return get_tenant(tenant_id)


def create_tenant_row(instance: str, display_name: Optional[str] = None, status: str = "active") -> dict:
    """Idempotently ensure a tenant registry row exists.

    Unlike :func:`create_tenant` this is a pure INSERT-OR-IGNORE: if the row
    already exists it is a no-op and the *existing* row is returned unchanged —
    an existing ``display_name`` / ``status`` is never overwritten. This is the
    backfill primitive used by the reconcile: it adopts a pre-existing tenant
    (one that only ever had documents / index rows / a Keycloak org) into the
    registry without disturbing any row a human may have already curated.
    """
    tenant_id = (instance or "").strip().lower()
    if not tenant_id:
        raise ValueError("instance is required")
    now = datetime.utcnow().isoformat()
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO tenants (id, display_name, status, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (tenant_id, display_name, status, now),
            )
            conn.commit()
    return get_tenant(tenant_id)


def list_known_instances() -> list[str]:
    """The sorted set of distinct tenant instances known *locally*.

    Unions the distinct ``instance`` values of ``documents`` and
    ``tenant_indexes`` — the two places a tenant exists de-facto without ever
    having a ``tenants`` registry row. Values are normalized (trimmed,
    lowercased); a NULL/empty ``documents.instance`` is coalesced to the
    configured default instance (matching how documents are stamped and how the
    read filters coalesce), so the default tenant is always represented. This is
    the local source of truth for the reconcile — no external calls.
    """
    seen: set[str] = set()
    with get_connection() as conn:
        for row in conn.execute("SELECT DISTINCT instance FROM documents").fetchall():
            value = normalize_instance(row["instance"])
            seen.add(value)
        for row in conn.execute("SELECT DISTINCT instance FROM tenant_indexes").fetchall():
            value = (row["instance"] or "").strip().lower()
            if value:
                seen.add(value)
    return sorted(seen)


def get_tenant(instance: str) -> Optional[dict]:
    tenant_id = (instance or "").strip().lower()
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
        return dict(row) if row else None


def list_tenants() -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM tenants ORDER BY created_at ASC, id ASC").fetchall()
        return [dict(r) for r in rows]


def set_tenant_status(instance: str, status: str) -> Optional[dict]:
    tenant_id = (instance or "").strip().lower()
    with _db_lock:
        with get_connection() as conn:
            conn.execute("UPDATE tenants SET status = ? WHERE id = ?", (status, tenant_id))
            conn.commit()
    return get_tenant(tenant_id)


def delete_tenant(instance: str) -> int:
    """Delete the tenant row and *all* its index-registry rows. Returns rows removed."""
    tenant_id = (instance or "").strip().lower()
    with _db_lock:
        with get_connection() as conn:
            cur = conn.execute("DELETE FROM tenant_indexes WHERE instance = ?", (tenant_id,))
            removed_indexes = cur.rowcount or 0
            conn.execute("DELETE FROM tenants WHERE id = ?", (tenant_id,))
            conn.commit()
    return removed_indexes


# =============================================================================
# Index registry (Phase 4) — logical (instance, name) -> physical Marqo index
# =============================================================================


def list_indexes(instance: str) -> list[dict]:
    tenant_id = (instance or "").strip().lower()
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM tenant_indexes WHERE instance = ? ORDER BY is_default DESC, name ASC",
            (tenant_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_index(instance: str, name: str) -> Optional[dict]:
    tenant_id = (instance or "").strip().lower()
    idx_name = (name or "").strip().lower()
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM tenant_indexes WHERE instance = ? AND name = ?",
            (tenant_id, idx_name),
        ).fetchone()
        return dict(row) if row else None


def get_default_index(instance: str) -> Optional[dict]:
    tenant_id = (instance or "").strip().lower()
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM tenant_indexes WHERE instance = ? AND is_default = 1 LIMIT 1",
            (tenant_id,),
        ).fetchone()
        return dict(row) if row else None


def get_index_by_marqo_index(marqo_index: str) -> Optional[dict]:
    """Reverse lookup: physical Marqo index -> owning registry row (index->tenant)."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM tenant_indexes WHERE marqo_index = ?",
            ((marqo_index or "").strip(),),
        ).fetchone()
        return dict(row) if row else None


def create_index_row(
    instance: str,
    name: str,
    marqo_index: str,
    embedding_model: Optional[str] = None,
    settings_json: Optional[str] = None,
    is_default: bool = False,
    status: str = "active",
) -> dict:
    """Register a logical index for a tenant. Enforces one default per tenant."""
    tenant_id = (instance or "").strip().lower()
    idx_name = (name or "").strip().lower()
    physical = (marqo_index or "").strip()
    if not (tenant_id and idx_name and physical):
        raise ValueError("instance, name and marqo_index are required")
    now = datetime.utcnow().isoformat()
    with _db_lock:
        with get_connection() as conn:
            if is_default:
                # Only one default per tenant.
                conn.execute(
                    "UPDATE tenant_indexes SET is_default = 0 WHERE instance = ?",
                    (tenant_id,),
                )
            conn.execute(
                """
                INSERT INTO tenant_indexes (
                    instance, name, marqo_index, embedding_model, settings_json,
                    is_default, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tenant_id, idx_name, physical, embedding_model, settings_json,
                    1 if is_default else 0, status, now,
                ),
            )
            conn.commit()
    return get_index(tenant_id, idx_name)


def delete_index_row(instance: str, name: str) -> bool:
    tenant_id = (instance or "").strip().lower()
    idx_name = (name or "").strip().lower()
    with _db_lock:
        with get_connection() as conn:
            cur = conn.execute(
                "DELETE FROM tenant_indexes WHERE instance = ? AND name = ?",
                (tenant_id, idx_name),
            )
            conn.commit()
            return (cur.rowcount or 0) > 0


def resolve_marqo_index(instance: str, name: Optional[str] = None) -> Optional[str]:
    """Registry lookup -> the physical Marqo index name.

    ``name=None`` resolves the tenant's default index. Returns ``None`` when the
    registry cannot resolve the request (unregistered tenant / index) so callers
    can apply the transitional legacy fallback.
    """
    if name:
        row = get_index(instance, name)
    else:
        row = get_default_index(instance)
    return row["marqo_index"] if row else None


def resolve_ingest_index_name(
    instance: Optional[str],
    logical_index: Optional[str] = None,
    *,
    requested_index_name: Optional[str] = None,
) -> str:
    """Pick the physical Marqo index for ingest / reingest.

    Default path: registry resolve, else ``ensure_tenant_default_index`` (never
    another tenant's physical index).

    An explicit ``requested_index_name`` (Indexes-scoped bulk reindex) is honored
    only when that physical name is registered to the *same* tenant as the
    document. Cross-tenant requests fall through to the registry path.
    """
    requested = (requested_index_name or "").strip()
    if requested:
        owner = get_index_by_backend_name(requested)
        doc_instance = normalize_instance(instance)
        owner_instance = ((owner or {}).get("instance") or "").strip().lower()
        if owner and owner_instance == doc_instance:
            return resolve_backend_index(owner["marqo_index"]) or owner["marqo_index"]

    resolved = resolve_marqo_index(instance, logical_index)
    if resolved:
        return resolve_backend_index(resolved) or resolved
    ensured = ensure_tenant_default_index(instance, logical_index)
    return resolve_backend_index(ensured) or ensured


def count_documents_for_index(instance: str, name: str, include_default_null: bool = False) -> int:
    """Count documents whose chunks are bound to a logical index.

    ``include_default_null`` also counts docs with NULL ``index`` (which resolve
    to the tenant default) — used when the index being counted *is* the default.
    """
    tenant_id = (instance or "").strip().lower()
    idx_name = (name or "").strip().lower()
    default_inst = default_instance()
    with get_connection() as conn:
        clause = '"index" = ?'
        params: list = [default_inst, tenant_id, idx_name]
        if include_default_null:
            clause = '("index" = ? OR "index" IS NULL)'
        row = conn.execute(
            f'''
            SELECT COUNT(*) AS c FROM documents
            WHERE lower(COALESCE(NULLIF(trim(instance), ''), ?)) = ?
              AND {clause}
            ''',
            params,
        ).fetchone()
        return row["c"] if row else 0


def reassign_documents_to_default_index(instance: str, name: str) -> int:
    """Point a logical index's documents back at the tenant default (NULL). Returns count."""
    tenant_id = (instance or "").strip().lower()
    idx_name = (name or "").strip().lower()
    default_inst = default_instance()
    with _db_lock:
        with get_connection() as conn:
            cur = conn.execute(
                '''
                UPDATE documents SET "index" = NULL
                WHERE lower(COALESCE(NULLIF(trim(instance), ''), ?)) = ?
                  AND "index" = ?
                ''',
                (default_inst, tenant_id, idx_name),
            )
            conn.commit()
            return cur.rowcount or 0


def _seed_tenant_indexes(conn: sqlite3.Connection) -> None:
    """Register the legacy physical index as the default tenant's default index.

    Only runs when the registry is empty — so a fresh multi-tenant deployment,
    or one already carrying registry rows, is left untouched. This is what makes
    the single-index deployment map cleanly onto the registry with no behaviour
    change: default tenant -> default index -> existing physical index.
    """
    existing = conn.execute("SELECT 1 FROM tenant_indexes LIMIT 1").fetchone()
    if existing:
        return
    conn.execute(
        """
        INSERT INTO tenant_indexes (
            instance, name, marqo_index, embedding_model, settings_json,
            is_default, status, created_at
        ) VALUES (?, ?, ?, ?, ?, 1, 'active', ?)
        """,
        (
            default_instance(),
            "default",
            marqo_physical_default(),
            None,
            None,
            datetime.utcnow().isoformat(),
        ),
    )


def seed_tenant_indexes() -> None:
    """Standalone entrypoint for the seed migration (opens its own connection)."""
    with _db_lock:
        with get_connection() as conn:
            _seed_tenant_indexes(conn)
            conn.commit()


# =============================================================================
# Per-tenant tag taxonomy (Phase 5) — DB-backed replacement for taxonomy.json
# =============================================================================


def _taxonomy_nodes_from_dict(taxonomy: Optional[dict]) -> list[tuple[str, str, str]]:
    """Flatten a taxonomy dict into ``(domain, dimension, value)`` node tuples.

    A dimension with no values yields one placeholder tuple with ``value = ''``
    so an empty vocabulary survives the round-trip. Values keep their original
    casing (the tagging path lowercases at match time).
    """
    nodes: list[tuple[str, str, str]] = []
    for domain, dims in ((taxonomy or {}).get("domains") or {}).items():
        if not isinstance(dims, dict):
            continue
        domain_key = (domain or "").strip()
        for dimension, values in dims.items():
            dim_key = (dimension or "").strip()
            if not domain_key or not dim_key:
                continue
            cleaned = [v.strip() for v in values if isinstance(v, str) and v.strip()] if isinstance(values, list) else []
            if cleaned:
                for value in cleaned:
                    nodes.append((domain_key, dim_key, value))
            else:
                # Preserve the (empty) dimension as a placeholder row.
                nodes.append((domain_key, dim_key, ""))
    return nodes


def _taxonomy_from_nodes(instance: str, rows: list[dict]) -> dict:
    """Rebuild the taxonomy dict (``{instance, domains: {...}}``) from node rows."""
    domains: dict[str, dict[str, list[str]]] = {}
    for row in rows:
        domain = row["domain"]
        dimension = row["dimension"]
        value = row["value"]
        dim_map = domains.setdefault(domain, {})
        values = dim_map.setdefault(dimension, [])
        if value:
            values.append(value)
    for dim_map in domains.values():
        for dimension in dim_map:
            dim_map[dimension] = sorted(dim_map[dimension])
    return {"instance": (instance or "").strip().lower(), "domains": domains}


def list_taxonomy_nodes(instance: str) -> list[dict]:
    """Raw taxonomy node rows for a tenant (``id, domain, dimension, value``)."""
    tenant_id = (instance or "").strip().lower()
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, instance, domain, dimension, value, created_at
            FROM tenant_taxonomy_nodes
            WHERE instance = ?
            ORDER BY domain ASC, dimension ASC, value ASC
            """,
            (tenant_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def has_taxonomy(instance: str) -> bool:
    """True when the tenant has at least one taxonomy node row (i.e. non-empty).

    Not a seeding check — see :func:`taxonomy_is_seeded` for that. A tenant whose
    admin deleted every node is seeded but has no rows.
    """
    tenant_id = (instance or "").strip().lower()
    with get_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM tenant_taxonomy_nodes WHERE instance = ? LIMIT 1",
            (tenant_id,),
        ).fetchone()
        return row is not None


def taxonomy_is_seeded(instance: str) -> bool:
    """True when the tenant has already been seeded from the shipped default.

    Independent of the current row count so an intentionally emptied taxonomy is
    never resurrected.
    """
    tenant_id = (instance or "").strip().lower()
    with get_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM tenant_taxonomy_seeded WHERE instance = ? LIMIT 1",
            (tenant_id,),
        ).fetchone()
        return row is not None


def _mark_taxonomy_seeded(conn: sqlite3.Connection, instance: str) -> None:
    """Record the seed marker for ``instance`` on an existing connection."""
    conn.execute(
        "INSERT OR IGNORE INTO tenant_taxonomy_seeded (instance, seeded_at) VALUES (?, ?)",
        (instance, datetime.utcnow().isoformat()),
    )


def get_taxonomy(instance: str) -> Optional[dict]:
    """The tenant's taxonomy as a dict, or ``None`` when it has no node rows."""
    tenant_id = (instance or "").strip().lower()
    rows = list_taxonomy_nodes(tenant_id)
    if not rows:
        return None
    return _taxonomy_from_nodes(tenant_id, rows)


def _insert_taxonomy_nodes(conn: sqlite3.Connection, instance: str, nodes: list[tuple[str, str, str]]) -> int:
    """INSERT-OR-IGNORE node rows on an existing connection. Returns rows added."""
    now = datetime.utcnow().isoformat()
    added = 0
    for domain, dimension, value in nodes:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO tenant_taxonomy_nodes
                (instance, domain, dimension, value, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (instance, domain, dimension, value, now),
        )
        added += cur.rowcount or 0
    return added


def seed_taxonomy_for_instance(instance: str, taxonomy: dict) -> bool:
    """Seed a tenant's taxonomy from ``taxonomy`` **once**.

    Idempotent on the seed MARKER, not on the row count: a tenant that has been
    seeded before is left untouched even when it now has zero nodes, so an admin
    who deliberately emptied the vocabulary is not fought by the next read.
    Returns True when seeding happened.
    """
    tenant_id = (instance or "").strip().lower()
    if not tenant_id:
        return False
    nodes = _taxonomy_nodes_from_dict(taxonomy)
    with _db_lock:
        with get_connection() as conn:
            existing = conn.execute(
                "SELECT 1 FROM tenant_taxonomy_seeded WHERE instance = ? LIMIT 1",
                (tenant_id,),
            ).fetchone()
            if existing:
                return False
            _insert_taxonomy_nodes(conn, tenant_id, nodes)
            _mark_taxonomy_seeded(conn, tenant_id)
            conn.commit()
    return True


def add_taxonomy_node(instance: str, domain: str, dimension: str, value: str = "") -> Optional[dict]:
    """Add one taxonomy node (``domain.dimension`` value) for a tenant.

    ``value=""`` registers an empty dimension placeholder. Returns the created
    row, or ``None`` when it already exists (caller maps that to 409).
    """
    tenant_id = (instance or "").strip().lower()
    # Domain/dimension are structural keys — normalized to match the seeded file
    # (whose keys are lowercase). Values keep their casing for display.
    domain_key = (domain or "").strip().lower()
    dim_key = (dimension or "").strip().lower()
    value_key = (value or "").strip()
    if not (tenant_id and domain_key and dim_key):
        raise ValueError("instance, domain and dimension are required")
    now = datetime.utcnow().isoformat()
    with _db_lock:
        with get_connection() as conn:
            # Dropping a leftover empty-dimension placeholder when a real value
            # arrives keeps the dimension from lingering as "empty" forever.
            if value_key:
                conn.execute(
                    "DELETE FROM tenant_taxonomy_nodes WHERE instance = ? AND domain = ? AND dimension = ? AND value = ''",
                    (tenant_id, domain_key, dim_key),
                )
            try:
                cur = conn.execute(
                    """
                    INSERT INTO tenant_taxonomy_nodes
                        (instance, domain, dimension, value, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (tenant_id, domain_key, dim_key, value_key, now),
                )
            except sqlite3.IntegrityError:
                return None
            node_id = cur.lastrowid
            conn.commit()
            row = conn.execute(
                "SELECT id, instance, domain, dimension, value, created_at FROM tenant_taxonomy_nodes WHERE id = ?",
                (node_id,),
            ).fetchone()
            return dict(row) if row else None


def rename_taxonomy_node(
    instance: str, domain: str, dimension: str, value: str, new_value: str
) -> Optional[dict]:
    """Rename a taxonomy node's value within its ``domain.dimension``.

    Returns the updated row, ``None`` when the source node does not exist, and
    raises ``ValueError`` (mapped to 409 by the caller) if the target value
    already exists for that ``domain.dimension``.
    """
    tenant_id = (instance or "").strip().lower()
    domain_key = (domain or "").strip().lower()
    dim_key = (dimension or "").strip().lower()
    old_value = (value or "").strip()
    target = (new_value or "").strip()
    if not target:
        raise ValueError("new_value is required")
    with _db_lock:
        with get_connection() as conn:
            row = conn.execute(
                "SELECT id FROM tenant_taxonomy_nodes WHERE instance = ? AND domain = ? AND dimension = ? AND value = ?",
                (tenant_id, domain_key, dim_key, old_value),
            ).fetchone()
            if not row:
                return None
            if target != old_value:
                clash = conn.execute(
                    "SELECT 1 FROM tenant_taxonomy_nodes WHERE instance = ? AND domain = ? AND dimension = ? AND value = ?",
                    (tenant_id, domain_key, dim_key, target),
                ).fetchone()
                if clash:
                    raise ValueError("target value already exists")
            conn.execute(
                "UPDATE tenant_taxonomy_nodes SET value = ? WHERE id = ?",
                (target, row["id"]),
            )
            conn.commit()
            updated = conn.execute(
                "SELECT id, instance, domain, dimension, value, created_at FROM tenant_taxonomy_nodes WHERE id = ?",
                (row["id"],),
            ).fetchone()
            return dict(updated) if updated else None


def delete_taxonomy_node(instance: str, domain: str, dimension: str, value: str = "") -> bool:
    """Delete one taxonomy node. Returns True when a row was removed.

    Removing a dimension's LAST value re-inserts the ``value = ''`` placeholder
    so the (now empty) dimension survives the round-trip exactly as an explicitly
    created empty dimension does — deleting a value must never silently delete
    the dimension it belonged to. Use :func:`delete_taxonomy_dimension` to drop a
    dimension outright.
    """
    tenant_id = (instance or "").strip().lower()
    domain_key = (domain or "").strip().lower()
    dim_key = (dimension or "").strip().lower()
    value_key = (value or "").strip()
    with _db_lock:
        with get_connection() as conn:
            cur = conn.execute(
                "DELETE FROM tenant_taxonomy_nodes WHERE instance = ? AND domain = ? AND dimension = ? AND value = ?",
                (tenant_id, domain_key, dim_key, value_key),
            )
            removed = (cur.rowcount or 0) > 0
            if removed and value_key:
                remaining = conn.execute(
                    "SELECT 1 FROM tenant_taxonomy_nodes WHERE instance = ? AND domain = ? AND dimension = ? LIMIT 1",
                    (tenant_id, domain_key, dim_key),
                ).fetchone()
                if not remaining:
                    _insert_taxonomy_nodes(conn, tenant_id, [(domain_key, dim_key, "")])
            conn.commit()
            return removed


def delete_taxonomy_dimension(instance: str, domain: str, dimension: str) -> int:
    """Delete a whole ``domain.dimension`` (all values plus its placeholder).

    The only way to actually remove a dimension — the per-value delete path
    preserves it. Returns the number of rows removed (0 when unknown).
    """
    tenant_id = (instance or "").strip().lower()
    domain_key = (domain or "").strip().lower()
    dim_key = (dimension or "").strip().lower()
    with _db_lock:
        with get_connection() as conn:
            cur = conn.execute(
                "DELETE FROM tenant_taxonomy_nodes WHERE instance = ? AND domain = ? AND dimension = ?",
                (tenant_id, domain_key, dim_key),
            )
            conn.commit()
            return cur.rowcount or 0


def _seed_tenant_taxonomies(conn: sqlite3.Connection) -> None:
    """Seed every locally-known tenant's taxonomy from ``taxonomy.json`` once.

    Runs inside :func:`init_db` (same connection). Idempotent per tenant on the
    seed MARKER (never the row count), so a re-run — or a tenant whose admin has
    curated (or deliberately emptied) its taxonomy — is never disturbed by an API
    restart. The default file
    taxonomy is loaded lazily (via ``domain_tags.base``) so ``db`` keeps no static
    dependency on the tagging package; any failure is swallowed so startup never
    breaks on it.
    """
    try:
        from .domain_tags.base import load_taxonomy
        default_taxonomy = load_taxonomy()
    except Exception:  # noqa: BLE001 - seeding must never block init_db
        return
    nodes = _taxonomy_nodes_from_dict(default_taxonomy)
    if not nodes:
        return
    instances: set[str] = {default_instance()}
    for table, column in (("documents", "instance"), ("tenant_indexes", "instance"), ("tenants", "id")):
        try:
            for row in conn.execute(f"SELECT DISTINCT {column} FROM {table}").fetchall():
                instances.add(normalize_instance(row[0]))
        except sqlite3.Error:
            continue
    for instance in instances:
        existing = conn.execute(
            "SELECT 1 FROM tenant_taxonomy_seeded WHERE instance = ? LIMIT 1",
            (instance,),
        ).fetchone()
        if existing:
            continue
        _insert_taxonomy_nodes(conn, instance, nodes)
        _mark_taxonomy_seeded(conn, instance)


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
    index: Optional[str] = None,
):
    """Insert or update a document record.

    ``instance`` (and ``index``, the logical index within the tenant) are applied
    on INSERT only. Updates leave the existing tenant stamp alone so a re-upload /
    restart cannot silently reassign tenants. ``index`` NULL means the tenant's
    default index (resolved at read/ingest time).
    """
    now = datetime.utcnow().isoformat()
    instance_value = normalize_instance(instance)
    index_value = (index or "").strip().lower() or None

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
                        latest_job_id = COALESCE(?, latest_job_id)
                    WHERE workflow_id = ?
                """, (
                    document_id, canonical_document_id, filename, display_name,
                    source_filename, source_manifest_name, source_file_fingerprint,
                    filepath, stage,
                    page_count, chunk_count, error_message, now,
                    ocr_completed_at, translation_completed_at, chunks_completed_at, ingested_at,
                    source_type, canonical_input_type, 1 if stop_after_ocr else 0,
                    original_artifact_id, normalized_artifact_id, latest_job_id,
                    workflow_id
                ))
            else:
                try:
                    _claim_live_fingerprint_on_conn(
                        conn, instance_value, source_file_fingerprint, workflow_id
                    )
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
                    instance, "index"
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    instance_value, index_value,
                ))
                except LiveFingerprintConflict:
                    conn.rollback()
                    raise
                except sqlite3.IntegrityError:
                    conn.rollback()
                    fingerprint = (source_file_fingerprint or document_id or "").strip()
                    existing = _live_document_by_fingerprint_on_conn(
                        conn, instance_value, fingerprint
                    )
                    if existing and existing.get("workflow_id") != workflow_id:
                        raise LiveFingerprintConflict(existing) from None
                    raise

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

    if doc.get("source_type") == "prepared_chunks":
        # Persisted chunks prove preparation, never successful publication.
        return {"workflow_id": workflow_id, "updated": False, "stage": doc["stage"],
                "page_count": doc["page_count"], "chunk_count": doc["chunk_count"]}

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
    job_running = bool(latest_job and latest_job.get("status") == "running")
    updated = False
    now = datetime.utcnow().isoformat()

    # Highest-confidence reconciliation first: if chunks exist, the document has
    # already reached chunk review materiality even if the workflow stalled.
    # Do not promote while a job is still running — chunk persist finishes
    # before auto-tag, and Approve must wait for Temporal chunk_review.
    if (
        chunk_count > 0
        and current_stage not in {"chunk_review", "ready_for_ingestion", "ingesting", "completed"}
        and not job_running
    ):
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
    # Skip while a job is running so streaming OCR pages cannot unlock Approve.
    elif (
        materialized_pages > 0
        and current_stage in {"registered", "ocr_processing"}
        and not job_running
    ):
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


def _live_document_by_fingerprint_on_conn(
    conn: sqlite3.Connection, instance: str, fingerprint: str
) -> Optional[dict]:
    fingerprint = (fingerprint or "").strip()
    if not fingerprint:
        return None
    default_inst = default_instance()
    inst = normalize_instance(instance)
    row = conn.execute(
        """
        SELECT * FROM documents
        WHERE (is_disabled = 0 OR is_disabled IS NULL)
          AND lower(COALESCE(NULLIF(trim(instance), ''), ?)) = ?
          AND (
                document_id = ?
             OR source_file_fingerprint = ?
             OR canonical_document_id = ?
          )
        ORDER BY
          CASE stage
            WHEN 'completed' THEN 0
            WHEN 'failed' THEN 2
            ELSE 1
          END,
          created_at ASC
        LIMIT 1
        """,
        (default_inst, inst, fingerprint, fingerprint, fingerprint),
    ).fetchone()
    return dict(row) if row else None


def find_live_document_by_fingerprint(
    instance: str, fingerprint: str
) -> Optional[dict]:
    """Return the preferred live row for this tenant + content hash.

    Matches ``document_id``, ``source_file_fingerprint``, or
    ``canonical_document_id``. Soft-deleted rows are skipped. When several
    live rows share the hash (legacy DBs), prefer ``completed``, then
    non-failed, then the oldest ``created_at``. New inserts are serialized
    by ``document_live_fingerprints`` even if those historical duplicates
    remain.
    """
    with get_connection() as conn:
        return _live_document_by_fingerprint_on_conn(conn, instance, fingerprint)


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
    where_sql, params, match_nothing = _document_list_filters(
        stage=stage,
        include_demo=include_demo,
        include_disabled=include_disabled,
        instances=instances,
    )
    if match_nothing:
        return []

    with get_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM documents
            WHERE 1=1 {where_sql}
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        ).fetchall()
        return [dict(row) for row in rows]


def count_documents(
    stage: Optional[str] = None,
    include_demo: bool = False,
    include_disabled: bool = False,
    instances: Optional[list[str]] = None,
) -> int:
    """Count documents matching the same filters as :func:`list_documents`."""
    where_sql, params, match_nothing = _document_list_filters(
        stage=stage,
        include_demo=include_demo,
        include_disabled=include_disabled,
        instances=instances,
    )
    if match_nothing:
        return 0

    with get_connection() as conn:
        row = conn.execute(
            f"SELECT COUNT(*) AS c FROM documents WHERE 1=1 {where_sql}",
            params,
        ).fetchone()
        return int(row["c"] if row else 0)


def _document_list_filters(
    *,
    stage: Optional[str] = None,
    include_demo: bool = False,
    include_disabled: bool = False,
    instances: Optional[list[str]] = None,
) -> tuple[str, list, bool]:
    """Shared WHERE fragments for list/count. Returns (sql, params, match_nothing)."""
    # Note: filters are hardcoded SQL fragments based on boolean flags / enums, not free text.
    demo_filter = "" if include_demo else "AND (is_demo = 0 OR is_demo IS NULL)"
    disabled_filter = "" if include_disabled else "AND (is_disabled = 0 OR is_disabled IS NULL)"
    stage_filter = "AND stage = ?" if stage else ""
    params: list = []
    if stage:
        params.append(stage)

    instance_filter, instance_params, match_nothing = _normalized_instance_filter(instances, "instance")
    if match_nothing:
        return "", [], True
    params.extend(instance_params)

    # Placeholder order must match params: stage (optional), then instance scope.
    where_sql = f"{stage_filter} {demo_filter} {disabled_filter} {instance_filter}"
    return where_sql, params, False


def get_document_summary_counts(
    include_demo: bool = False,
    include_disabled: bool = False,
    instances: Optional[list[str]] = None,
) -> dict:
    """Return aggregate document counts for dashboard and migration planning."""
    with get_connection() as conn:
        demo_filter = "" if include_demo else "AND (is_demo = 0 OR is_demo IS NULL)"
        disabled_filter = "" if include_disabled else "AND (is_disabled = 0 OR is_disabled IS NULL)"
        job_demo_filter = "" if include_demo else "AND (d.is_demo = 0 OR d.is_demo IS NULL)"
        job_disabled_filter = "" if include_disabled else "AND (d.is_disabled = 0 OR d.is_disabled IS NULL)"
        instance_filter, params, match_nothing = _normalized_instance_filter(instances, "instance")
        job_instance_filter, job_params, _ = _normalized_instance_filter(instances, "d.instance")
        if match_nothing:
            instance_filter = job_instance_filter = "AND 0"

        # Every SUM(CASE ...) is COALESCE-wrapped so a tenant with ZERO matching
        # documents returns all-zero ints, never NULL. Over an empty result set a
        # bare SUM() yields NULL (only COUNT() returns 0), and those NULLs would
        # fail the int fields of DocumentCohortsResponse -> 500 on an empty tenant.
        row = conn.execute(f"""
            SELECT
                COUNT(*) AS total_documents,
                COALESCE(SUM(CASE WHEN source_manifest_name IS NOT NULL THEN 1 ELSE 0 END), 0) AS authoritative_documents,
                COALESCE(SUM(CASE WHEN source_manifest_name IS NULL THEN 1 ELSE 0 END), 0) AS legacy_documents,
                COALESCE(SUM(CASE WHEN stage = 'completed' THEN 1 ELSE 0 END), 0) AS completed_documents,
                COALESCE(SUM(CASE WHEN stage IN ('ocr_review', 'translation_review', 'chunk_review') THEN 1 ELSE 0 END), 0) AS review_queue,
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
        return dict(row)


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
            row = conn.execute(
                """
                SELECT instance, source_file_fingerprint
                FROM documents WHERE workflow_id = ?
                """,
                (workflow_id,),
            ).fetchone()
            conn.execute(
                "UPDATE documents SET is_disabled = ?, updated_at = ? WHERE workflow_id = ?",
                (1 if is_disabled else 0, datetime.utcnow().isoformat(), workflow_id)
            )
            if is_disabled:
                _release_live_fingerprint_on_conn(conn, workflow_id)
            elif row:
                try:
                    _claim_live_fingerprint_on_conn(
                        conn,
                        row["instance"],
                        row["source_file_fingerprint"],
                        workflow_id,
                    )
                except LiveFingerprintConflict:
                    # Another live winner already holds this hash.
                    pass
            conn.commit()


def set_all_chunks_excluded(workflow_id: str, is_excluded: bool = True) -> int:
    """Mark every chunk for a document as excluded (or clear exclusion).

    Used when soft-deleting a document or disabling it for queries so the
    cascade to chunks is visible in SQLite, not only in Marqo. Returns rows updated.
    """
    with _db_lock:
        with get_connection() as conn:
            cur = conn.execute(
                "UPDATE chunks SET is_excluded = ? WHERE workflow_id = ?",
                (1 if is_excluded else 0, workflow_id),
            )
            conn.commit()
            return int(cur.rowcount or 0)


def set_document_query_enabled(workflow_id: str, query_enabled: bool = True) -> Optional[dict]:
    """Turn a document on/off for search queries (does not soft-delete)."""
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                "UPDATE documents SET query_enabled = ?, updated_at = ? WHERE workflow_id = ?",
                (1 if query_enabled else 0, datetime.utcnow().isoformat(), workflow_id),
            )
            conn.commit()
    return get_document(workflow_id)


def set_document_display_name(workflow_id: str, display_name: Optional[str]) -> Optional[dict]:
    """Set or clear the human-facing display name (None clears → filename fallback in UI)."""
    cleaned = (display_name or "").strip() or None
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                "UPDATE documents SET display_name = ?, updated_at = ? WHERE workflow_id = ?",
                (cleaned, datetime.utcnow().isoformat(), workflow_id),
            )
            conn.commit()
    return get_document(workflow_id)


_DOCUMENT_CASCADE_TABLES = (
    "prepared_imports",
    "chunk_tags",
    "chunks",
    "pages",
    "document_jobs",
    "document_artifacts",
    "document_index_status",
)


def delete_document(workflow_id: str, *, cascade: bool = False) -> dict:
    """Hard-delete a document.

    Refuses the documents-row-only delete: there are no foreign keys, so that
    left pages/chunks/jobs/artifacts/index_status as orphans. Pass
    ``cascade=True`` to delete those child rows in one transaction. Audit logs
    are retained. MinIO objects are not touched — purge artifacts first, and
    cascade refuses while any ``minio://`` artifact still lacks ``purged_at``.
    """
    if not cascade:
        raise ValueError(
            "Hard delete refuses to drop only the documents row. Pass "
            "cascade=True to delete pages/chunks/tags/jobs/artifacts/"
            "index_status, or use soft-delete plus purge_document_artifacts."
        )
    counts = {table: 0 for table in _DOCUMENT_CASCADE_TABLES}
    counts["documents"] = 0
    with _db_lock:
        with get_connection() as conn:
            leftover = conn.execute(
                """
                SELECT COUNT(*) AS n FROM document_artifacts
                WHERE workflow_id = ?
                  AND storage_uri LIKE 'minio://%'
                  AND (purged_at IS NULL OR purged_at = '')
                """,
                (workflow_id,),
            ).fetchone()
            unpurged = int(leftover["n"] if leftover else 0)
            if unpurged:
                raise ValueError(
                    "Hard delete refuses to drop artifact metadata while MinIO "
                    "objects are still tracked. Purge artifacts first "
                    f"({unpurged} unpurged minio:// object"
                    f"{'s' if unpurged != 1 else ''})."
                )
            for table in _DOCUMENT_CASCADE_TABLES:
                cur = conn.execute(
                    f"DELETE FROM {table} WHERE workflow_id = ?",
                    (workflow_id,),
                )
                counts[table] = int(cur.rowcount or 0)
            cur = conn.execute(
                "DELETE FROM documents WHERE workflow_id = ?",
                (workflow_id,),
            )
            counts["documents"] = int(cur.rowcount or 0)
            # Drop the live hash claim after the row is gone so a later ingest
            # of the same bytes can INSERT. Re-homes onto a remaining live alias.
            _release_live_fingerprint_on_conn(conn, workflow_id)
            conn.commit()
    return counts


def report_orphan_rows() -> dict:
    """Child-table rows whose workflow_id is not in documents.

    Audit logs are listed separately and are not cascade-deleted.
    """
    with get_connection() as conn:
        tables: dict[str, list[dict]] = {}
        for table in _DOCUMENT_CASCADE_TABLES:
            rows = conn.execute(
                f"""
                SELECT workflow_id, COUNT(*) AS n FROM {table}
                WHERE workflow_id NOT IN (SELECT workflow_id FROM documents)
                GROUP BY workflow_id
                """
            ).fetchall()
            tables[table] = [dict(row) for row in rows]
        audit = conn.execute(
            """
            SELECT workflow_id, COUNT(*) AS n FROM audit_logs
            WHERE workflow_id NOT IN (SELECT workflow_id FROM documents)
            GROUP BY workflow_id
            """
        ).fetchall()
        return {
            "tables": tables,
            "audit_logs": [dict(row) for row in audit],
        }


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
        "ocr_completed_at", "translation_completed_at", "chunks_completed_at", "ingested_at",
        "source_type", "canonical_input_type", "original_artifact_id", "normalized_artifact_id",
        "latest_job_id", "filepath", "filename", "display_name", "document_id",
        "canonical_document_id", "source_filename", "source_manifest_name",
        "source_file_fingerprint", "stop_after_ocr", "reindex_required", "reindex_reason",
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


def _normalized_instance_filter(
    instances: Optional[list[str]],
    column: str,
) -> tuple[str, list, bool]:
    """Build an ``AND ... IN (...)`` instance predicate for a joined ``documents`` column.

    Returns ``(sql_fragment, params, match_nothing)``. ``instances=None`` means
    unrestricted → empty fragment. An empty list means "no accessible tenants" →
    ``match_nothing=True`` so callers can short-circuit.
    """
    if instances is None:
        return "", [], False
    default_inst = default_instance()
    normalized = sorted({normalize_instance(i) for i in instances})
    if not normalized:
        return "", [], True
    placeholders = ",".join("?" for _ in normalized)
    fragment = f"AND lower(COALESCE(NULLIF(trim({column}), ''), ?)) IN ({placeholders})"
    return fragment, [default_inst, *normalized], False


def _strict_instance_filter(
    instances: Optional[list[str]],
    column: str,
) -> tuple[str, list, bool]:
    """Strict instance predicate that does NOT coalesce a NULL/blank column to default.

    Like :func:`_normalized_instance_filter` but for joins where an *orphaned*
    row (no owning document, so the joined ``column`` is NULL) must NOT be
    attributed to the DEFAULT tenant. Use with an ``INNER JOIN`` so orphan rows
    drop out entirely. Returns ``(sql_fragment, params, match_nothing)``;
    ``instances=None`` → unrestricted (empty fragment).
    """
    if instances is None:
        return "", [], False
    normalized = sorted({(i or "").strip().lower() for i in instances if (i or "").strip()})
    if not normalized:
        return "", [], True
    placeholders = ",".join("?" for _ in normalized)
    fragment = f"AND {column} IS NOT NULL AND lower(trim({column})) IN ({placeholders})"
    return fragment, normalized, False


def list_operations_queue(
    limit: int = 100,
    offset: int = 0,
    include_demo: bool = False,
    include_disabled: bool = False,
    instances: Optional[list[str]] = None,
) -> tuple[list[dict], int]:
    instance_filter, instance_params, match_nothing = _normalized_instance_filter(
        instances, "d.instance"
    )
    if match_nothing:
        return [], 0
    with get_connection() as conn:
        demo_filter = "" if include_demo else "AND (d.is_demo = 0 OR d.is_demo IS NULL)"
        disabled_filter = "" if include_disabled else "AND (d.is_disabled = 0 OR d.is_disabled IS NULL)"
        where_clause = f"""
            (
                d.stage IN ('ocr_review', 'translation_review', 'chunk_review', 'ready_for_ingestion', 'failed')
                OR d.reindex_required = 1
                OR (j.status = 'running')
            ) {demo_filter} {disabled_filter} {instance_filter}
        """
        total_row = conn.execute(f"""
            SELECT COUNT(*) AS count
            FROM documents d
            LEFT JOIN document_jobs j ON j.id = d.latest_job_id
            WHERE {where_clause}
        """, tuple(instance_params)).fetchone()
        rows = conn.execute(f"""
            SELECT
                d.workflow_id,
                d.filename,
                d.stage,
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
        """, (*instance_params, limit, offset)).fetchall()
        return [dict(row) for row in rows], (total_row["count"] if total_row else 0)


def list_runs(
    limit: int = 100,
    offset: int = 0,
    status: Optional[str] = None,
    instances: Optional[list[str]] = None,
) -> list[dict]:
    """List document jobs, optionally scoped to a set of tenant instances.

    ``instances=None`` (unrestricted) preserves the original un-joined query
    verbatim. When scoped, the job is joined to its owning ``documents`` row and
    filtered by ``instance`` so a restricted caller never sees another tenant's
    run.
    """
    instance_filter, instance_params, match_nothing = _normalized_instance_filter(
        instances, "d.instance"
    )
    if match_nothing:
        return []
    with get_connection() as conn:
        if instances is None:
            if status:
                rows = conn.execute("""
                    SELECT * FROM document_jobs
                    WHERE status = ?
                    ORDER BY started_at DESC, id DESC
                    LIMIT ? OFFSET ?
                """, (status, limit, offset)).fetchall()
            else:
                rows = conn.execute("""
                    SELECT * FROM document_jobs
                    ORDER BY started_at DESC, id DESC
                    LIMIT ? OFFSET ?
                """, (limit, offset)).fetchall()
            return [dict(row) for row in rows]

        status_filter = "AND j.status = ?" if status else ""
        status_params = [status] if status else []
        rows = conn.execute(f"""
            SELECT j.* FROM document_jobs j
            JOIN documents d ON d.workflow_id = j.workflow_id
            WHERE 1=1 {status_filter} {instance_filter}
            ORDER BY j.started_at DESC, j.id DESC
            LIMIT ? OFFSET ?
        """, (*status_params, *instance_params, limit, offset)).fetchall()
        return [dict(row) for row in rows]


def list_index_summaries(
    include_demo: bool = False,
    include_disabled: bool = False,
    instances: Optional[list[str]] = None,
) -> list[dict]:
    """Summarize per-index coverage, optionally scoped to a set of tenants.

    ``instances=None`` (unrestricted) returns every index's summary. When scoped,
    only indexes backing documents in one of ``instances`` are summarized so a
    tenant caller never learns another tenant's index names / document counts. An
    empty list matches nothing.
    """
    instance_filter, instance_params, match_nothing = _normalized_instance_filter(
        instances, "d.instance"
    )
    if match_nothing:
        return []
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
            WHERE 1=1 {demo_filter} {disabled_filter} {instance_filter}
            GROUP BY s.index_name
            ORDER BY s.index_name
        """, tuple(instance_params)).fetchall()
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
            elif artifact_type in {"normalized_pdf", "normalized_spreadsheet", "normalized_docx"}:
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


def mark_artifact_purged(artifact_id: int, purged_at: Optional[str] = None) -> None:
    """Stamp an artifact row after its MinIO object was deleted."""
    stamp = purged_at or datetime.utcnow().isoformat()
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                "UPDATE document_artifacts SET purged_at = ? WHERE id = ?",
                (stamp, artifact_id),
            )
            conn.commit()


def mark_document_search_removed(workflow_id: str, index_name: str) -> int:
    """Align one index-status row with a successful Marqo purge (status=removed)."""
    if not index_name:
        return 0
    upsert_document_index_status(
        workflow_id,
        index_name,
        chunk_count_indexed=0,
        status="removed",
        details={"reason": "removed_from_search"},
    )
    return 1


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


def list_workflow_ids_for_index(
    index_name: str,
    *,
    mode: str = "stale",
    include_demo: bool = False,
    include_disabled: bool = False,
    instances: Optional[list[str]] = None,
) -> list[str]:
    """Return workflow ids that have index status on ``index_name``.

    ``mode``:
      - ``stale``: documents flagged ``reindex_required``
      - ``all``: stale docs plus those in completed / ready_for_ingestion / chunk_review
        (same eligibility the Indexes console used before it was scoped)
    """
    if mode not in {"stale", "all"}:
        raise ValueError(f"unsupported mode: {mode}")

    instance_filter, instance_params, match_nothing = _normalized_instance_filter(
        instances, "d.instance"
    )
    if match_nothing:
        return []

    demo_filter = "" if include_demo else "AND (d.is_demo = 0 OR d.is_demo IS NULL)"
    disabled_filter = "" if include_disabled else "AND (d.is_disabled = 0 OR d.is_disabled IS NULL)"
    if mode == "stale":
        eligibility = "AND d.reindex_required = 1"
    else:
        eligibility = (
            "AND (d.reindex_required = 1 "
            "OR d.stage IN ('completed', 'ready_for_ingestion', 'chunk_review'))"
        )

    with get_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT d.workflow_id
            FROM document_index_status s
            JOIN documents d ON d.workflow_id = s.workflow_id
            WHERE s.index_name = ?
              {demo_filter}
              {disabled_filter}
              {instance_filter}
              {eligibility}
            ORDER BY d.updated_at DESC, d.workflow_id
            """,
            (index_name, *instance_params),
        ).fetchall()
        return [row["workflow_id"] for row in rows]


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

        legacy_marqo_id = get_legacy_marqo_doc_id(identifier)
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
    metadata: Optional[dict] = None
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
                    old_value, new_value, metadata, timestamp
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                workflow_id, document_id, action_type,
                entity_type, entity_id, field_name,
                old_value, new_value, metadata_json, now
            ))
            conn.commit()
            return cursor.lastrowid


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

        return [dict(row) for row in rows]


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
        instances: Optional tenant scope. ``None`` = unrestricted (all tenants);
            a list restricts to audit entries whose owning document belongs to
            one of these instances so a tenant caller never sees another
            tenant's audit trail. An empty list matches nothing.

    Returns:
        List of audit log entries as dicts, with document filename included
    """
    # When scoped to a tenant, join STRICTLY (INNER JOIN + no orphan->default
    # coalesce): an audit row whose document was deleted (LEFT JOIN would yield a
    # NULL instance that coalesces to DEFAULT_INSTANCE) must NOT surface to the
    # default-tenant caller — those rows carry the deleted doc's page/chunk
    # old/new content. Unrestricted callers keep the LEFT JOIN (filename shown
    # even for orphaned rows).
    instance_filter, instance_params, match_nothing = _strict_instance_filter(
        instances, "d.instance"
    )
    if match_nothing:
        return []
    join_type = "LEFT JOIN" if instances is None else "INNER JOIN"
    action_filter = "AND a.action_type = ?" if action_type else ""
    action_params = [action_type] if action_type else []
    with get_connection() as conn:
        rows = conn.execute(f"""
            SELECT a.*, d.filename
            FROM audit_logs a
            {join_type} documents d ON a.workflow_id = d.workflow_id
            WHERE 1=1 {action_filter} {instance_filter}
            ORDER BY a.timestamp DESC
            LIMIT ? OFFSET ?
        """, (*action_params, *instance_params, limit, offset)).fetchall()

        return [dict(row) for row in rows]


def get_all_audit_log_count(
    action_type: Optional[str] = None,
    instances: Optional[list[str]] = None,
) -> int:
    """Get total count of all audit logs (optionally scoped to ``instances``).

    Mirrors :func:`get_all_audit_logs`: a scoped call joins STRICTLY (INNER JOIN,
    no orphan->default coalesce) so a deleted-doc audit row is never counted for
    the default tenant.
    """
    instance_filter, instance_params, match_nothing = _strict_instance_filter(
        instances, "d.instance"
    )
    if match_nothing:
        return 0
    join_type = "LEFT JOIN" if instances is None else "INNER JOIN"
    action_filter = "AND a.action_type = ?" if action_type else ""
    action_params = [action_type] if action_type else []
    with get_connection() as conn:
        row = conn.execute(f"""
            SELECT COUNT(*) as cnt
            FROM audit_logs a
            {join_type} documents d ON a.workflow_id = d.workflow_id
            WHERE 1=1 {action_filter} {instance_filter}
        """, (*action_params, *instance_params)).fetchone()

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


def delete_pages(workflow_id: str, page_numbers: list[int] | None = None) -> int:
    """Delete page rows for a document. Returns rows removed.

    When ``page_numbers`` is omitted or empty, every page for ``workflow_id``
    is removed — used by force re-OCR (#123) so resume skip cannot keep stale
    OCR text.
    """
    with _db_lock:
        with get_connection() as conn:
            if page_numbers:
                numbers = sorted({int(n) for n in page_numbers if n})
                if not numbers:
                    return 0
                placeholders = ",".join("?" * len(numbers))
                cur = conn.execute(
                    f"""
                    DELETE FROM pages
                    WHERE workflow_id = ? AND page_number IN ({placeholders})
                    """,
                    (workflow_id, *numbers),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM pages WHERE workflow_id = ?",
                    (workflow_id,),
                )
            conn.commit()
            return int(cur.rowcount)


def snapshot_page_ocr_edits(workflow_id: str) -> dict[int, dict]:
    """Capture operator OCR edits/notes keyed by page number (#123)."""
    snapshot: dict[int, dict] = {}
    for page in get_pages(workflow_id):
        page_number = int(page.get("page_number") or 0)
        if not page_number:
            continue
        edited = page.get("edited_markdown")
        notes = page.get("reviewer_notes")
        if edited is None and not notes:
            continue
        snapshot[page_number] = {
            "edited_markdown": edited,
            "reviewer_notes": notes,
        }
    return snapshot


def restore_page_ocr_edits(workflow_id: str, snapshot: dict[int, dict]) -> int:
    """Re-apply OCR edits/notes after force re-OCR. Returns pages touched.

    Review status is always reset to ``False`` because OCR content changed and
    pages need fresh operator review.
    """
    if not snapshot:
        return 0
    restored = 0
    for page_number, fields in snapshot.items():
        updated = update_page(
            workflow_id,
            int(page_number),
            edited_markdown=fields.get("edited_markdown"),
            reviewer_notes=fields.get("reviewer_notes"),
            is_reviewed=False,
        )
        if updated is not None:
            restored += 1
    return restored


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
    """Count pages that already have a translation, without loading markdown bodies."""
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS c FROM pages
            WHERE workflow_id = ?
              AND (
                COALESCE(translated_markdown, '') != ''
                OR COALESCE(edited_translation, '') != ''
              )
            """,
            (workflow_id,),
        ).fetchone()
        return int((row["c"] if row else 0) or 0)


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

def next_chunk_version(workflow_id: str) -> int:
    """Return the next chunk version for a document."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(chunk_version), 0) AS max_version FROM chunks WHERE workflow_id = ?",
            (workflow_id,),
        ).fetchone()
    max_version = int(row["max_version"]) if row and row["max_version"] is not None else 0
    return max_version + 1


def reset_chunks_for_checkpoint(workflow_id: str) -> None:
    """Prepare for a fresh checkpointing run by clearing prior chunk rows."""
    with _db_lock:
        with get_connection() as conn:
            conn.execute("DELETE FROM chunks WHERE workflow_id = ?", (workflow_id,))
            # Preserve manual reviewer tags; only clear auto tags on re-chunk.
            conn.execute(
                "DELETE FROM chunk_tags WHERE workflow_id = ? AND source = 'auto'",
                (workflow_id,),
            )
            conn.commit()


def append_chunk_checkpoint(workflow_id: str, chunks: list[dict]) -> None:
    """Append/replace chunk rows for a checkpoint slice (no full-document wipe)."""
    if not chunks:
        return
    with _db_lock:
        with get_connection() as conn:
            for chunk in chunks:
                conn.execute(
                    """
                    INSERT INTO chunks (
                        workflow_id, chunk_number, original_text, edited_text,
                        token_count, page_start, page_end,
                        source_page_numbers_json, source_spans_json,
                        section_title, content_type, is_reference,
                        chunking_provider, chunking_model, chunking_config_json,
                        chunking_run_id, chunk_version,
                        is_reviewed, is_excluded, reviewer_notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(workflow_id, chunk_number) DO UPDATE SET
                        original_text = excluded.original_text,
                        edited_text = excluded.edited_text,
                        token_count = excluded.token_count,
                        page_start = excluded.page_start,
                        page_end = excluded.page_end,
                        source_page_numbers_json = excluded.source_page_numbers_json,
                        source_spans_json = excluded.source_spans_json,
                        section_title = excluded.section_title,
                        content_type = excluded.content_type,
                        is_reference = excluded.is_reference,
                        chunking_provider = excluded.chunking_provider,
                        chunking_model = excluded.chunking_model,
                        chunking_config_json = excluded.chunking_config_json,
                        chunking_run_id = excluded.chunking_run_id,
                        chunk_version = excluded.chunk_version,
                        is_reviewed = excluded.is_reviewed,
                        is_excluded = excluded.is_excluded,
                        reviewer_notes = excluded.reviewer_notes
                    """,
                    (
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
                        int(chunk.get("chunk_version") or 1),
                        1 if chunk.get("is_reviewed") else 0,
                        1 if chunk.get("is_excluded") else 0,
                        chunk.get("reviewer_notes"),
                    ),
                )
            conn.commit()


class PreparedImportConflict(ValueError):
    """A prepared import would reuse an existing tenant document identity."""


def assert_prepared_import_available(conn, instance: str, document_id: str, fingerprint: str):
    """Check again inside the import's write transaction, not just preflight.

    Legacy documents need not have unique logical IDs. Reject all their aliases
    (including disabled ones) without adding a constraint that breaks old data.
    """
    row = conn.execute(
        """SELECT workflow_id FROM documents
           WHERE lower(COALESCE(NULLIF(trim(instance), ''), ?)) = ?
             AND (document_id = ? OR canonical_document_id = ?
                  OR (source_file_fingerprint = ? AND COALESCE(is_disabled, 0) = 0))
           LIMIT 1""",
        (default_instance(), instance, document_id, document_id, fingerprint),
    ).fetchone()
    if row:
        raise PreparedImportConflict("Document identity or source file already exists in this tenant")


def create_prepared_document(document: dict, chunks: list[dict], artifacts: list[dict]) -> None:
    """Create only; document, chunks, manual tags and artifacts commit together.

    BEGIN IMMEDIATE serializes the identity check across connections/processes.
    Object uploads happen before this transaction; the service compensates on
    failure. No existing row is ever updated and no indexing job is created.
    """
    workflow_id = document["workflow_id"]
    now = datetime.utcnow().isoformat()
    with _db_lock, get_connection() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        assert_prepared_import_available(
            conn, document["instance"], document["document_id"], document["source_file_fingerprint"],
        )
        _claim_live_fingerprint_on_conn(
            conn, document["instance"], document["source_file_fingerprint"], workflow_id,
        )
        conn.execute(
            """INSERT INTO documents (
                workflow_id, document_id, canonical_document_id, filename,
                source_filename, source_file_fingerprint, filepath, instance,
                stage, page_count, chunk_count, source_type, canonical_input_type,
                query_enabled, created_at, updated_at, chunks_completed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)""",
            (workflow_id, document["document_id"], document["document_id"],
             document["filename"], document["filename"], document["source_file_fingerprint"],
             artifacts[0]["storage_uri"], document["instance"],
             DocumentStage.READY_FOR_INGESTION.value, document["page_count"], len(chunks),
             "prepared_chunks", "prepared_chunks", now, now, now),
        )
        for chunk in chunks:
            conn.execute(
                """INSERT INTO chunks (
                    workflow_id, chunk_number, original_text, token_count,
                    page_start, page_end, source_page_numbers_json, source_spans_json,
                    section_title, content_type, is_reference, is_excluded,
                    chunking_provider, chunk_version, is_reviewed
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'prepared_import', 1, 0)""",
                (workflow_id, chunk["chunk_number"], chunk["text"], chunk["token_count"],
                 chunk["page_start"], chunk["page_end"], chunk["source_page_numbers_json"],
                 chunk["source_spans_json"], chunk["section_title"], chunk["content_type"],
                 chunk["is_reference"], chunk["is_excluded"]),
            )
            conn.executemany(
                """INSERT INTO chunk_tags (
                    workflow_id, chunk_number, dimension, value, source, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'manual', ?, ?)""",
                [(workflow_id, chunk["chunk_number"], tag.dimension, tag.value, now, now)
                 for tag in chunk["tags"]],
            )
        for artifact in artifacts:
            cursor = conn.execute(
                """INSERT INTO document_artifacts (
                    workflow_id, artifact_type, stage, storage_uri, mime_type,
                    filename, size_bytes, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (workflow_id, artifact["artifact_type"], DocumentStage.READY_FOR_INGESTION.value,
                 artifact["storage_uri"], artifact["mime_type"], artifact["filename"],
                 artifact["size_bytes"], json.dumps(artifact["metadata"], ensure_ascii=False), now),
            )
            pointer = "normalized_artifact_id" if artifact["artifact_type"] == "normalized_pdf" else "original_artifact_id"
            conn.execute(f"UPDATE documents SET {pointer} = ? WHERE workflow_id = ?",
                         (cursor.lastrowid, workflow_id))
        target = document.get("publication_target")
        if target:
            conn.execute("""INSERT INTO prepared_imports
                (workflow_id, logical_index, physical_index, backend, backend_url, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (workflow_id, target["logical_index"], target["physical_index"], target["backend"], target["backend_url"], now))
            conn.execute('UPDATE documents SET "index" = ? WHERE workflow_id = ?',
                         (target["logical_index"], workflow_id))
            changed = conn.execute("""UPDATE prepared_uploads SET status = 'committed'
                WHERE workflow_id = ? AND status = 'uploading'""", (workflow_id,)).rowcount
            if changed != 1:
                raise ValueError("Prepared upload reservation is no longer active")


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
            # Preserve manual reviewer tags; only clear auto tags on re-chunk.
            conn.execute(
                "DELETE FROM chunk_tags WHERE workflow_id = ? AND source = 'auto'",
                (workflow_id,),
            )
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
            # Drop manual tags whose chunk_number no longer exists after re-chunk.
            conn.execute(
                """
                DELETE FROM chunk_tags
                WHERE workflow_id = ?
                  AND source = 'manual'
                  AND chunk_number NOT IN (
                      SELECT chunk_number FROM chunks WHERE workflow_id = ?
                  )
                """,
                (workflow_id, workflow_id),
            )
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
        return _attach_domain_tags(chunks, workflow_id)


def _chunk_search_filter(
    *,
    query: str = "",
    tags: Optional[list[str]] = None,
    include_excluded: bool = False,
    stage: Optional[str] = None,
    instances: Optional[list[str]] = None,
    workflow_id: Optional[str] = None,
) -> tuple[str, list]:
    """Shared predicates for paginated search and complete chunk exports."""
    from .domain_tags.base import split_query_and_tags

    text_query, inline_tags = split_query_and_tags(query)
    tag_filters: list[tuple[str, str]] = []
    for raw_tag in list(tags or []) + inline_tags:
        text = (raw_tag or "").strip().lower()
        if ":" not in text:
            continue
        dimension, value = text.split(":", 1)
        dimension = dimension.strip()
        value = value.strip()
        if not dimension or not value:
            continue
        pair = (dimension, value)
        if pair not in tag_filters:
            tag_filters.append(pair)

    where_clauses = ["1=1"]
    params: list = []

    if not include_excluded:
        where_clauses.append("c.is_excluded = 0")
    if stage:
        where_clauses.append("d.stage = ?")
        params.append(stage)
    if workflow_id is not None:
        where_clauses.append("c.workflow_id = ?")
        params.append(workflow_id)
    instance_filter, instance_params, match_nothing = _normalized_instance_filter(instances, "d.instance")
    if match_nothing:
        where_clauses.append("1 = 0")
    elif instance_filter:
        where_clauses.append(instance_filter.removeprefix("AND "))
        params.extend(instance_params)
    if text_query and text_query.strip():
        # Empty edits fall back to original text in chunk reads and exports.
        where_clauses.append("LOWER(COALESCE(NULLIF(c.edited_text, ''), c.original_text, '')) LIKE ?")
        params.append(f"%{text_query.strip().lower()}%")
    for dimension, value in tag_filters:
        where_clauses.append(
            """
            EXISTS (
                SELECT 1
                FROM chunk_tags ct
                WHERE ct.workflow_id = c.workflow_id
                  AND ct.chunk_number = c.chunk_number
                  AND LOWER(ct.dimension) = ?
                  AND LOWER(ct.value) = ?
            )
            """
        )
        params.extend([dimension, value])

    return " AND ".join(where_clauses), params


def search_chunks(
    *,
    query: str = "",
    tags: Optional[list[str]] = None,
    limit: int = 100,
    offset: int = 0,
    include_excluded: bool = False,
    stage: Optional[str] = None,
    instances: Optional[list[str]] = None,
) -> tuple[list[dict], int]:
    """Search chunks, scoped to owning tenants (None = unrestricted)."""
    where_sql, params = _chunk_search_filter(
        query=query, tags=tags, include_excluded=include_excluded,
        stage=stage, instances=instances,
    )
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

    workflow_ids = sorted({str(chunk.get("workflow_id")) for chunk in chunks if chunk.get("workflow_id")})
    tag_maps = {workflow_id: get_chunk_tags_map(workflow_id) for workflow_id in workflow_ids}
    for chunk in chunks:
        workflow_id = str(chunk.get("workflow_id") or "")
        chunk_number = int(chunk.get("chunk_number") or 0)
        tags_for_chunk = tag_maps.get(workflow_id, {}).get(chunk_number, [])
        chunk["domain_tags"] = tags_for_chunk
        chunk["domain_tags_flat"] = "|".join(
            sorted(
                {
                    f"{tag['dimension']}:{tag['value']}"
                    for tag in tags_for_chunk
                    if tag.get("dimension") and tag.get("value")
                }
            )
        )

    return chunks, total


def iter_export_chunks(
    *,
    workflow_id: Optional[str] = None,
    query: str = "",
    tags: Optional[list[str]] = None,
    include_excluded: bool = False,
    stage: Optional[str] = None,
    instances: Optional[list[str]] = None,
):
    """Read all matching chunks and tags from one SQLite cursor/snapshot.

    No LIMIT/OFFSET loop: concurrent edits cannot move rows between pages or
    attach tags from a different snapshot. Memory is bounded to one chunk.
    """
    where_sql, params = _chunk_search_filter(
        workflow_id=workflow_id, query=query, tags=tags,
        include_excluded=include_excluded, stage=stage, instances=instances,
    )
    with get_connection() as conn:
        cursor = conn.execute(
            f"""
            SELECT c.*, d.document_id, d.filename, d.instance,
                d.display_name AS source_display_name,
                d.stage AS source_stage,
                d.query_enabled AS source_query_enabled,
                d.is_disabled AS source_is_disabled,
                ct.dimension AS tag_dimension, ct.value AS tag_value,
                ct.source AS tag_source, ct.created_at AS tag_created_at,
                ct.updated_at AS tag_updated_at
            FROM chunks c
            JOIN documents d ON d.workflow_id = c.workflow_id
            LEFT JOIN chunk_tags ct ON ct.workflow_id = c.workflow_id
                AND ct.chunk_number = c.chunk_number
            WHERE {where_sql}
            ORDER BY d.updated_at DESC, c.workflow_id, c.chunk_number,
                ct.dimension, ct.value
            """,
            params,
        )
        current = None
        key = None
        for row in cursor:
            next_key = (row["workflow_id"], row["chunk_number"])
            if key != next_key:
                if current is not None:
                    yield current
                current = dict(row)
                for name in ("is_reviewed", "is_excluded", "is_reference"):
                    current[name] = bool(current[name])
                for name in ("source_query_enabled", "source_is_disabled"):
                    if current[name] is not None:
                        current[name] = bool(current[name])
                current["domain_tags"] = []
                for name in ("dimension", "value", "source", "created_at", "updated_at"):
                    current.pop(f"tag_{name}")
                key = next_key
            if row["tag_dimension"] is not None:
                current["domain_tags"].append({
                    name: row[f"tag_{name}"]
                    for name in ("dimension", "value", "source", "created_at", "updated_at")
                })
        if current is not None:
            yield current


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
            enriched = _attach_domain_tags([chunk], workflow_id)
            return enriched[0] if enriched else chunk
        return None


def _attach_domain_tags(chunks: list[dict], workflow_id: str) -> list[dict]:
    if not chunks:
        return chunks
    tag_map = get_chunk_tags_map(workflow_id)
    for chunk in chunks:
        chunk_num = int(chunk.get("chunk_number") or 0)
        tags = tag_map.get(chunk_num, [])
        chunk["domain_tags"] = tags
        chunk["domain_tags_flat"] = "|".join(
            sorted({f"{t['dimension']}:{t['value']}" for t in tags if t.get("dimension") and t.get("value")})
        )
    return chunks


def get_chunk_tags_map(workflow_id: str) -> dict[int, list[dict]]:
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT chunk_number, dimension, value, source, created_at, updated_at
            FROM chunk_tags
            WHERE workflow_id = ?
            ORDER BY chunk_number, dimension, value
            """,
            (workflow_id,),
        ).fetchall()
    tag_map: dict[int, list[dict]] = {}
    for row in rows:
        item = dict(row)
        item["tag"] = f"{item['dimension']}:{item['value']}"
        tag_map.setdefault(int(item["chunk_number"]), []).append(item)
    return tag_map


def get_chunk_tags(workflow_id: str, chunk_number: int) -> list[dict]:
    return get_chunk_tags_map(workflow_id).get(chunk_number, [])


def replace_chunk_tags(
    workflow_id: str,
    chunk_number: int,
    tags: list[dict],
    *,
    source: str,
) -> list[dict]:
    from datetime import datetime

    now = datetime.utcnow().isoformat()
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                """
                DELETE FROM chunk_tags
                WHERE workflow_id = ? AND chunk_number = ? AND source = ?
                """,
                (workflow_id, chunk_number, source),
            )
            for tag in tags:
                dimension = (tag.get("dimension") or "").strip()
                value = (tag.get("value") or "").strip()
                if not dimension or not value:
                    continue
                conn.execute(
                    """
                    INSERT INTO chunk_tags (
                        workflow_id, chunk_number, dimension, value, source, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(workflow_id, chunk_number, dimension, value)
                    DO UPDATE SET
                        source = CASE
                            WHEN chunk_tags.source = 'manual' THEN chunk_tags.source
                            ELSE excluded.source
                        END,
                        updated_at = excluded.updated_at
                    """,
                    (workflow_id, chunk_number, dimension, value, source, now, now),
                )
            conn.commit()
    return get_chunk_tags(workflow_id, chunk_number)


def delete_auto_chunk_tags(workflow_id: str) -> None:
    with _db_lock:
        with get_connection() as conn:
            conn.execute(
                "DELETE FROM chunk_tags WHERE workflow_id = ? AND source = 'auto'",
                (workflow_id,),
            )
            conn.commit()


def get_domain_tags_flat_for_document_chunk(document_id: str, chunk_number: int) -> Optional[str]:
    """Return pipe-separated domain tags for a Marqo hit keyed by document_id + chunk."""
    if not document_id or not chunk_number:
        return None
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT ct.dimension, ct.value
            FROM documents d
            JOIN chunk_tags ct ON ct.workflow_id = d.workflow_id
            WHERE d.document_id = ? AND ct.chunk_number = ?
            ORDER BY ct.dimension, ct.value
            """,
            (document_id, int(chunk_number)),
        ).fetchall()
    labels = sorted(
        {
            f"{row['dimension']}:{row['value']}"
            for row in rows
            if row["dimension"] and row["value"]
        }
    )
    return "|".join(labels) if labels else None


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


def delete_chunk(workflow_id: str, chunk_num: int) -> bool:
    """Hard-delete one chunk from SQLite (and its tags). Leaves chunk numbers as-is.

    Returns True if a chunk row was deleted. Updates documents.chunk_count to the
    remaining row count.
    """
    with _db_lock:
        with get_connection() as conn:
            existing = conn.execute(
                "SELECT id FROM chunks WHERE workflow_id = ? AND chunk_number = ?",
                (workflow_id, chunk_num),
            ).fetchone()
            if not existing:
                return False
            conn.execute(
                "DELETE FROM chunk_tags WHERE workflow_id = ? AND chunk_number = ?",
                (workflow_id, chunk_num),
            )
            conn.execute(
                "DELETE FROM chunks WHERE workflow_id = ? AND chunk_number = ?",
                (workflow_id, chunk_num),
            )
            remaining = conn.execute(
                "SELECT COUNT(*) AS n FROM chunks WHERE workflow_id = ?",
                (workflow_id,),
            ).fetchone()
            conn.execute(
                "UPDATE documents SET chunk_count = ?, updated_at = ? WHERE workflow_id = ?",
                (int(remaining["n"] or 0), datetime.utcnow().isoformat(), workflow_id),
            )
            conn.commit()
            return True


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
    stored_index = all_settings.get("search_index_name", {}).get("value", "documents-index")
    return {
        "searchMethod": all_settings.get("search_method", {}).get("value", "HYBRID"),
        "limit": int(all_settings.get("search_limit", {}).get("value", "12")),
        "alpha": float(all_settings.get("search_alpha", {}).get("value", "0.6")),
        "rankingMethod": all_settings.get("search_ranking_method", {}).get("value", "rrf"),
        "showHighlights": all_settings.get("search_show_highlights", {}).get("value", "true") == "true",
        "efSearch": int(all_settings.get("search_ef_search", {}).get("value", "256")),
        "indexName": resolve_backend_index(stored_index) or stored_index,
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


def get_index_by_backend_name(name: str) -> Optional[dict]:
    """Resolve a canonical or backend-mapped name without changing ownership."""
    row = get_index_by_marqo_index(name)
    if row is not None or vector_store_backend() != "qdrant":
        return row
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM tenant_indexes").fetchall()
    matches = [dict(r) for r in rows if resolve_backend_index(r["marqo_index"]) == name]
    # A mapping collision must not grant access through an arbitrary owner.
    return matches[0] if len(matches) == 1 else None


def _persist_search_index_name(value: str) -> str:
    """Store the Marqo-era name when the UI posts the resolved Qdrant collection.

    GET returns the backend-resolved name so a cutover actually searches Qdrant.
    PUT must not write that resolved name into ``search_index_name``, or flipping
    back to Marqo would query a collection that only exists on Qdrant.
    """
    clean = (value or "").strip()
    if vector_store_backend() != "qdrant" or not clean:
        return clean
    owner = get_index_by_backend_name(clean)
    if owner is not None:
        return owner["marqo_index"]
    if clean == qdrant_physical_default():
        return (
            os.environ.get("MARQO_INDEX_NAME") or DEFAULT_PHYSICAL_INDEX
        ).strip() or DEFAULT_PHYSICAL_INDEX
    return clean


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
            if ui_key == "indexName":
                value = _persist_search_index_name(str(value))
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
