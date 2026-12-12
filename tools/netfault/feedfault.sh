#!/bin/sh
# feedfault loss GROUP PORT PROBABILITY  drop that share of feed datagrams at random
# feedfault blackout GROUP PORT          drop every feed datagram
# feedfault block-retransmit IP PORT     drop TCP to the gap-repair server
# feedfault off                          remove every feed fault (safe to repeat)
# feedfault status                       print the fault rules, if any
#
# Run inside the receiver's network namespace. Faults stack, so loss plus
# block-retransmit makes gaps that cannot be repaired. Datagrams are dropped
# after they reach the receiver's interface, as a lossy link or an
# overflowing switch buffer would lose them; the sender never notices.
set -eu
CHAIN=MDP_FEEDFAULT

heal() {
    while iptables -D INPUT -j "$CHAIN" 2>/dev/null; do :; done
    while iptables -D OUTPUT -j "$CHAIN" 2>/dev/null; do :; done
    iptables -F "$CHAIN" 2>/dev/null || true
    iptables -X "$CHAIN" 2>/dev/null || true
}

ensure_chain() {
    iptables -N "$CHAIN" 2>/dev/null || true
    iptables -C INPUT -j "$CHAIN" 2>/dev/null || iptables -I INPUT -j "$CHAIN"
    iptables -C OUTPUT -j "$CHAIN" 2>/dev/null || iptables -I OUTPUT -j "$CHAIN"
}

usage() {
    echo "usage: feedfault loss GROUP PORT PROBABILITY | blackout GROUP PORT | block-retransmit IP PORT | off | status" >&2
    exit 2
}

case "${1:-}" in
    loss)
        [ "$#" -eq 4 ] || usage
        ensure_chain
        iptables -A "$CHAIN" -p udp -d "$2" --dport "$3" \
            -m statistic --mode random --probability "$4" -j DROP
        echo "FEED_LOSS $2:$3 p=$4"
        ;;
    blackout)
        [ "$#" -eq 3 ] || usage
        ensure_chain
        iptables -A "$CHAIN" -p udp -d "$2" --dport "$3" -j DROP
        echo "FEED_BLACKOUT $2:$3"
        ;;
    block-retransmit)
        [ "$#" -eq 3 ] || usage
        ensure_chain
        iptables -A "$CHAIN" -p tcp -d "$2" --dport "$3" -j DROP
        echo "RETRANSMIT_BLOCKED $2:$3"
        ;;
    off)
        heal
        echo "FEED_HEALED"
        ;;
    status)
        iptables -S "$CHAIN" 2>/dev/null || echo "NO_FEEDFAULT"
        ;;
    *)
        usage
        ;;
esac
