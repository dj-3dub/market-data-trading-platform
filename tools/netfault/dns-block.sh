#!/bin/sh
# dns-block on      drop all queries to Docker's embedded DNS server
# dns-block off     restore DNS (safe to repeat)
# dns-block status  print the blocking rules, if any
#
# Run inside a client container's network namespace. Docker serves DNS at
# 127.0.0.11 through NAT rules in that namespace, so dropping traffic to it
# makes lookups time out, as when a DNS server stops answering, while
# connections that are already open keep working.
set -eu
CHAIN=MDP_DNS_BLOCK
RESOLVER=127.0.0.11

heal() {
    while iptables -D OUTPUT -j "$CHAIN" 2>/dev/null; do :; done
    iptables -F "$CHAIN" 2>/dev/null || true
    iptables -X "$CHAIN" 2>/dev/null || true
}

case "${1:-}" in
    on)
        heal
        iptables -N "$CHAIN"
        iptables -A "$CHAIN" -d "$RESOLVER" -j DROP
        iptables -I OUTPUT -j "$CHAIN"
        echo "DNS_BLOCKED"
        ;;
    off)
        heal
        echo "DNS_RESTORED"
        ;;
    status)
        iptables -S "$CHAIN" 2>/dev/null || echo "NO_DNS_BLOCK"
        ;;
    *)
        echo "usage: dns-block on | off | status" >&2
        exit 2
        ;;
esac
