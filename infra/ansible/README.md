# Host preparation (Ansible)

`host-prep.yml` takes a fresh Debian or Ubuntu host to one that can:

- load the Wacker-Watch eBPF agent (natively or with `make agent-up`)
- receive the multicast feed without kernel drops
- measure one-way latency against a synchronized clock
- run the latency-critical services on isolated CPUs

It is idempotent: a second run on a prepared host reports no changes.

```bash
cp infra/ansible/inventory.example.ini infra/ansible/inventory.ini   # list your hosts
make host-prep-check                                                  # dry run with diff
make host-prep HOST_PREP_ARGS="-e cpu_isolation_reboot=true"
```

Run it against hosts you intend to dedicate to the lab. It changes kernel
settings, the boot command line, the clock discipline and, with
`cpu_isolation_reboot=true`, reboots.

## What it does

Roles run in this order. Each can be run alone with `--tags`.

| Role (tag) | Changes | Verified by |
|---|---|---|
| `preflight` (always) | Nothing. Refuses non-Debian/Ubuntu hosts, WSL, containers and kernels older than 5.8 | Assertions |
| `ebpf_toolchain` (`ebpf`) | `linux-headers-$(uname -r)` plus the flavour metapackage for future kernels, BCC (`bpfcc-tools`, `python3-bpfcc`), clang/llvm, bpftool, `prometheus_client`. Ensures debugfs, tracefs and bpffs are mounted | `/lib/modules/$(uname -r)/build` exists; the `sched_switch` tracepoint format is readable |
| `sysctl_tuning` (`sysctl`) | `/etc/sysctl.d/90-mdp-trading.conf`, applied immediately | Every key read back from `/proc/sys` |
| `time_sync` (`time`) | chrony (default) or ptp4l + phc2sys; only one discipline left running | Kernel reports synchronized (`timedatectl`), or ptp4l reaches `SLAVE` |
| `docker_engine` (`docker`) | Distribution Docker and Compose v2, optional `daemon.json`, operators in the `docker` group | `docker compose version` |
| `cpu_isolation` (`cpu`) | Boot command line (`isolcpus`, `nohz_full`, `rcu_nocbs`, `irqaffinity`), systemd `CPUAffinity`, irqbalance banned CPUs. Reboots only when allowed | `/sys/devices/system/cpu/isolated` after boot |
| `host_verify` (`verify`) | Nothing. Compiles and attaches a BCC `sched_switch` probe, as the agent does | The probe loads; a summary of kernel, buffers, isolation and clock |

### sysctl settings

| Key | Value | Why |
|---|---|---|
| `net.core.rmem_max` | 16 MiB | The engine requests a 4 MiB feed socket buffer (`FEED_RCVBUF_BYTES`). With the 208 KiB default the kernel silently grants 416 KiB, and bursts become `strategy_feed_socket_drops_total` |
| `net.core.wmem_max` | 16 MiB | Same headroom for senders |
| `net.core.netdev_max_backlog` | 5000 | Packets queued per CPU before the stack drops them |
| `net.ipv4.igmp_max_memberships` | 64 | Room for more feed groups than the default 20 |
| `net.ipv4.conf.{all,default}.rp_filter` | 2 (loose) | Strict reverse-path filtering drops multicast whose source is not routed back out of the receiving interface, a classic silent loss on hosts with a dedicated feed NIC |
| `net.core.bpf_jit_enable` | 1 | JIT-compiled probes |
| `kernel.unprivileged_bpf_disabled` | 1 | Only privileged loaders (the agent runs as root or with `CAP_BPF`). Cannot be lowered again without a reboot |
| `kernel.numa_balancing` | 0 | No page migration stalls on hot threads |
| `vm.swappiness` | 1 | Keep hot pages resident |
| `kernel.timer_migration` | 0 | Timers stay on the CPU that armed them, which keeps `nohz_full` CPUs quiet |

Keys the running kernel lacks are skipped and reported. Set
`sysctl_tuning_busy_poll_us` (e.g. `50`) to enable socket busy polling, which
spends CPU to cut receive latency.

### CPU isolation

By default the last two CPUs are isolated on hosts with at least four. CPU 0
and at least one housekeeping CPU always stay with the scheduler. Choose CPUs
explicitly with `cpu_isolation_cpus=[2,3]`. The boot command line only
changes at boot, so without `cpu_isolation_reboot=true` the play prints a
reminder and nothing is isolated until you reboot.

Isolated CPUs run nothing until something is pinned there:

```bash
cat /sys/devices/system/cpu/isolated      # e.g. 2-3
FEED_PRODUCER_CPU=2 FEED_RECEIVER_CPU=3 make up-pinned
```

Give each service its own isolated CPU. `isolcpus=domain` removes those CPUs
from scheduler load balancing, so a container pinned to several of them may
run all of its threads on the first.

### Time sync

See [Time sync and one-way latency](../../docs/operations/time-sync.md) for
why the feed's latency numbers depend on it and how to read them.

chrony with LAN servers and NIC hardware timestamping, in
`infra/ansible/group_vars/trading_hosts.yml`:

```yaml
time_sync_ntp_servers: [ntp1.lan, ntp2.lan]
time_sync_chrony_hwtimestamp: ["*"]
```

PTP on a NIC with a hardware clock:

```bash
make host-prep HOST_PREP_ARGS="--tags time -e time_sync_mode=ptp -e time_sync_ptp_interface=eth1"
```

PTP mode checks the NIC with `ethtool -T` first and stops, without touching
chrony, if it has no hardware timestamping or PTP hardware clock.

### Docker address ranges

Docker's default bridge (172.17.0.0/16) and address pools take routes over any
network in those ranges. If the feed or management network lives there,
replies leave through `docker0` and the host goes silent on that network as
soon as Docker starts. Move Docker away:

```yaml
docker_engine_daemon_config:
  bip: 10.200.0.1/24
  default-address-pools: [{base: 10.201.0.0/16, size: 24}]
```

## Variables

Every variable is in `roles/<role>/defaults/main.yml` with a comment.
Override them in `inventory.ini`, in `group_vars/`, or with `-e`. List
variables accept a comma-separated string on the command line
(`-e docker_engine_users=alice,bob`, `-e cpu_isolation_cpus=2,3`).

## Tested

`ansible-lint --profile production` passes, and CI runs it with a syntax check
(`make host-prep-lint`). The full play was run against a fresh Debian 13
generic cloud image (kernel 6.12, 4 vCPUs, KVM) with reboot enabled:

- Headers and BCC installed.
- sysctl values read back.
- chrony synchronized (58 µs from NTP).
- Docker Compose 2.26.
- CPUs 2-3 isolated with `nohz_full` after reboot.
- The `sched_switch` probe compiled and attached, and the real agent exported
  off-CPU histograms.

A second run reported zero changes. PTP mode correctly refused the VM's virtio
NIC, which has no hardware clock. PTP mode has not been run against real PTP
hardware.

Written for Debian 12+ and Ubuntu 22.04+ with GRUB; only Debian 13 has been
run. On Debian 12 the distribution's `docker-compose` package is Compose v1:
the role stops and says so. Install Docker from download.docker.com, or set
`docker_engine_install=false`.
