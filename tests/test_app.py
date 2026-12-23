"""Basic smoke tests for the weather app. Run from the repo root: python -m pytest -q tests"""
import os

# no metrics server and no real API key in tests (read when app.py is imported)
os.environ["METRICS_PORT"] = ""
os.environ.setdefault("API_WEATHER", "test-key")

import app as weather  # pylint: disable=wrong-import-position

client = weather.app.test_client()


def test_healthz():
    """health endpoint returns ok"""
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json == {"status": "ok"}


def test_home_page():
    """home page renders"""
    response = client.get("/")
    assert response.status_code == 200
    assert b"Weather Forecast" in response.data


def test_suggest_returns_at_most_10_cities():
    """suggest caps results at 10"""
    response = client.get("/api/suggest?q=lon")
    assert response.status_code == 200
    results = response.json["results"]
    assert 0 < len(results) <= 10
    assert any(r["label"].startswith("London") for r in results)


def test_unknown_page_is_404():
    """unknown path returns 404"""
    assert client.get("/no-such-page").status_code == 404
