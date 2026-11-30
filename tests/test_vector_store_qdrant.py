"""Unit tests for the Qdrant vector-store adapter (#151)."""

from __future__ import annotations

import os

import pytest

pytest.importorskip("qdrant_client")

from pipeline.search_query import Match, SearchQuery, all_of
from pipeline.embedding import (
    SparseVector,
    ensure_passage_prefix,
    ensure_query_prefix,
    l2_normalize,
    reset_embedder,
)
from pipeline.vector_store import (
    default_physical_index,
    get_vector_store,
    resolve_backend_index,
    vector_store_backend,
)
from pipeline.vector_store_qdrant import (
    _DOMAIN_TAG_KEYS_FIELD,
    _payload_from_record,
    compile_filter,
    record_id_to_point_id,
    sentence_windows,
)


def test_e5_prefixes():
    assert ensure_passage_prefix("hello").startswith("passage:")
    assert ensure_passage_prefix("passage: already") == "passage: already"
    assert ensure_query_prefix("hello").startswith("query:")
    assert ensure_query_prefix("query: already") == "query: already"


def test_sentence_windows_match_three_sentences_with_one_overlap():
    assert sentence_windows("One. Two. Three. Four. Five.") == [
        "One. Two. Three.",
        "Three. Four. Five.",
    ]
    assert sentence_windows("One. Two.") == ["One. Two."]


def test_l2_normalize_unit_length():
    vector = l2_normalize([3.0, 4.0])
    assert vector == pytest.approx([0.6, 0.8])


def test_record_id_to_point_id_is_stable_uuid():
    a = record_id_to_point_id("a" * 32)
    b = record_id_to_point_id("a" * 32)
    c = record_id_to_point_id("b" * 32)
    assert a == b
    assert a != c
    assert len(a) == 36


def test_parse_filter_is_reference_false():
    filt = compile_filter(Match("is_reference", False))
    assert filt is not None
    assert filt.must
    cond = filt.must[0]
    assert cond.key == "is_reference"
    assert cond.match.value is False


def test_parse_filter_and_instance():
    filt = compile_filter(all_of(Match("is_reference", False), Match("instance", "amul")))
    assert filt is not None
    assert len(filt.must) == 2
    keys = {cond.key for cond in filt.must}
    assert keys == {"is_reference", "instance"}


def test_parse_filter_domain_tag():
    filt = compile_filter(Match("domain_tags", "species:cattle"))
    assert filt is not None
    cond = filt.must[0]
    assert cond.key == _DOMAIN_TAG_KEYS_FIELD
    assert cond.match.value == "species:cattle"


def test_parse_filter_domain_tag_does_not_match_prefix_sibling():
    cattle = compile_filter(Match("domain_tags", "species:cattle"))
    breed = compile_filter(Match("domain_tags", "species:cattle-breed"))
    cattle_cond = cattle.must[0]
    breed_cond = breed.must[0]
    assert cattle_cond.key == _DOMAIN_TAG_KEYS_FIELD
    assert breed_cond.key == _DOMAIN_TAG_KEYS_FIELD
    assert cattle_cond.match.value == "species:cattle"
    assert breed_cond.match.value == "species:cattle-breed"
    assert cattle_cond.match.value != breed_cond.match.value
    assert type(cattle_cond.match).__name__ == "MatchValue"
    assert type(breed_cond.match).__name__ == "MatchValue"


def test_payload_stores_exact_domain_tag_keys_not_pipe_string():
    cattle = _payload_from_record({"_id": "a" * 32, "domain_tags": "|species:cattle|"})
    breed = _payload_from_record({"_id": "b" * 32, "domain_tags": "|species:cattle-breed|"})
    assert cattle[_DOMAIN_TAG_KEYS_FIELD] == ["species:cattle"]
    assert breed[_DOMAIN_TAG_KEYS_FIELD] == ["species:cattle-breed"]
    assert cattle["domain_tags"] == "|species:cattle|"
    assert breed["domain_tags"] == "|species:cattle-breed|"
    cattle_filter = compile_filter(Match("domain_tags", "species:cattle"))
    cond = cattle_filter.must[0]
    assert cond.match.value in cattle[_DOMAIN_TAG_KEYS_FIELD]
    assert cond.match.value not in breed[_DOMAIN_TAG_KEYS_FIELD]


