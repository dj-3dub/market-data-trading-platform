#!/bin/sh
# partition on IP...  drop all traffic to and from the given peers
# partition off       remove the partition (safe to repeat)
# partition status    print the partition rules, if any
#
# DROP rather than REJECT: peers get no reset or refusal, so their open
# connections hang until their own timeouts fire, as in a real partition.
set -eu
CHAIN=MDP_PARTITION

heal() {
    while iptables -D INPUT -j "$CHAIN" 2>/dev/null; do :; done
    while iptables -D OUTPUT -j "$CHAIN" 2>/dev/null; do :; done
    iptables -F "$CHAIN" 2>/dev/null || true
    iptables -X "$CHAIN" 2>/dev/null || true
}

case "${1:-}" in
    on)
        shift
        [ "$#" -gt 0 ] || { echo "usage: partition on IP..." >&2; exit 2; }
        heal
        iptables -N "$CHAIN"
        for ip in "$@"; do
            iptables -A "$CHAIN" -s "$ip" -j DROP
            iptables -A "$CHAIN" -d "$ip" -j DROP
        done
        iptables -I INPUT -j "$CHAIN"
        iptables -I OUTPUT -j "$CHAIN"
        echo "PARTITIONED $*"
        ;;
    off)
        heal
        echo "HEALED"
        ;;
    status)
        iptables -S "$CHAIN" 2>/dev/null || echo "NO_PARTITION"
        ;;
    *)
        echo "usage: partition on IP... | off | status" >&2
        exit 2
        ;;
esac
