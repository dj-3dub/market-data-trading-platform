# Network fault helper for the local lab. Run it inside another container's
# network namespace (--network container:<id> --cap-add NET_ADMIN) to drop
# traffic without touching that container's process, IP address or DNS name.
# Tools: partition (the entrypoint) and dns-block (use --entrypoint).
FROM alpine:3.20
RUN apk add --no-cache iptables
COPY partition.sh /usr/local/bin/partition
COPY dns-block.sh /usr/local/bin/dns-block
ENTRYPOINT ["partition"]