def test_vector_store_backend_defaults_to_marqo(monkeypatch):
    monkeypatch.delenv("VECTOR_STORE_BACKEND", raising=False)
    assert vector_store_backend() == "marqo"


def test_unknown_backend_fails_instead_of_querying_marqo(monkeypatch):
    monkeypatch.setenv("VECTOR_STORE_BACKEND", "qdrnat")
    with pytest.raises(ValueError, match="Unsupported VECTOR_STORE_BACKEND"):
        get_vector_store()


def test_explicit_mapping_is_idempotent_with_inferred_suffix(monkeypatch):
    monkeypatch.setenv("VECTOR_STORE_BACKEND", "qdrant")
    monkeypatch.setenv("MARQO_INDEX_NAME", "documents-index")
    monkeypatch.setenv("QDRANT_INDEX_NAME", "documents-index-qdrant")
    monkeypatch.setenv("QDRANT_INDEX_MAP", "t-tenant-a-vet=vet-shadow")
    mapped = resolve_backend_index("t-tenant-a-vet")
    assert mapped == "vet-shadow"
    assert resolve_backend_index(mapped) == mapped


def test_custom_default_does_not_acquire_tenant_suffix(monkeypatch):
    monkeypatch.setenv("VECTOR_STORE_BACKEND", "qdrant")
    monkeypatch.setenv("QDRANT_INDEX_NAME", "shadow")
    monkeypatch.setenv("QDRANT_INDEX_SUFFIX", "-qdrant")
    assert resolve_backend_index("documents-index") == "shadow"
    assert resolve_backend_index("shadow") == "shadow"


def test_default_physical_index_uses_qdrant_name(monkeypatch):
    monkeypatch.setenv("VECTOR_STORE_BACKEND", "qdrant")
    monkeypatch.setenv("MARQO_INDEX_NAME", "rebuild")
    monkeypatch.setenv("QDRANT_INDEX_NAME", "rebuild-qdrant")
    assert default_physical_index() == "rebuild-qdrant"
    monkeypatch.delenv("QDRANT_INDEX_NAME", raising=False)
    assert default_physical_index() == "rebuild"


def test_default_physical_index_marqo_ignores_qdrant_name(monkeypatch):
    monkeypatch.setenv("VECTOR_STORE_BACKEND", "marqo")
    monkeypatch.setenv("MARQO_INDEX_NAME", "rebuild")
    monkeypatch.setenv("QDRANT_INDEX_NAME", "rebuild-qdrant")
    assert default_physical_index() == "rebuild"


def test_get_vector_store_qdrant_branch(monkeypatch):
    monkeypatch.setenv("VECTOR_STORE_BACKEND", "qdrant")
    monkeypatch.setenv("QDRANT_URL", "http://qdrant.test:6333")

    class _FakeEmbedder:
        dense_dim = 8

        def embed_passages(self, texts):
            raise NotImplementedError

        def embed_queries(self, texts):
            raise NotImplementedError

        def embed_sparse_plain(self, texts):
            return [SparseVector(indices=[1], values=[1.0]) for _ in texts]

    reset_embedder(_FakeEmbedder())
    try:
        store = get_vector_store()
        assert store.url == "http://qdrant.test:6333"
        assert store.__class__.__name__ == "QdrantStore"
    finally:
        reset_embedder(None)
        monkeypatch.delenv("VECTOR_STORE_BACKEND", raising=False)


def test_update_documents_metadata_only_uses_set_payload(monkeypatch):
    from pipeline.vector_store_qdrant import QdrantStore, record_id_to_point_id

    calls = []

    class _FakeClient:
        def set_payload(self, **kwargs):
            calls.append(kwargs)

        def retrieve(self, **kwargs):
            raise AssertionError("retrieve should not run for metadata-only updates")

    store = QdrantStore(url="http://qdrant.test:6333", client=_FakeClient())
    monkeypatch.setattr(store, "index_exists", lambda _index: True)
    record_id = "a" * 32
    result = store.update_documents(
        "idx",
        [{"_id": record_id, "instance": "amul"}],
    )
    assert result["updated"] == 1
    assert len(calls) == 1
    assert calls[0]["points"] == [record_id_to_point_id(record_id)]
    assert calls[0]["payload"]["instance"] == "amul"
    assert calls[0]["payload"]["record_id"] == record_id


