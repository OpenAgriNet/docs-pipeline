"""Logical index resolution and Marqo index operations."""

import logging
import os
from typing import Optional

from fastapi import HTTPException

from .. import db, vector_store
from ..search_query import Filter, Match, any_of
from ..auth.models import AuthUser
from ..auth.tenancy import allowed_instances
from ..instances import default_instance, normalize_instance

# Match-nothing clause used when a restricted caller hits an index that cannot
# filter on `instance`. Must not name the missing field (Marqo 400, see #55).
LEGACY_UNSCOPED_BLOCK_FILTER = Match("doc_id", "__none__")


def default_physical_index() -> str:
    return vector_store.default_physical_index()


def new_marqo_index_name(instance: str, name: str) -> str:
    """Return the canonical physical name for a newly provisioned index."""
    clean = (name or "").strip().lower()
    if not vector_store.is_valid_logical_index_name(clean):
        raise HTTPException(
            400,
            "index name must match ^[a-z0-9_]{1,40}$ (letters, digits, _ only)",
        )
    return vector_store.physical_index_name(normalize_instance(instance), clean)


def physical_for_backend(name: str | None) -> Optional[str]:
    """Map a stored (usually Marqo) physical name onto the active backend."""
    return vector_store.resolve_backend_index(name)


def resolve_unrestricted_search_index() -> str:
    """Collection unrestricted search should query after a backend flip.

    The persisted ``search_index_name`` setting is a Marqo-era value (a clean DB
    seeds ``documents-index``) and does not follow ``QDRANT_INDEX_NAME``. Resolve
    it here so ``VECTOR_STORE_BACKEND=qdrant`` actually queries the Qdrant
    collection.
    """
    stored = db.get_search_settings().get("indexName")
    return physical_for_backend(stored) or default_physical_index()


def resolve_index(instance: str | None, name: Optional[str] = None) -> Optional[str]:
    """Resolve a tenant's logical index to a physical collection on the active backend."""
    normalized = normalize_instance(instance)
    physical = db.resolve_marqo_index(normalized, name)
    if physical:
        return physical_for_backend(physical)
    if name:
        raise HTTPException(404, "Index not found")
    if normalized == default_instance():
        return default_physical_index()
    return None


class IndexSettingsView:
    """Expose a store/index pair through the capability-probe interface."""

    __slots__ = ("_store", "_index_name")

    def __init__(self, store: vector_store.VectorStore, index_name: str) -> None:
        self._store = store
        self._index_name = index_name

    def get_settings(self) -> dict:
        return self._store.get_settings(self._index_name)


def allow_unscoped_legacy_search() -> bool:
    """Emergency override: unfiltered restricted search on indexes with no `instance`.

    Off by default. Enable only for a known single-tenant legacy index that cannot
    be rebuilt yet. Do not leave this on in a multi-tenant deployment.
    """
    return os.environ.get("ALLOW_UNSCOPED_LEGACY_SEARCH", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def legacy_search_blocked(filters: Filter | None) -> bool:
    """True when tenant scoping selected the match-nothing legacy block."""
    return filters == LEGACY_UNSCOPED_BLOCK_FILTER


def marqo_instance_filter(user: AuthUser, index) -> Filter | None:
    """Build a fail-closed tenant filter for a live Marqo index."""
    permitted = allowed_instances(user)
    if permitted is None:
        return None
    if not vector_store.index_has_instance_field(index):
        caller = sorted(permitted)
        if allow_unscoped_legacy_search():
            logging.warning(
                "ALLOW_UNSCOPED_LEGACY_SEARCH is on; restricted search is "
                "unfiltered on an index with no instance field "
                "(caller_instances=%s)",
                caller,
            )
            return None
        logging.warning(
            "Fail-closed restricted search: index has no filterable instance "
            "field (caller_instances=%s)",
            caller,
        )
        return LEGACY_UNSCOPED_BLOCK_FILTER
    if not permitted:
        return Match("instance", "__none__")
    return any_of("instance", sorted(permitted))


def create_marqo_index_with_schema(
    marqo_index: str,
    embedding_model: Optional[str] = None,
    settings_override: Optional[dict] = None,
) -> dict:
    """Create a physical Marqo index with the canonical passage schema."""
    store = vector_store.get_vector_store()
    settings = vector_store.passage_index_settings(
        model=embedding_model,
        overrides=settings_override,
    )
    target = physical_for_backend(marqo_index) or marqo_index
    if store.index_exists(target):
        if db.get_index_by_marqo_index(marqo_index) is None:
            raise HTTPException(
                409,
                f"Physical Marqo index '{marqo_index}' already exists and is not "
                "registered to this tenant; refusing to adopt it.",
            )
        return settings
    store.create_index(target, settings)
    return settings


def _prepared_purge_scope(workflow_id: str | None) -> dict:
    # Only this SQL-owned source kind guarantees fully stamped ownership.
    # Standard/legacy records retain the existing ambiguity safeguards.
    doc = db.get_document(workflow_id) if workflow_id else None
    if doc and doc.get("source_type") == "prepared_chunks":
        if not doc.get("instance"):
            raise ValueError("Prepared import has no owning instance")
        return {"instance": doc["instance"]}
    return {}


def delete_single_chunk_from_marqo(
    document_id: str,
    chunk_num: int,
    index_name: str = "documents-index",
    workflow_id: Optional[str] = None,
) -> dict:
    return vector_store.get_vector_store().delete_chunk(
        document_id,
        chunk_num,
        index_name,
        workflow_id=workflow_id,
        **_prepared_purge_scope(workflow_id),
    )


def delete_chunks_from_marqo(
    document_id: str,
    index_name: str = "documents-index",
    workflow_id: Optional[str] = None,
) -> dict:
    return vector_store.get_vector_store().delete_document(
        document_id,
        index_name,
        workflow_id=workflow_id,
        **_prepared_purge_scope(workflow_id),
    )


def purge_document_search_indexes(
    *,
    workflow_id: str,
    document_id: str | None,
    instance: str | None,
    logical_index: str | None = None,
) -> dict:
    """Delete this document from every recorded Marqo index plus the resolved one.

    Each ``document_index_status`` row is marked ``removed`` only after that
    index's purge succeeds. Raises HTTP 502 if a purge reports an error so the
    caller can refuse to flip disable / query-off.
    """
    names = {
        row["index_name"]
        for row in db.list_document_index_status(workflow_id)
        if row.get("index_name")
    }
    if document_id:
        target = resolve_index(instance, logical_index)
        if target:
            names.add(target)
    if not document_id or not names:
        return {"deleted": 0, "indexes": []}

    deleted = 0
    purged: list[str] = []
    for stored in sorted(names):
        target = physical_for_backend(stored) or stored
        result = delete_chunks_from_marqo(
            document_id, index_name=target, workflow_id=workflow_id
        )
        if result.get("error"):
            raise HTTPException(
                502,
                f"Failed to remove document from Marqo ({target}): {result['error']}",
            )
        deleted += int(result.get("deleted", 0) or 0)
        db.mark_document_search_removed(workflow_id, index_name=stored)
        if target != stored:
            db.mark_document_search_removed(workflow_id, index_name=target)
        purged.append(target)
    return {"deleted": deleted, "indexes": purged}
