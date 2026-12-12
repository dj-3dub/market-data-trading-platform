from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient


@pytest.mark.parametrize("path", ["/price", "/strategy"])
@pytest.mark.parametrize("fault", ["timeout", "invalid-json", "unavailable"])
def test_gateway_dependency_failures(gateway, monkeypatch, path, fault):
    def upstream(request):
        if fault == "timeout":
            raise httpx.ReadTimeout("injected", request=request)
        if fault == "invalid-json":
            return httpx.Response(200, text="not json")
        return httpx.Response(503, json={"error": "unavailable"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(gateway.httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(upstream), **kwargs))
    metric = gateway.REQUEST_COUNT.labels(endpoint=path, method="GET", status="503")
    before = metric._value.get()
    response = TestClient(gateway.app).get(path)
    assert response.status_code == 503
    assert metric._value.get() == before + 1


class FailingSocket:
    def __init__(self, close_fails):
        self.close_fails = close_fails
        self.closed = 0

    def sendto(self, payload, destination):
        raise OSError("network unreachable")

    def close(self):
        self.closed += 1
        if self.close_fails:
            raise OSError("cleanup failed")


@pytest.mark.parametrize("close_fails", [False, True])
def test_failed_send_is_not_published_but_stays_retransmittable(market, monkeypatch, close_fails, tmp_path):
    from journal import Journal
    monkeypatch.setattr(market, "open_journal", lambda: Journal(tmp_path / "producer.sqlite", market.symbols))
    monkeypatch.setattr(market, "journal_path", lambda: str(tmp_path / "producer.sqlite"))
    sock = FailingSocket(close_fails)
    monkeypatch.setattr(market, "open_feed_socket", lambda: sock)
    monkeypatch.setattr(market, "latest", {})
    monkeypatch.setattr(market, "last_published", {})
    stop = MagicMock()
    stop.is_set.side_effect = [False, True]
    monkeypatch.setattr(market, "stop", stop)
    market.publish_loop()
    assert market.latest == {}
    assert market.last_published == {}
    assert market.ready().status_code == 503
    assert sock.closed == 1
    # The tick was journaled before the send, so a receiver can repair the gap.
    client = TestClient(market.app)
    repaired = client.get("/retransmit", params={"symbol": market.symbols[0], "from": 1, "to": 1})
    assert repaired.status_code == 200
    assert repaired.json()["ticks"][0]["sequence"] == 1


def test_retransmit_fails_closed(market, monkeypatch, tmp_path):
    from journal import Journal
    path = tmp_path / "producer.sqlite"
    monkeypatch.setattr(market, "journal_path", lambda: str(path))
    client = TestClient(market.app)
    symbol = market.symbols[0]
    assert client.get("/retransmit", params={"symbol": symbol, "from": 1, "to": 1}).status_code == 503
    journal = Journal(path, market.symbols)
    for _ in range(3):
        journal.append(symbol, 1000, 0)
    stream_id = journal.stream_id
    journal.prune(1)  # only sequence 3 remains in the window
    journal.close()

    def get(**params):
        return client.get("/retransmit", params={"symbol": symbol, **params})

    assert get(**{"from": 3, "to": 3, "stream_id": stream_id}).status_code == 200
    assert get(**{"from": 2, "to": 3}).status_code == 410          # partly pruned: never a partial repair
    assert get(**{"from": 3, "to": 4}).status_code == 416          # beyond the head
    assert get(**{"from": 3, "to": 3, "stream_id": "f" * 32}).status_code == 409
    assert get(**{"from": 3, "to": 2}).status_code == 400
    assert get(**{"from": 1, "to": 1 + market.RETRANSMIT_MAX_TICKS}).status_code == 400
    assert client.get("/retransmit", params={"symbol": "OTHER", "from": 1, "to": 1}).status_code == 404
    feed = client.get("/feed").json()
    assert feed["stream_id"] == stream_id and feed["head"][symbol] == 3
    assert (feed["group"], feed["port"]) == (market.FEED_GROUP, market.FEED_PORT)


def test_multicast_send_reaches_a_group_member(market, monkeypatch):
    """Loopback multicast: the real socket options deliver a feed-v1 datagram."""
    import json
    import socket
    group, port = "239.192.10.250", 31250
    receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    receiver.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    receiver.bind((group, port))
    try:
        receiver.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                            socket.inet_aton(group) + socket.inet_aton("127.0.0.1"))
    except OSError as error:
        receiver.close()
        pytest.skip(f"multicast unavailable on this host: {error}")
    receiver.settimeout(2)
    monkeypatch.setattr(market, "FEED_INTERFACE", "127.0.0.1")
    sender = market.open_feed_socket()
    try:
        tick = {"symbol": "FAKE", "sequence": 1}
        market.send_tick_with_trace(sender, (group, port), tick)
        datagram = json.loads(receiver.recv(65536))
    finally:
        sender.close()
        receiver.close()
    assert datagram["feed_version"] == 1 and datagram["tick"] == tick
    assert datagram["sent_at_ns"] > 0


def test_market_symbol_and_staleness(market, monkeypatch):
    assert market.get_price_tick("OTHER").status_code == 404
    monkeypatch.setattr(market, "latest", {"FAKE": {"symbol": "FAKE", "timestamp": 1}})
    monkeypatch.setattr(market, "last_published", {})
    assert market.ready().status_code == 503


def _histogram_count(histogram):
    return next(
        sample.value
        for sample in histogram.collect()[0].samples
        if sample.name.endswith("_count")
    )


@pytest.mark.parametrize("stopping", [False, True])
def test_wait_overshoot_ignores_shutdown_wakeup(market, monkeypatch, stopping, tmp_path):
    from journal import Journal
    monkeypatch.setattr(market, "open_journal", lambda: Journal(tmp_path / "producer.sqlite", market.symbols))
    monkeypatch.setattr(market, "open_feed_socket", lambda: MagicMock())
    monkeypatch.setattr(market, "latest", {})
    monkeypatch.setattr(market, "last_published", {})
    stop = MagicMock()
    stop.is_set.side_effect = [False, True]
    stop.wait.return_value = stopping
    monkeypatch.setattr(market, "stop", stop)
    waits = _histogram_count(market.producer_wait_latency)
    overshoots = _histogram_count(market.producer_wait_overshoot)
    market.publish_loop()
    assert _histogram_count(market.producer_wait_latency) == waits + 1
    assert _histogram_count(market.producer_wait_overshoot) == overshoots + (0 if stopping else 1)
    assert "FAKE" in market.latest


def test_producer_thread_gets_kernel_name(market):
    import sys
    import threading
    from pathlib import Path

    result = {}

    def probe():
        result["named"] = market.name_current_thread(market.PRODUCER_THREAD_NAME)
        if sys.platform.startswith("linux"):
            result["comm"] = Path(f"/proc/self/task/{threading.get_native_id()}/comm").read_text().strip()

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join()
    if sys.platform.startswith("linux"):
        assert result == {"named": True, "comm": "md-producer"}
