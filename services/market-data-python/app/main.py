from contextlib import asynccontextmanager
from random import random
from threading import Event, Lock, Thread
import ipaddress
import logging
import os
import re
import socket
import time

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse, Response
from prometheus_client import Counter, Gauge, Histogram, CONTENT_TYPE_LATEST, generate_latest
# Support package imports in Docker and standalone imports in contract tests.
if __package__:
    from .otel_tracing import configure_tracing, send_tick_with_trace
else:
    from otel_tracing import configure_tracing, send_tick_with_trace

# Works both in the image package and the import-based host contract tests.
try:
    from .journal import Journal, JournalReader
except ImportError:
    from journal import Journal, JournalReader

log = logging.getLogger("uvicorn.error")
published = Counter("market_data_messages_published_total", "Journaled ticks sent on the multicast feed")
errors = Counter("market_data_publish_errors_total", "Feed send failures (ticks stay recoverable by retransmission)")
latency = Histogram("price_tick_latency_seconds", "Tick preparation and publication latency")
PERF_BUCKETS = (
    0.0005, 0.001, 0.0025, 0.005, 0.0075,
    0.01, 0.015, 0.025, 0.05, 0.1,
    0.25, 0.5, 1.0, 5.0,
)

journal_append_latency = Histogram(
    "market_data_journal_append_seconds",
    "Duration of the durable journal commit that assigns a tick's sequence",
    buckets=PERF_BUCKETS,
)

feed_send_latency = Histogram(
    "market_data_feed_send_seconds",
    "Duration of the multicast sendto() call",
    buckets=PERF_BUCKETS,
)

retransmit_requests = Counter(
    "market_data_retransmit_requests_total",
    "Retransmission requests by outcome",
    ["outcome"],
)

retransmitted_ticks = Counter(
    "market_data_retransmitted_ticks_total",
    "Ticks served from the journal to repair receiver gaps",
)

journal_head = Gauge(
    "market_data_journal_head_sequence",
    "Last journaled sequence by symbol",
    ["symbol"],
)

producer_cycle_latency = Histogram(
    "market_data_producer_cycle_seconds",
    "Producer iteration duration excluding configured wait",
    buckets=PERF_BUCKETS,
)

interval = float(os.getenv("TICK_INTERVAL_SECONDS", "1"))
symbols = tuple(os.getenv("MARKET_SYMBOLS", "FAKE,FAKE2,FAKE3").split(","))
if interval <= 0 or interval * len(symbols) >= 10 or not symbols or len(set(symbols)) != len(symbols) or any(
    not re.fullmatch(r"FAKE[0-9]*", symbol) for symbol in symbols
):
    raise ValueError("Use distinct FAKE symbols and a positive interval with one full round under 10 seconds")

FEED_GROUP = os.getenv("FEED_GROUP", "239.192.10.1")
FEED_PORT = int(os.getenv("FEED_PORT", "31001"))
FEED_TTL = int(os.getenv("FEED_TTL", "1"))
# Source address for outgoing multicast; empty means the kernel's route.
FEED_INTERFACE = os.getenv("FEED_INTERFACE", "")
JOURNAL_RETENTION_TICKS = int(os.getenv("JOURNAL_RETENTION_TICKS", "100000"))
RETRANSMIT_MAX_TICKS = 1000
PRUNE_EVERY_TICKS = 1000
if not ipaddress.ip_address(FEED_GROUP).is_multicast or not 0 < FEED_PORT < 65536 or not 0 < FEED_TTL < 256:
    raise ValueError("FEED_GROUP must be an IPv4 multicast address with a valid FEED_PORT and FEED_TTL")
if JOURNAL_RETENTION_TICKS < RETRANSMIT_MAX_TICKS:
    raise ValueError(f"JOURNAL_RETENTION_TICKS must be at least {RETRANSMIT_MAX_TICKS}")

