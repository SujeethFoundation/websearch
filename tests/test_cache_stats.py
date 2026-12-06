"""Tests for the process information on /health."""
import json
import os
import time

import azure.functions as func

import function_app as fa


def _health():
    return json.loads(fa.health._function._func(func.HttpRequest("GET", "/api/health", headers={}, body=b"")).get_body())


def test_health_reports_the_process_and_the_result_cache():
    body = _health()
    assert body["status"] == "healthy"
    proc = body["process"]
    assert proc["pid"] == os.getpid() and proc["instance"] and proc["uptime_seconds"] >= 0
    assert proc["started_at"].endswith("+00:00")
    cache = body["query_cache"]
    assert {"enabled", "seconds", "max_entries", "entries", "hits", "misses", "hit_rate"} <= set(cache)
    assert "compute_units_saved" not in cache and "blob_cache" not in body


def test_uptime_grows_and_started_at_is_stable():
    first = fa.process_info()
    time.sleep(1.1)
    second = fa.process_info()
    assert second["uptime_seconds"] >= first["uptime_seconds"] + 1
    assert second["started_at"] == first["started_at"] and second["pid"] == first["pid"]


def test_instance_name_prefers_the_azure_instance_id(monkeypatch):
    monkeypatch.setenv("WEBSITE_INSTANCE_ID", "abc123")
    assert fa.process_info()["instance"] == "abc123"
    monkeypatch.delenv("WEBSITE_INSTANCE_ID")
    assert fa.process_info()["instance"]  # falls back to the host name


def test_health_lists_what_the_index_holds():
    import numpy as np
    from types import SimpleNamespace

    index = SimpleNamespace(n=5, pages={"a": 1, "b": 2, "c": 3}, skipped=0, memory_bytes=lambda: 0,
                            rvec=None, rows_without_vectors=0,
                            concepts=[("career",), ("career", "resume"), (), ("resume",), ()],
                            domain_names=["sujeeth.org", "www.themuse.com"],
                            domain_codes=np.array([0, 0, 0, 1, 1], dtype=np.int32),
                            page_codes=np.array([0, 0, 1, 2, 2], dtype=np.int32))
    local = fa.searcher.local
    saved = local._index, local._contents, local._loaded_at
    local._loaded_at = time.monotonic()
    try:
        local._index, local._contents = None, None
        assert fa._index_contents() is None            # not loaded: nothing to show, nothing is loaded for it
        local._index = index
        out = fa._index_contents()
        assert out["chunks"] == 5 and out["pages"] == 3 and out["untagged_chunks"] == 2 and out["tag_count"] == 2
        assert out["tags"] == [{"tag": "career", "chunks": 2}, {"tag": "resume", "chunks": 2}]
        assert out["domains"] == [{"domain": "sujeeth.org", "chunks": 3, "pages": 2},
                                  {"domain": "www.themuse.com", "chunks": 2, "pages": 1}]
        assert fa._index_contents() is out             # cached until the index is replaced
        assert _health()["index_contents"]["chunks"] == 5
        page = fa.health_index._function._func(func.HttpRequest("GET", "/api/health/index", headers={}, body=b"")).get_body().decode()
        assert "www.themuse.com" in page and "<table>" in page
        local._index = SimpleNamespace(**{**index.__dict__, "n": 6})
        assert fa._index_contents()["chunks"] == 6
    finally:
        local._index, local._contents, local._loaded_at = saved
