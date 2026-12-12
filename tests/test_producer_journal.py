import json
import sqlite3

import pytest
from journal import Journal, JournalReader


def test_append_commits_tick_before_it_is_sent_and_survives_restart(tmp_path):
    path = tmp_path / "producer.sqlite"
    journal = Journal(path, ["FAKE", "FAKE2"])
    first = journal.append("FAKE", 1000, .2)
    journal.close()  # process dies before (or after) the datagram leaves
    journal = Journal(path, ["FAKE", "FAKE2"])
    following = journal.append("FAKE", 2001, .2)
    assert following["sequence"] == 2
    assert following["stream_id"] == first["stream_id"]
    reader = JournalReader(path)
    assert reader.range("FAKE", 1, 2) == [first, following]
    assert reader.head() == {"FAKE": 2, "FAKE2": 0}
    reader.close()
    journal.close()


def test_symbols_sequence_independently(tmp_path):
    journal = Journal(tmp_path / "producer.sqlite", ["FAKE", "FAKE2"])
    journal.append("FAKE", 1000, .1)
    second = journal.append("FAKE2", 1001, .2)
    assert second["sequence"] == 1
    assert second["event_id"] == f'{second["stream_id"]}:FAKE2:1'
    journal.close()


def test_prune_keeps_the_retransmission_window(tmp_path):
    path = tmp_path / "producer.sqlite"
    journal = Journal(path, ["FAKE", "FAKE2"])
    for _ in range(10):
        journal.append("FAKE", 1000, 0)
    journal.append("FAKE2", 1000, 0)
    journal.prune(3)
    reader = JournalReader(path)
    assert [tick["sequence"] for tick in reader.range("FAKE", 1, 10)] == [8, 9, 10]
    assert [tick["sequence"] for tick in reader.range("FAKE2", 1, 1)] == [1]
    reader.close()
    journal.close()


def test_kafka_era_outbox_is_refused(tmp_path):
    path = tmp_path / "producer.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE pending (singleton INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
    with pytest.raises(ValueError, match="Kafka-era"):
        Journal(path, ["FAKE"])


def test_fixture_matches_versioned_schema():
    from conftest import ROOT
    import jsonschema
    schema = json.loads((ROOT / "contracts/tick-v1.schema.json").read_text())
    for line in (ROOT / "fixtures/replay-v1.jsonl").read_text().splitlines():
        row = json.loads(line)
        try:
            tick = json.loads(row["payload"])
        except ValueError:
            continue
        if tick is not None:
            jsonschema.validate(tick, schema)


def test_datagram_matches_feed_contract(market):
    from conftest import ROOT
    import jsonschema
    from referencing import Registry, Resource
    from otel_tracing import encode_datagram
    contracts = ROOT / "contracts"
    registry = Registry().with_resources(
        (path.name, Resource.from_contents(json.loads(path.read_text())))
        for path in contracts.glob("*.schema.json"))
    schema = json.loads((contracts / "feed-v1.schema.json").read_text())
    tick = {"schema_version": 1, "stream_id": "0" * 31 + "1", "event_id": "0" * 31 + "1:FAKE:1",
            "sequence": 1, "symbol": "FAKE", "price": 100.0, "source": "market-data-python", "timestamp": 999.5}
    traced = {"traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01", "baggage": "dropped"}
    for carrier in (None, traced):
        datagram = json.loads(encode_datagram(tick, carrier))
        jsonschema.validate(datagram, schema, registry=registry)
        assert datagram["tick"] == tick
        assert "baggage" not in datagram