# The wait is a fixed stop.wait(interval), so its distribution sits just
# above the interval. Buckets relative to the interval keep quantiles
# meaningful; the overshoot histogram isolates timer wake-up lateness.
producer_wait_latency = Histogram(
    "market_data_producer_wait_seconds",
    "Actual producer wait duration",
    buckets=tuple(sorted(
        {interval * fraction for fraction in (0.5, 0.9, 0.99)}
        | {interval + offset for offset in (0.0, *PERF_BUCKETS)}
    )),
)

producer_wait_overshoot = Histogram(
    "market_data_producer_wait_overshoot_seconds",
    "Producer wait duration beyond the configured interval",
    buckets=PERF_BUCKETS,
)
lock = Lock()
latest = {}
last_published = {}
stop = Event()
worker_failure = None


def journal_path():
    return os.path.join(os.getenv("PRODUCER_STATE_DIR", "/data"), "producer.sqlite")


def open_journal():
    return Journal(journal_path(), symbols)


def open_feed_socket():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, FEED_TTL)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
        if FEED_INTERFACE:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(FEED_INTERFACE))
    except OSError:
        sock.close()
        raise
    return sock


def close_socket(sock):
    try:
        sock.close()
    except OSError:
        log.exception("Feed socket cleanup failed")


PRODUCER_THREAD_NAME = "md-producer"


def name_current_thread(name):
    """Set the kernel thread name (comm) so eBPF tools can attribute it.

    Without this the producer thread shares comm "uvicorn" with every other
    uvicorn worker on the host, including the API gateway. Best effort:
    non-Linux hosts keep the inherited name.
    """
    try:
        import ctypes

        PR_SET_NAME = 15
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(PR_SET_NAME, name.encode()[:15], 0, 0, 0) == 0
    except (AttributeError, OSError):
        return False


def run_producer():
    name_current_thread(PRODUCER_THREAD_NAME)
    publish_loop()


def publish_loop():
    """Journal each tick (assigning its sequence), then send it once.

    A failed or lost send is not retried here: the tick is already durable,
    so receivers see the sequence gap and fetch it through /retransmit.
    """
    global worker_failure

    sock = None
    journal = None
    index = 0
    appended = 0
    destination = (FEED_GROUP, FEED_PORT)

    try:
        journal = open_journal()

        while not stop.is_set():
            started = time.monotonic()

            append_started = time.monotonic()
            try:
                tick = journal.append(
                    symbols[index % len(symbols)],
                    time.time(),
                    (random() - 0.5) * 0.5,
                )
            finally:
                journal_append_latency.observe(
                    time.monotonic() - append_started
                )
            journal_head.labels(tick["symbol"]).set(tick["sequence"])
            index = (index + 1) % len(symbols)
            appended += 1

            try:
                if sock is None:
                    sock = open_feed_socket()

                send_started = time.monotonic()
                try:
                    send_tick_with_trace(sock, destination, tick)
                finally:
                    feed_send_latency.observe(
                        time.monotonic() - send_started
                    )

            except Exception:
                errors.inc()
                log.exception(
                    "Feed send failed; journaled tick %s stays "
                    "available for retransmission", tick["event_id"]
                )

                if sock is not None:
                    close_socket(sock)
                    sock = None

            else:
                with lock:
                    latest[tick["symbol"]] = tick
                    last_published[tick["symbol"]] = time.monotonic()

                published.inc()
                latency.observe(time.monotonic() - started)

            finally:
                producer_cycle_latency.observe(
                    time.monotonic() - started
                )

            if appended % PRUNE_EVERY_TICKS == 0:
                journal.prune(JOURNAL_RETENTION_TICKS)

            wait_started = time.monotonic()
            stopping = stop.wait(interval)
            waited = time.monotonic() - wait_started
            producer_wait_latency.observe(waited)

            # A shutdown wake-up is early by design, not timer lateness.
            if not stopping:
                producer_wait_overshoot.observe(
                    max(0.0, waited - interval)
                )

    except Exception as error:
        worker_failure = str(error)
        log.exception(
            "Producer worker stopped; durable state requires attention"
        )

    finally:
        if sock is not None:
            close_socket(sock)

        if journal is not None:
            journal.close()


