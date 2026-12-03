"""Tests for ICAR advisory POP usage: POST /usage/advisory and GET /usage/advisory/pops."""

import os
from unittest.mock import patch

import pytest

KEY = "fedcba9876543210fedcba9876543210"
AUTH = {"x-api-key": KEY}


def ref(pop_id, chunk_id, provider_id="icar"):
    return {"pop_id": pop_id, "chunk_id": chunk_id, "provider_id": provider_id}


# Question q1: KP returns POP 819 (two sections) and 820, a re-search returns 819 again, the answer uses 819.
# Question q2: KP returns 819 and a PDF advisory passage (no pop_id); nothing is used.
EVENTS = [
    {"event_id": "e1", "question_id": "q1", "search_no": 0,
     "returned": [ref(819, "c819-overview"), ref(819, "c819-symptoms"), ref(820, "c820-full")]},
    {"event_id": "e1", "question_id": "q1", "search_no": 1, "returned": [ref(819, "c819-overview")]},
    {"event_id": "e1", "question_id": "q1", "used": [ref(819, "c819-overview")]},
    {"event_id": "e2", "question_id": "q2",
     "returned": [ref(819, "c819-overview"), {"chunk_id": "pdf-1", "provider_id": "icar"}]},
]


@pytest.fixture
def client(db_connection):
    from fastapi.testclient import TestClient
    from pipeline import api

    with patch.dict(os.environ, {"ADVISORY_USAGE_API_KEY": KEY}):
        yield TestClient(api.app)


def _pops(client, **params):
    response = client.get("/usage/advisory/pops", params=params, headers=AUTH)
    assert response.status_code == 200, response.text
    return {(r["provider_id"], r["pop_id"]): r for r in response.json()["rows"]}


@pytest.mark.api
@pytest.mark.unit
class TestAuth:
    @pytest.mark.parametrize("method,path", [("post", "/usage/advisory"), ("get", "/usage/advisory/pops")])
    def test_missing_or_wrong_key_is_401(self, client, method, path):
        kwargs = {"json": []} if method == "post" else {}
        assert getattr(client, method)(path, **kwargs).status_code == 401
        assert getattr(client, method)(path, headers={"x-api-key": "nope"}, **kwargs).status_code == 401

    def test_the_webhook_key_does_not_open_usage(self, client):
        with patch.dict(os.environ, {"WEBHOOK_API_KEY": "webhook-key"}):
            r = client.get("/usage/advisory/pops", headers={"x-api-key": "webhook-key"})
        assert r.status_code == 401

    def test_unconfigured_key_is_503(self, db_connection):
        from fastapi.testclient import TestClient
        from pipeline import api

        with patch.dict(os.environ, {"ADVISORY_USAGE_API_KEY": ""}):
            r = TestClient(api.app).get("/usage/advisory/pops", headers=AUTH)
        assert r.status_code == 503 and "ADVISORY_USAGE_API_KEY" in r.json()["detail"]


@pytest.mark.api
@pytest.mark.unit
class TestPopUsage:
    def test_counts_per_pop(self, client):
        assert client.post("/usage/advisory", json=EVENTS, headers=AUTH).json() == {"success": True, "rows": 6}
        pops = _pops(client)
        assert pops[("icar", "819")] == {
            "provider_id": "icar", "pop_id": "819", "questions_asked": 2, "answered": 1, "times_called": 3,
        }
        assert pops[("icar", "820")] == {
            "provider_id": "icar", "pop_id": "820", "questions_asked": 1, "answered": 0, "times_called": 1,
        }
        assert len(pops) == 2  # the passage without a pop_id is not counted
        assert list(pops)[0] == ("icar", "819")  # most called first

    def test_a_retried_post_adds_nothing(self, client):
        client.post("/usage/advisory", json=EVENTS, headers=AUTH)
        assert client.post("/usage/advisory", json=EVENTS, headers=AUTH).json()["rows"] == 0
        assert _pops(client)[("icar", "819")]["times_called"] == 3

    def test_provider_is_its_own_row_and_a_filter(self, client):
        other = [{"event_id": "e3", "question_id": "q3", "returned": [ref(819, "x", provider_id="mh")]}]
        client.post("/usage/advisory", json=EVENTS + other, headers=AUTH)
        assert _pops(client)[("mh", "819")]["times_called"] == 1
        assert list(_pops(client, provider_id="mh")) == [("mh", "819")]

    def test_date_range(self, client):
        client.post("/usage/advisory", json=EVENTS, headers=AUTH)
        assert _pops(client, since="2000-01-01", until="9999-01-01")
        assert _pops(client, since="9999-01-01") == {}

    def test_csv(self, client):
        client.post("/usage/advisory", json=EVENTS, headers=AUTH)
        r = client.get("/usage/advisory/pops", params={"format": "csv"}, headers=AUTH)
        assert r.headers["content-type"].startswith("text/csv")
        lines = r.text.strip().splitlines()
        assert lines[0] == "provider_id,pop_id,questions_asked,answered,times_called"
        assert lines[1] == "icar,819,2,1,3"

    def test_bad_events_are_rejected(self, client):
        assert client.post("/usage/advisory", json=[{"question_id": "q"}], headers=AUTH).status_code == 422
        too_many = [{"event_id": f"e{i}", "question_id": "q"} for i in range(501)]
        assert client.post("/usage/advisory", json=too_many, headers=AUTH).status_code == 413
