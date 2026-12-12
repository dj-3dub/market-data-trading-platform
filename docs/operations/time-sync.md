# Time sync and one-way latency

The multicast feed is timed from both ends. Market data stamps each datagram
with `sent_at_ns`, its `CLOCK_REALTIME` just before `sendto()`. The strategy
engine asks the kernel for the receive time of the same datagram
(`SO_TIMESTAMPNS`, also `CLOCK_REALTIME`) and records the difference as
`strategy_feed_one_way_latency_seconds`.

When sender and receiver share a host, as in the Compose lab, both stamps come
from the same clock and the difference is the real path latency. Across hosts
it is not:

```text
measured one-way = true one-way + (receiver clock offset - sender clock offset)
```

A one-way number is only as good as the synchronization between the two
clocks. chrony or PTP keeps that error small, and the platform exports how
small the kernel thinks it is, so a latency figure can be read against its
own error bar.

## Which measurements depend on synchronized clocks

| Measurement | Clocks compared | Needs sync across hosts |
|---|---|---|
| `strategy_feed_one_way_latency_seconds` | sender realtime vs receiver kernel realtime | **Yes**: error equals the clock offset |
| `strategy_tick_latency_seconds` (generation to processed) | producer realtime vs engine realtime | **Yes** |
| Freshness: `/ready`, `StaleStrategyData`, `STALE` signal | producer timestamp vs engine realtime, 10 s window, -2 s tolerance | Yes, to within a second or so |
| `strategy_feed_rx_dispatch_seconds` (kernel to userspace) | one host's realtime | No |
| `strategy_feed_gap_repair_seconds` | engine monotonic clock | No |
| Producer stage histograms (`market_data_*_seconds`) | producer monotonic clock | No |

A clock *step* matters even on one host. If the clock jumps backwards while
the feed runs, producer timestamps regress, so the engine quarantines those
ticks as `timestamp-regression`. One-way latency also goes negative.

## Options: chrony or PTP

| | chrony (NTP) | PTP (`ptp4l` + `phc2sys`) |
|---|---|---|
| Typical accuracy | Roughly 0.1 to 1 ms to a LAN server; milliseconds to an internet pool. Better with NIC hardware timestamping (`hwtimestamp`) | Sub-microsecond is achievable with hardware timestamps and PTP-aware switches |
| Needs | Reachable NTP servers | A NIC with a PTP hardware clock (`ethtool -T` shows `hardware-transmit`, `hardware-receive` and a `PTP Hardware Clock`), a grandmaster, ideally boundary or transparent clock switches |
| Kernel sync state (`adjtimex`) | chrony keeps `STA_UNSYNC`, max error and estimated error current | `phc2sys` marks the clock synchronized; the accuracy figure that matters is ptp4l's offset from the master (`pmc -u -b 0 'GET CURRENT_DATA_SET'`) |
| Use when | Hosts on ordinary networks, VMs, the Compose lab | Cross-host latency below about 100 µs has to be measured |

The rule of thumb: a one-way latency is distinguishable from clock error only
if it is larger than the clock error bound. On an NTP-synchronized pair of
hosts, a 150 µs feed latency is not measurable one-way. It needs PTP.

## What the platform exports

`node-exporter` runs in the Compose stack with only its `timex` and `time`
collectors. The kernel's NTP state is host-wide, not per container, so it
reports the clock that chrony or phc2sys disciplines on the host:

| Metric | Meaning |
|---|---|
| `node_timex_sync_status` | 1 when the kernel considers the clock synchronized (`STA_UNSYNC` clear) |
| `node_timex_estimated_error_seconds` | The discipline daemon's own error estimate |
| `node_timex_maxerror_seconds` | Worst-case bound. Between daemon updates the kernel adds 500 µs per second, so it sawtooths and is deliberately pessimistic |
| `node_timex_offset_seconds` | Last correction applied |

Rules and alerts (`monitoring/prometheus/alerts.yml`, group `time-sync`):