@asynccontextmanager
async def lifespan(app):
    global worker_failure
    worker_failure = None
    configure_tracing()
    stop.clear()
    worker = Thread(target=run_producer, name=PRODUCER_THREAD_NAME, daemon=True)
    worker.start()
    yield
    stop.set()
    worker.join(timeout=12)


app = FastAPI(title="Market Data Service", lifespan=lifespan)


@app.get("/tick")
def get_price_tick(symbol: str = "FAKE"):
    if symbol not in symbols:
        return JSONResponse({"error": "Unsupported simulated symbol"}, status_code=404)
    with lock:
        tick = latest.get(symbol)
        if worker_failure or tick is None or not -2 <= time.time() - tick["timestamp"] < 10:
            return JSONResponse({"error": "No fresh published tick available"}, status_code=503)
        return dict(tick)


def open_reader():
    try:
        return JournalReader(journal_path())
    except (FileNotFoundError, OSError) as error:
        log.warning("Journal not readable: %s", error)
        return None


@app.get("/retransmit")
def retransmit(symbol: str, first: int = Query(alias="from", ge=1), last: int = Query(alias="to", ge=1),
               stream_id: str | None = None):
    """Serve journaled ticks [from, to] for one symbol, oldest first.

    Fail closed: the range is served whole or not at all, so a receiver can
    never skip a tick it was told about.
    """
    def reply(outcome, status, body):
        retransmit_requests.labels(outcome).inc()
        return JSONResponse(body, status_code=status)

    if symbol not in symbols:
        return reply("unknown-symbol", 404, {"error": "Unsupported simulated symbol"})
    if last < first or last - first + 1 > RETRANSMIT_MAX_TICKS:
        return reply("bad-range", 400, {"error": f"Request 1 to {RETRANSMIT_MAX_TICKS} ticks with from <= to"})
    reader = open_reader()
    if reader is None:
        return reply("unavailable", 503, {"error": "Journal not available yet"})
    try:
        current = reader.stream_id()
        if stream_id is not None and stream_id != current:
            return reply("unknown-stream", 409, {"error": "Stream is not served by this producer",
                                                 "stream_id": current})
        if last > reader.head().get(symbol, 0):
            return reply("not-yet-sequenced", 416, {"error": "Range extends past the journal head"})
        ticks = reader.range(symbol, first, last)
    finally:
        reader.close()
    if len(ticks) != last - first + 1:
        return reply("gone", 410, {"error": "Range is older than the retransmission window",
                                   "retention_ticks": JOURNAL_RETENTION_TICKS})
    retransmitted_ticks.inc(len(ticks))
    return reply("ok", 200, {"stream_id": current, "symbol": symbol, "ticks": ticks})


@app.get("/feed")
def feed():
    """Feed coordinates and the journal head, for operators and drills."""
    reader = open_reader()
    if reader is None:
        return JSONResponse({"error": "Journal not available yet"}, status_code=503)
    try:
        return {"group": FEED_GROUP, "port": FEED_PORT, "ttl": FEED_TTL,
                "stream_id": reader.stream_id(), "head": reader.head(),
                "retention_ticks": JOURNAL_RETENTION_TICKS}
    finally:
        reader.close()


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), headers={"Content-Type": CONTENT_TYPE_LATEST})


@app.get("/health")
def health():
    if worker_failure:
        return JSONResponse({"status": "worker-failed"}, status_code=503)
    return {"status": "ok"}


@app.get("/ready")
def ready():
    for symbol in symbols:
        result = get_price_tick(symbol)
        if isinstance(result, JSONResponse):
            return result
    return {"status": "ready"}
