"""Ensure isolated experiments report and clean up only their own resources."""
import importlib.util
import json
from pathlib import Path
import sys
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
spec = importlib.util.spec_from_file_location('correctness_suite', ROOT / 'scripts/correctness-suite.py')
suite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suite)
ROWS = len((ROOT / 'fixtures/replay-v1.jsonl').read_text().splitlines())


def fake_engine(monkeypatch, boundary, fail=False, lose_row=None):
    """Simulate the experiment container: each sent datagram is committed,
    except `lose_row`, whose first delivery is lost to a restart."""
    calls, reports = [], []
    token = 'a' * 12
    expected = json.loads((ROOT / 'fixtures/replay-v1.expected.json').read_text())
    engine = {'received': 0, 'restarts': 0, 'lost': False}

    def command(args, input=None):
        calls.append(args)
        if 'exec' in args and 'market-data' in args:
            if fail:
                raise RuntimeError('send failed')
            if engine['received'] == lose_row and not engine['lost']:
                engine['lost'] = True       # crash before the checkpoint
                engine['restarts'] += 1
            else:
                engine['received'] += 1
                if boundary == 'after' and engine['received'] == 3:
                    engine['restarts'] += 1  # crash right after row 2's checkpoint
            return ''
        if 'curl' in args:
            body = dict(expected, Received=engine['received'])
            return json.dumps({key[:1].lower() + key[1:]: value for key, value in body.items()})
        if 'inspect' in args:
            return str(engine['restarts'])
        return ''
    monkeypatch.setattr(sys, 'argv', ['correctness-suite.py', '--boundary', boundary])
    monkeypatch.setattr(suite, 'command', command)
    monkeypatch.setattr(suite.time, 'sleep', lambda seconds: None)
    monkeypatch.setattr(suite, 'new_report', lambda *args: {'run_id': token, 'passed': False, 'parameters': {}})
    monkeypatch.setattr(suite, 'compose_workload', lambda *args: {})
    monkeypatch.setattr(suite, 'save_report', lambda root, report, name: reports.append((report.copy(), name)))
    return calls, reports, token


@pytest.mark.parametrize('fail', [False, True])
def test_cleanup_and_report_after_success_or_failure(monkeypatch, fail):
    calls, reports, token = fake_engine(monkeypatch, 'after', fail=fail)
    if fail:
        with pytest.raises(RuntimeError, match='send failed'):
            suite.main()
    else:
        suite.main()
    assert reports[0][1] == 'correctness-after'
    assert reports[0][0]['passed'] is (not fail)
    assert ['docker', 'rm', '-f', 'correctness-' + token] in calls
    assert ['docker', 'volume', 'rm', 'correctness-' + token] in calls
    assert not any('down' in args or 'prune' in args for args in calls)
    run = next(args for args in calls if 'run' in args)
    assert 'FEED_RETRANSMIT_URL=' in run  # repair disabled: the harness is the only sender


def test_lost_delivery_before_checkpoint_is_resent_once(monkeypatch):
    calls, reports, _ = fake_engine(monkeypatch, 'before', lose_row=2)
    suite.main()
    report = reports[0][0]
    assert report['passed'] and report['resent_datagrams'] == 1
    assert sum('market-data' in args for args in calls) == ROWS + 1


def test_after_boundary_must_not_resend(monkeypatch):
    calls, reports, _ = fake_engine(monkeypatch, 'after', lose_row=2)
    with pytest.raises(AssertionError, match='no resend'):
        suite.main()
    assert reports[0][0]['passed'] is False
