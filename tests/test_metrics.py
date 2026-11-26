import pytest
from helpers.metrics import metrics

def test_metrics_increment():
    metrics.counters.clear()
    metrics.increment("test_counter")
    assert metrics.counters["test_counter"] == 1
    metrics.increment("test_counter", 5)
    assert metrics.counters["test_counter"] == 6

def test_metrics_set_gauge():
    metrics.gauges.clear()
    metrics.set_gauge("test_gauge", 10.5)
    assert metrics.gauges["test_gauge"] == 10.5
    metrics.set_gauge("test_gauge", 42.0)
    assert metrics.gauges["test_gauge"] == 42.0

def test_metrics_get_all_and_summary():
    metrics.counters.clear()
    metrics.gauges.clear()
    metrics.increment("test_c", 2)
    metrics.set_gauge("test_g", 3.14)
    
    data = metrics.get_all()
    assert data["counters"]["test_c"] == 2
    assert data["gauges"]["test_g"] == 3.14
    
    summary = metrics.get_summary()
    assert "test_c: 2" in summary
    assert "test_g: 3.14" in summary


def test_metrics_http_endpoint_prometheus_format():
    """Verify /metrics HTTP endpoint serves valid newline-delimited Prometheus lines."""
    import threading
    import urllib.error
    import urllib.request
    from http.server import HTTPServer
    from helpers.metrics import MetricsHandler

    metrics.counters.clear()
    metrics.gauges.clear()
    metrics.increment("downloads_total", 3)
    metrics.set_gauge("active_downloads", 1)

    server = HTTPServer(("127.0.0.1", 0), MetricsHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=2) as resp:
            assert resp.status == 200
            body = resp.read().decode("utf-8")

        assert "\\n" not in body
        assert "# TYPE tubetapper_downloads_total counter\ntubetapper_downloads_total 3\n" in body
        assert "# TYPE tubetapper_active_downloads gauge\ntubetapper_active_downloads 1\n" in body

        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/unknown", timeout=2)
        assert exc_info.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
