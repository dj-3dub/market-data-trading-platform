# Known Failure Modes

## Feed Loss
Impact: sequence gaps; repaired from the producer journal within milliseconds

## Gap Repair Unavailable
Impact: data keeps arriving but affected symbols stay blocked (fail closed)

## Socket Buffer Overflow
Impact: kernel drops datagrams before the engine reads them; repaired, but a sign of an undersized buffer or a starved receiver

## Unsynchronized Clocks
Impact: one-way latency and freshness checks across hosts become meaningless

## Consumer Stall
Impact: stale processing despite healthy upstream services

## Gateway Degradation
Impact: slow or failed consumer access to system state

## Metrics Blind Spot
Impact: degraded detection and longer recovery time

## Docker Network Communication Issue
Impact: services healthy in isolation but unable to interact

## Stale Data Condition
Impact: technically "up" but functionally degraded