def test_describe_index_rejects_wrong_dense_dim():
    from types import SimpleNamespace

    from pipeline.vector_store_qdrant import QdrantStore

    class _FakeEmbedder:
        dense_dim = 1024

    class _FakeClient:
        def get_collections(self):
            return SimpleNamespace(collections=[SimpleNamespace(name="idx")])

        def get_collection(self, name):
            dense = SimpleNamespace(
                size=384, distance=SimpleNamespace(value="Dot"),
                multivector_config=SimpleNamespace(
                    comparator=SimpleNamespace(value="MaxSim")
                ),
            )
            bm25 = SimpleNamespace(modifier=SimpleNamespace(value="Idf"))
            return SimpleNamespace(
                config=SimpleNamespace(
                    params=SimpleNamespace(
                        vectors={"dense": dense},
                        sparse_vectors={"bm25": bm25},
                    )
                ),
                payload_schema={"doc_id": SimpleNamespace()},
                points_count=1,
            )

    store = QdrantStore(
        url="http://qdrant.test:6333",
        client=_FakeClient(),
        embedder=_FakeEmbedder(),
    )
    report = store.describe_index("idx")
    assert report.exists is True
    assert "text_for_embedding" not in report.tensor_fields
    assert report.has_passage_tensor is False
    assert any("size 384" in error for error in report.schema_errors)


def test_describe_index_rejects_dense_only_collection():
    from types import SimpleNamespace

    from pipeline.vector_store_qdrant import QdrantStore

    class _FakeEmbedder:
        dense_dim = 1024

    class _FakeClient:
        def get_collections(self):
            return SimpleNamespace(collections=[SimpleNamespace(name="idx")])

        def get_collection(self, name):
            dense = SimpleNamespace(
                size=1024, distance=SimpleNamespace(value="Dot"),
                multivector_config=SimpleNamespace(
                    comparator=SimpleNamespace(value="MaxSim")
                ),
            )
            return SimpleNamespace(
                config=SimpleNamespace(
                    params=SimpleNamespace(
                        vectors={"dense": dense},
                        sparse_vectors={},
                    )
                ),
                payload_schema={"doc_id": SimpleNamespace()},
                points_count=1,
            )

    store = QdrantStore(
        url="http://qdrant.test:6333",
        client=_FakeClient(),
        embedder=_FakeEmbedder(),
    )
    report = store.describe_index("idx")
    assert report.has_passage_tensor is False
    assert report.tensor_fields == set()
    assert any("bm25" in error for error in report.schema_errors)
    assert store.get_settings("idx").get("tensorFields") == []


def test_describe_index_rejects_bm25_without_idf():
    from types import SimpleNamespace

    from pipeline.vector_store_qdrant import QdrantStore

    class _FakeEmbedder:
        dense_dim = 1024

    class _FakeClient:
        def get_collections(self):
            return SimpleNamespace(collections=[SimpleNamespace(name="idx")])

        def get_collection(self, name):
            dense = SimpleNamespace(
                size=1024, distance=SimpleNamespace(value="Dot"),
                multivector_config=SimpleNamespace(
                    comparator=SimpleNamespace(value="MaxSim")
                ),
            )
            return SimpleNamespace(
                config=SimpleNamespace(
                    params=SimpleNamespace(
                        vectors={"dense": dense},
                        sparse_vectors={"bm25": SimpleNamespace()},
                    )
                ),
                payload_schema={"doc_id": SimpleNamespace()},
                points_count=1,
            )

    store = QdrantStore(
        url="http://qdrant.test:6333",
        client=_FakeClient(),
        embedder=_FakeEmbedder(),
    )
    report = store.describe_index("idx")
    assert report.has_passage_tensor is False
    assert any("idf" in error.lower() for error in report.schema_errors)


