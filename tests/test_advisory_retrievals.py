"""Advisory retrieval telemetry: POST /advisory/retrievals feeds the per-POP_ID stats."""

import os
from unittest.mock import patch

import pytest

TEST_KEY = "0123456789abcdef0123456789abcdef"
H = {"x-api-key": TEST_KEY}
ICAR = "ICAR–Directorate of Knowledge Management in Agriculture (DKMA)"


@pytest.fixture
def client(db_connection, monkeypatch):
    from fastapi.testclient import TestClient
    from pipeline import api

    monkeypatch.setattr(api.limiter, "enabled", False)
    with patch.dict(os.environ, {"WEBHOOK_API_KEY": TEST_KEY, "AUTH_DISABLED": "true"}):
        yield TestClient(api.app)


@pytest.fixture
def doc_id(db_connection):
    db_connection.upsert_webhook_records("webhook", [{
        "contentID": 987, "title": "Sorghum- Harvesting Management", "instituteName": ICAR,
        "status": "Published", "isPublished": 1, "popList": [{"popID": 819, "status": "Published"}],
    }])
    with db_connection.get_connection() as conn:
        return conn.execute("SELECT id FROM webhook_records").fetchone()["id"]


def _ask(client, question_id, question, *hits):
    return client.post("/advisory/retrievals", headers=H, json={
        "question_id": question_id, "question": question, "hits": list(hits),
    })


@pytest.mark.api
@pytest.mark.unit
class TestAdvisoryRetrievals:
    def test_requires_webhook_key(self, client):
        r = client.post("/advisory/retrievals", json={"question": "q", "hits": []})
        assert r.status_code == 401

    def test_counts_per_pop_and_provider(self, client, doc_id):
        a = {"doc_id": doc_id, "chunk_id": "c-full", "pop_id": 819, "score": 0.9}
        b = {"doc_id": doc_id, "chunk_id": "c-symptoms", "pop_id": 819, "score": 0.7}
        pdf = {"doc_id": "pdf-doc", "chunk_id": "c-pdf", "pop_id": None}

        assert _ask(client, "q1", "when to harvest sorghum", a, pdf).json() == {"success": True, "stored": 1}
        _ask(client, "q2", "sorghum grain hard", a, b)

        stats = client.get("/advisory/pop-stats").json()
        assert stats["total"] == 1
        assert stats["items"] == [{
            "pop_id": "819",
            "provider_id": ICAR,
            "title": "Sorghum- Harvesting Management",
            "questions": 2,
            "times_called": 3,
            "chunks_answered": 2,
            "last_called_at": stats["items"][0]["last_called_at"],
        }]
        assert client.get("/advisory/pop-stats", params={"provider_id": "other"}).json()["total"] == 0

        questions = client.get("/advisory/pop-stats/819/questions").json()["items"]
        assert sorted((q["question_id"], q["chunk_id"]) for q in questions) == [
            ("q1", "c-full"), ("q2", "c-full"), ("q2", "c-symptoms"),
        ]

    def test_question_id_is_generated_when_absent(self, client, doc_id):
        hit = {"doc_id": doc_id, "chunk_id": "c", "pop_id": "819"}
        client.post("/advisory/retrievals", headers=H, json={"question": "a", "hits": [hit]})
        client.post("/advisory/retrievals", headers=H, json={"question": "b", "hits": [hit]})
        assert client.get("/advisory/pop-stats").json()["items"][0]["questions"] == 2
