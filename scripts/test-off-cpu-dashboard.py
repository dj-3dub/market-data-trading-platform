#!/usr/bin/env python3
"""Generate promtool test cases from the provisioned off-CPU dashboard."""

import json
from pathlib import Path


DASHBOARD = (
    Path(__file__).resolve().parents[1]
    / "monitoring/grafana/dashboards/off-cpu-dashboard.json"
)
METRIC = "wacker_watch_off_cpu_duration_ns"
BUCKETS = ("1e+06", "1e+07", "5e+07", "+Inf")


def main():
    dashboard = json.loads(DASHBOARD.read_text())
    panels = {panel["id"]: panel for panel in dashboard["panels"]}
    # Cumulative bucket rates in events per second. The second thread makes
    # accidental aggregation across all threads visible in the selected panels.
    threads = {"md-producer": (2, 5, 10, 17), "other": (1, 9, 11, 12)}
    input_series = []
    for thread, rates in threads.items():
        for bucket, rate in zip(BUCKETS, rates, strict=True):
            input_series.append({
                "series": f'{METRIC}_bucket{{process_name="{thread}",le="{bucket}"}}',
                "values": f"600+{60 * rate}x5",
            })
        input_series.append({
            "series": f'{METRIC}_count{{process_name="{thread}"}}',
            "values": f"600+{60 * rates[-1]}x5",
        })

    cases = []

    def add_case(target, samples):
        cases.append({
            "expr": target["expr"].replace("$process", "md-producer"),
            "eval_time": "5m",
            "exp_samples": samples,
        })

    for panel_id, expected in ((2, 29), (3, 0), (4, 3), (5, 7)):
        target, = panels[panel_id]["targets"]
        add_case(target, [{"labels": "{}", "value": expected}])
    for target, expected in zip(panels[6]["targets"], (2, 3, 5, 7), strict=True):
        add_case(target, [{"labels": "{}", "value": expected}])

    target, = panels[7]["targets"]
    add_case(target, [
        {"labels": '{process_name="other"}', "value": 8},
        {"labels": '{process_name="md-producer"}', "value": 3},
    ])
    target, = panels[8]["targets"]
    add_case(target, [
        {"labels": f'{{le="{bucket}"}}', "value": rate}
        for bucket, rate in zip(BUCKETS, threads["md-producer"], strict=True)
    ])

    print(json.dumps({
        "evaluation_interval": "1m",
        "tests": [{"interval": "1m", "input_series": input_series, "promql_expr_test": cases}],
    }))


if __name__ == "__main__":
    main()