def test_describe_index_accepts_dense_bm25_idf():
    from types import SimpleNamespace

    from pipeline.vector_store_qdrant import QdrantStore

    class _FakeEmbedder:
        dense_dim = 1024

    class _FakeClient:
        def get_collections(self):
            return SimpleNamespace(collections=[SimpleNamespace(name="idx")])

        def get_collection(self, name):
            dense = SimpleNamespace(
                size=1024, distance=SimpleNamespace(value="Dot"),
                multivector_config=SimpleNamespace(
                    comparator=SimpleNamespace(value="MaxSim")
                ),
            )
            bm25 = SimpleNamespace(modifier=SimpleNamespace(value="Idf"))
            return SimpleNamespace(
                config=SimpleNamespace(
                    params=SimpleNamespace(
                        vectors={"dense": dense},
                        sparse_vectors={"bm25": bm25},
                    )
                ),
                payload_schema={"doc_id": SimpleNamespace()},
                points_count=1,
            )

    store = QdrantStore(
        url="http://qdrant.test:6333",
        client=_FakeClient(),
        embedder=_FakeEmbedder(),
    )
    report = store.describe_index("idx")
    assert report.has_passage_tensor is True
    assert "text_for_embedding" in report.tensor_fields
    assert report.schema_errors == ()


def test_resolve_backend_index_maps_seeded_default(monkeypatch):
    monkeypatch.setenv("VECTOR_STORE_BACKEND", "qdrant")
    monkeypatch.setenv("QDRANT_INDEX_NAME", "shadow-qdrant")
    monkeypatch.setenv("MARQO_INDEX_NAME", "documents-index")
    monkeypatch.delenv("QDRANT_INDEX_MAP", raising=False)
    monkeypatch.delenv("QDRANT_INDEX_SUFFIX", raising=False)
    assert resolve_backend_index("documents-index") == "shadow-qdrant"
    assert resolve_backend_index("documents-index", backend="qdrant") == "shadow-qdrant"
    monkeypatch.setenv("VECTOR_STORE_BACKEND", "marqo")
    assert resolve_backend_index("documents-index") == "documents-index"
    assert resolve_backend_index("documents-index", backend="qdrant") == "shadow-qdrant"


def test_resolve_backend_index_map_and_suffix(monkeypatch):
    monkeypatch.setenv("VECTOR_STORE_BACKEND", "qdrant")
    monkeypatch.setenv("QDRANT_INDEX_NAME", "shadow-qdrant")
    monkeypatch.setenv("QDRANT_INDEX_MAP", "t-tenant-a-vet=t-tenant-a-vet-qdrant")
    monkeypatch.delenv("QDRANT_INDEX_SUFFIX", raising=False)
    monkeypatch.delenv("MARQO_INDEX_NAME", raising=False)
    assert resolve_backend_index("t-tenant-a-vet") == "t-tenant-a-vet-qdrant"
    monkeypatch.delenv("QDRANT_INDEX_MAP", raising=False)
    monkeypatch.setenv("QDRANT_INDEX_NAME", "documents-index-qdrant")
    monkeypatch.setenv("MARQO_INDEX_NAME", "documents-index")
    assert resolve_backend_index("t-tenant-a-vet") == "t-tenant-a-vet-qdrant"


def test_scroll_page_honors_numeric_offset():
    """Filter-only search must page by Marqo-style offset, not always return page 0."""
    from types import SimpleNamespace

    from pipeline.vector_store_qdrant import QdrantStore

    all_points = [
        SimpleNamespace(id=i, payload={"record_id": f"r{i}", "text": f"t{i}"})
        for i in range(20)
    ]

    class _FakeClient:
        def scroll(self, **kwargs):
            limit = int(kwargs["limit"])
            offset = kwargs.get("offset")
            start = 0 if offset is None else int(offset)
            batch = all_points[start : start + limit]
            nxt = start + limit if start + limit < len(all_points) else None
            return batch, nxt

    store = QdrantStore(url="http://qdrant.test:6333", client=_FakeClient())
    page0 = store.search("idx", SearchQuery(limit=2, offset=0))["hits"]
    page1 = store.search("idx", SearchQuery(limit=2, offset=1))["hits"]
    page10 = store.search("idx", SearchQuery(limit=2, offset=10))["hits"]
    assert [hit["_id"] for hit in page0] == ["r0", "r1"]
    assert [hit["_id"] for hit in page1] == ["r1", "r2"]
    assert [hit["_id"] for hit in page10] == ["r10", "r11"]
    assert page0 != page1
    assert page0 != page10