- `ClockUnsynchronized` fires after 2 minutes with `node_timex_sync_status == 0`.
- `ClockOffsetExceedsFeedLatency` fires when any datagram is stamped as
  received before it was sent (`strategy_feed_negative_one_way_total`). Only a
  receiver clock behind the sender's by more than the path delay can cause
  that, so it never fires on a single host.
- `feed:one_way_latency_seconds:p99_5m` and `time_sync:max_error_seconds` are
  recorded side by side.

On the dashboards, the **Trading Platform - Latency & Reliability**
dashboard's *Feed One-Way Latency* panel plots wire p50 and p99 and kernel to
userspace p99 against the clock's estimated error on a log scale, and *Clock
Sync (chrony / PTP)* shows all four kernel values. The `make baseline`
report includes a `clock_sync` section: synchronized throughout, plus worst
max error and estimated error over the window.

## Measured on this lab

These figures come from the 8 vCPU lab VM (chrony, one internet stratum-2
source) and a Debian 13 VM prepared by the Ansible playbook (chrony, Debian
pool). They are observations, not benchmarks.

| | Value |
|---|---|
| Feed one-way latency, same host (60 s, 1 tick/s) | p50 175 µs, p99 250 µs |
| Kernel to userspace dispatch | p50 0.34 ms |
| chrony estimated error (lab VM) | 0.77 to 0.85 ms |
| Kernel max error (lab VM, source polled about every 17 minutes) | 87 to 176 ms |
| Prepared VM: system time vs NTP, root delay, root dispersion | 58 µs fast; 104 ms; 2.4 ms |

The lab's one-way latency is about a fifth of chrony's own error estimate and
a thousandth of the kernel's worst-case bound. Splitting producer and engine
across two such hosts would produce numbers dominated by clock error. The
same-host figure is trustworthy only because one clock is involved.

## Setting it up

The Ansible host playbook's `time_sync` role configures either mode (see
[`infra/ansible/README.md`](../../infra/ansible/README.md)):

```bash
make host-prep                                                  # chrony (default)
make host-prep HOST_PREP_ARGS="-e time_sync_mode=ptp -e time_sync_ptp_interface=eth1"
```

chrony mode writes `/etc/chrony/chrony.conf` with:

- `makestep 1.0 3`: step only during the first three updates (boot), then
  only slew, so wall time never jumps under a running feed.
- `rtcsync`: keeps the kernel's sync flag and error fields current, which is
  what `node-exporter` reads.
- `hwtimestamp <iface>` for interfaces in `time_sync_chrony_hwtimestamp`.
- Your LAN servers (`time_sync_ntp_servers`) ahead of the distribution pool.

PTP mode first checks the NIC with `ethtool -T` and refuses if there is no
hardware clock. It then runs `ptp4l` (slave only, hardware timestamping) and
`phc2sys -a -r` as systemd units and stops chrony and timesyncd, so that only
one daemon disciplines the system clock. The role waits for the kernel (chrony)
or ptp4l (PTP) to report sync before it continues.

To check by hand:

```bash
timedatectl show --property=NTPSynchronized --value   # kernel sync flag
chronyc tracking                                      # offset, root delay, root dispersion
pmc -u -b 0 'GET CURRENT_DATA_SET'                     # PTP: offsetFromMaster in ns
```

## Pitfalls

- **Virtual machines** usually have no PTP hardware clock on their NIC. On
  KVM guests, `/dev/ptp_kvm` exposes the host's clock and chrony can use it
  as a reference (`refclock PHC /dev/ptp_kvm`), so the guest is only as good as
  the host. This lab's VMware guest NIC offers software timestamping only.
- **Containers** share the host's clock. Nothing inside a container can or
  should discipline it; synchronize the host.
- **Two disciplines** (chrony and phc2sys, or chrony and systemd-timesyncd)
  fight over the clock and produce exactly the steps and regressions above.
  The role always leaves one.
- **Kernel max error is not accuracy.** It is a guaranteed upper bound that
  grows between updates. Use estimated error (or the PTP offset) as the
  practical figure and max error as the worst case.
