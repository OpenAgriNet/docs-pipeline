"""Direct tests for ``pipeline.services.search`` (framework-free boundary)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from pipeline.services import search as search_service
from pipeline.services.search import SearchServiceError, empty_search_result, run_search
from pipeline.vector_store import VectorStoreError


def test_prepare_query_for_e5_prefixes_once():
    assert search_service.prepare_query_for_e5("milk yield") == "query: milk yield"
    assert search_service.prepare_query_for_e5("query: already") == "query: already"


def test_expand_query_gu_v1_appends_terms():
    expanded = search_service.expand_query("fever", "gu-v1")
    assert expanded.startswith("fever")
    assert "pyrexia" in expanded


def test_empty_search_result_shape():
    result = empty_search_result("milk", include_raw_hits=True)
    assert result["effective_config"]["index_name"] is None
    assert result["hits"] == []
    assert result["raw_hits"] == []
    assert result["candidate_count"] == 0
    assert result["final_count"] == 0


def test_run_search_happy_path_calls_store_and_caps_per_doc():
    store = MagicMock()
    store.search.return_value = {"hits": [
        {"_id": "1", "doc_id": "d1", "text": "a", "_score": 3.0},
        {"_id": "2", "doc_id": "d1", "text": "b", "_score": 2.0},
        {"_id": "3", "doc_id": "d1", "text": "c", "_score": 1.0},
        {"_id": "4", "doc_id": "d2", "text": "d", "_score": 0.5},
    ]}
    settings = {"maxChunksPerDoc": 2, "limit": 10, "useE5Prefix": True}
    result = run_search(index_name="documents-index", query="milk", settings=settings, payload={}, store=store)
    store.search.assert_called_once()
    assert store.search.call_args.args[0] == "documents-index"
    assert store.search.call_args.args[1].text.startswith("query:")
    assert [h["doc_id"] for h in result["hits"]] == ["d1", "d1", "d2"], "two per document"
    assert result["final_count"] == 3
    assert result["candidate_count"] == 4


def test_run_search_marqo_failure_raises_search_service_error():
    store = MagicMock()
    store.search.side_effect = VectorStoreError("down")
    with pytest.raises(SearchServiceError, match="Vector search failed"):
        run_search(index_name="documents-index", query="milk", settings={}, payload={}, store=store)


def test_run_search_unsupported_domain_tags_raises_search_service_error():
    store = MagicMock()
    store.field_names.return_value = {"text", "description"}
    payload = {"domain_tags": ["species:cattle"]}
    with pytest.raises(SearchServiceError, match="does not support domain tag filters"):
        run_search(index_name="legacy-index", query="milk", settings={}, payload=payload, store=store)
    store.search.assert_not_called()


def test_explicit_zero_alpha_is_preserved():
    store = MagicMock()
    store.search.return_value = {"hits": []}
    run_search(index_name="idx", query="milk", settings={"alpha": 0.9},
               payload={"hybrid_alpha": 0.0}, store=store)
    assert store.search.call_args.args[1].alpha == 0.0
    run_search(index_name="idx", query="milk", settings={"alpha": 0.0}, payload={}, store=store)
    assert store.search.call_args.args[1].alpha == 0.0