def test_describe_index_missing_core_uses_live_payload_schema():
    from types import SimpleNamespace

    from pipeline.vector_store_qdrant import QdrantStore, _PAYLOAD_INDEXES
    from pipeline.vector_store import core_passage_schema_field_names

    class _FakeEmbedder:
        dense_dim = 1024

    class _FakeClient:
        def get_collections(self):
            return SimpleNamespace(collections=[SimpleNamespace(name="idx")])

        def get_collection(self, name):
            dense = SimpleNamespace(
                size=1024, distance=SimpleNamespace(value="Dot"),
                multivector_config=SimpleNamespace(
                    comparator=SimpleNamespace(value="MaxSim")
                ),
            )
            bm25 = SimpleNamespace(modifier=SimpleNamespace(value="Idf"))
            return SimpleNamespace(
                config=SimpleNamespace(
                    params=SimpleNamespace(
                        vectors={"dense": dense},
                        sparse_vectors={"bm25": bm25},
                    )
                ),
                payload_schema={"doc_id": SimpleNamespace()},
                points_count=1,
            )

    store = QdrantStore(
        url="http://qdrant.test:6333",
        client=_FakeClient(),
        embedder=_FakeEmbedder(),
    )
    settings = store.get_settings("idx")
    assert settings["payload_schema_fields"] == ["doc_id"]
    advertised = {entry["name"] for entry in settings["allFields"]}
    # Floor still advertises write keys so project_records does not drop them.
    assert "text" in advertised
    assert "workflow_id" in advertised
    report = store.describe_index("idx")
    expected_payload = {
        name for name, _ in _PAYLOAD_INDEXES
    } & core_passage_schema_field_names()
    assert "workflow_id" in report.missing_core
    assert "doc_id" not in report.missing_core
    assert set(report.missing_core) == expected_payload - {"doc_id"}


def test_set_query_enabled_uses_set_payload():
    from types import SimpleNamespace
    from pipeline.vector_store_qdrant import QdrantStore, record_id_to_point_id

    calls = []

    class _FakeClient:
        def set_payload(self, **kwargs):
            calls.append(kwargs)

        def retrieve(self, **kwargs):
            return [SimpleNamespace(payload={
                "query_enabled": calls[-1]["payload"]["query_enabled"] if calls else True,
            })]

    store = QdrantStore(url="http://qdrant.test:6333", client=_FakeClient())
    store.index_exists = lambda _index: True
    record_id = "a" * 32
    result = store.set_query_enabled("idx", [record_id], False)
    assert result["updated"] == 1
    assert result["succeeded_ids"] == [record_id]
    assert result["failed"] == []
    assert calls[0]["points"] == [record_id_to_point_id(record_id)]
    assert calls[0]["payload"]["query_enabled"] is False


def test_operator_like_values_are_literal_in_qdrant():
    value = "tenant) OR instance:(other AND foo"
    result = compile_filter(Match("instance", value))
    assert result.must[0].match.value == value


def test_cursor_scan_rejects_nonadvancing_cursor():
    from types import SimpleNamespace
    from pipeline.vector_store_qdrant import QdrantStore
    from pipeline.vector_store import VectorStoreError, search_all_hits
    class Client:
        def scroll(self, **kwargs):
            return [SimpleNamespace(id="a", payload={"record_id": "a"})], "same"
    with pytest.raises(VectorStoreError, match="cursor did not advance"):
        search_all_hits(QdrantStore(client=Client()), "idx", None, ["doc_id"])
