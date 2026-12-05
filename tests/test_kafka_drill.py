import copy

import pytest

from conftest import load

drill = load("kafka_drill", "scripts/sre-kafka-drill.py")


def snapshot(accepted, trades=0, stale=0, duplicates=0, gaps=0, out_of_order=0, streams=None):
    return {
        "totals": {"accepted": accepted, "trades": trades, "duplicates": duplicates,
                   "outOfOrder": out_of_order, "gaps": gaps, "quarantined": 0, "stale": stale},
        "offsets": {},
        "streams": streams if streams is not None else {"s:FAKE": 100, "s:FAKE2": 100},
        "blocked_symbols": [],
    }


BEFORE = snapshot(200, trades=50)


def test_clean_recovery_with_suppressed_redeliveries_passes():
    # 20 new sequences per stream, 3 redelivered duplicates rejected, 2 stale.
    after = snapshot(240, trades=60, stale=2, duplicates=3, streams={"s:FAKE": 120, "s:FAKE2": 120})
    result = drill.integrity_checks(BEFORE, after)
    assert result["passed"], result["checks"]
    assert result["sequence_advance"] == 40
    assert result["duplicates_suppressed"] == 3


def test_redelivered_tick_behind_head_counts_as_both_and_passes():
    # Live broker-crash drill 2026-11-29: one redelivered old tick raised
    # both duplicates and outOfOrder by one.
    after = snapshot(270, trades=63, stale=36, duplicates=1, out_of_order=1,
                     streams={"s:FAKE": 135, "s:FAKE2": 135})
    result = drill.integrity_checks(BEFORE, after)
    assert result["passed"], result["checks"]
    assert result["redeliveries_behind_head"] == 1


def test_out_of_order_beyond_duplicates_fails():
    after = snapshot(240, duplicates=1, out_of_order=2, streams={"s:FAKE": 120, "s:FAKE2": 120})
    assert not drill.integrity_checks(BEFORE, after)["checks"]["out_of_order_only_redeliveries"]


def test_redelivered_event_accepted_twice_fails():
    after = snapshot(241, trades=61, streams={"s:FAKE": 120, "s:FAKE2": 120})
    result = drill.integrity_checks(BEFORE, after)
    assert not result["checks"]["each_sequence_accepted_once"]
    assert not result["passed"]


def test_gap_fails():
    after = snapshot(239, gaps=1, streams={"s:FAKE": 120, "s:FAKE2": 120})
    result = drill.integrity_checks(BEFORE, after)
    assert not result["checks"]["no_new_gaps"]
    assert not result["checks"]["each_sequence_accepted_once"]


def test_buy_on_stale_tick_fails():
    # 40 accepted, 39 of them stale, yet 2 new trades: at least one stale BUY.
    after = snapshot(240, trades=52, stale=39, streams={"s:FAKE": 120, "s:FAKE2": 120})
    assert not drill.integrity_checks(BEFORE, after)["checks"]["no_buy_on_stale_ticks"]


def test_new_producer_stream_counts_from_its_first_sequence():
    after = snapshot(245, streams={"s:FAKE": 120, "s:FAKE2": 120, "t:FAKE": 5})
    result = drill.integrity_checks(BEFORE, after)
    assert result["passed"], result["checks"]
    assert result["new_streams"] == ["t:FAKE"]


def test_blocked_symbol_fails():
    after = copy.deepcopy(snapshot(240, streams={"s:FAKE": 120, "s:FAKE2": 120}))
    after["blocked_symbols"] = ["FAKE"]
    assert not drill.integrity_checks(BEFORE, after)["checks"]["no_blocked_symbols"]


def test_drill_refuses_without_acknowledgement(monkeypatch):
    monkeypatch.delenv("SRE_DRILL_ACK", raising=False)
    assert drill.main([]) == 2


@pytest.mark.parametrize("fault,scenario", [("crash", "broker-crash"), ("pause", "broker")])
def test_fault_option_selects_failure_suite_scenario(fault, scenario):
    assert drill.FAULTS[fault] == scenario


def test_partition_fault_maps_to_broker_partition_scenario():
    assert drill.FAULTS["partition"] == "broker-partition"


def test_dns_fault_maps_to_broker_dns_scenario():
    assert drill.FAULTS["dns"] == "broker-dns"
