import copy

import pytest

from conftest import load

drill = load("feed_drill", "scripts/sre-feed-drill.py")


def snapshot(accepted, trades=0, stale=0, duplicates=0, gaps=0, out_of_order=0, quarantined=0,
             streams=None, open_gaps=()):
    return {
        "totals": {"received": accepted, "accepted": accepted, "trades": trades, "duplicates": duplicates,
                   "outOfOrder": out_of_order, "gaps": gaps, "quarantined": quarantined, "stale": stale},
        "streams": streams if streams is not None else {"s:FAKE": 100, "s:FAKE2": 100},
        "open_gaps": list(open_gaps),
        "blocked_symbols": [],
    }


BEFORE = snapshot(200, trades=50)
LEVEL = {"s:FAKE": 0, "s:FAKE2": 1}


def test_gaps_repaired_and_redeliveries_suppressed_passes():
    # 20 new sequences per stream: 4 gaps opened and repaired, 3 late
    # duplicates rejected, 2 stale ticks.
    after = snapshot(240, trades=60, stale=2, duplicates=3, gaps=4, streams={"s:FAKE": 120, "s:FAKE2": 120})
    result = drill.integrity_checks(BEFORE, after, LEVEL)
    assert result["passed"], result["checks"]
    assert result["sequence_advance"] == 40
    assert result["gaps_opened"] == 4
    assert result["duplicates_suppressed"] == 3


def test_redelivered_tick_behind_head_counts_as_both_and_passes():
    after = snapshot(270, trades=63, stale=36, duplicates=1, out_of_order=1,
                     streams={"s:FAKE": 135, "s:FAKE2": 135})
    result = drill.integrity_checks(BEFORE, after, LEVEL)
    assert result["passed"], result["checks"]
    assert result["redeliveries_behind_head"] == 1


def test_out_of_order_beyond_duplicates_fails():
    after = snapshot(240, duplicates=1, out_of_order=2, streams={"s:FAKE": 120, "s:FAKE2": 120})
    assert not drill.integrity_checks(BEFORE, after, LEVEL)["checks"]["out_of_order_only_redeliveries"]


def test_redelivered_event_accepted_twice_fails():
    after = snapshot(241, trades=61, streams={"s:FAKE": 120, "s:FAKE2": 120})
    result = drill.integrity_checks(BEFORE, after, LEVEL)
    assert not result["checks"]["each_sequence_accepted_once"]
    assert not result["passed"]


def test_open_gap_fails():
    after = snapshot(239, gaps=1, streams={"s:FAKE": 119, "s:FAKE2": 120}, open_gaps=["s:FAKE"])
    result = drill.integrity_checks(BEFORE, after, LEVEL)
    assert not result["checks"]["all_gaps_repaired"]


def test_quarantine_fails():
    after = snapshot(240, quarantined=1, streams={"s:FAKE": 120, "s:FAKE2": 120})
    assert not drill.integrity_checks(BEFORE, after, LEVEL)["checks"]["no_new_quarantine"]


def test_buy_on_stale_tick_fails():
    # 40 accepted, 39 of them stale, yet 2 new trades: at least one stale BUY.
    after = snapshot(240, trades=52, stale=39, streams={"s:FAKE": 120, "s:FAKE2": 120})
    assert not drill.integrity_checks(BEFORE, after, LEVEL)["checks"]["no_buy_on_stale_ticks"]


def test_new_producer_stream_counts_from_its_first_sequence():
    after = snapshot(245, streams={"s:FAKE": 120, "s:FAKE2": 120, "t:FAKE": 5})
    result = drill.integrity_checks(BEFORE, after, LEVEL)
    assert result["passed"], result["checks"]
    assert result["new_streams"] == ["t:FAKE"]


def test_blocked_symbol_fails():
    after = copy.deepcopy(snapshot(240, streams={"s:FAKE": 120, "s:FAKE2": 120}))
    after["blocked_symbols"] = ["FAKE"]
    assert not drill.integrity_checks(BEFORE, after, LEVEL)["checks"]["no_blocked_symbols"]


@pytest.mark.parametrize("behind", [3, -1])
def test_engine_behind_or_ahead_of_journal_fails(behind):
    after = snapshot(240, streams={"s:FAKE": 120, "s:FAKE2": 120})
    result = drill.integrity_checks(BEFORE, after, {"s:FAKE": behind})
    assert not result["checks"]["caught_up_with_journal"]


def test_behind_journal_counts_only_streams_the_producer_writes():
    after = snapshot(240, streams={"old:FAKE": 7, "s:FAKE": 120})
    assert drill.behind_journal(after, {"s:FAKE": 121, "s:FAKE2": 3}) == {"s:FAKE": 1, "s:FAKE2": 3}


def test_drill_refuses_without_acknowledgement(monkeypatch):
    monkeypatch.delenv("SRE_DRILL_ACK", raising=False)
    assert drill.main([]) == 2


@pytest.mark.parametrize("fault,scenario", [("blackout", "feed-blackout"), ("loss", "feed-loss"),
                                            ("repair", "repair-outage"), ("producer-crash", "producer-crash"),
                                            ("strategy-crash", "strategy-crash")])
def test_fault_option_selects_failure_suite_scenario(fault, scenario):
    assert drill.FAULTS[fault] == scenario
