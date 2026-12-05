from contextlib import asynccontextmanager
from random import random
from threading import Event, Lock, Thread
import logging
import json
import os
import re
import time

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from kafka import KafkaProducer
from prometheus_client import Counter, Histogram, CONTENT_TYPE_LATEST, generate_latest
# Support package imports in Docker and standalone imports in contract tests.
if __package__:
    from .otel_tracing import configure_tracing, publish_tick_with_trace
else:
    from otel_tracing import configure_tracing, publish_tick_with_trace

# Works both in the image package and the import-based host contract tests.
try:
    from .journal import Journal
except ImportError:
    from journal import Journal

log = logging.getLogger("uvicorn.error")
published = Counter("market_data_messages_published_total", "Ticks acknowledged by Kafka")
errors = Counter("market_data_publish_errors_total", "Failed publication attempts")
latency = Histogram("price_tick_latency_seconds", "Tick preparation and publication latency")
PERF_BUCKETS = (
    0.0005, 0.001, 0.0025, 0.005, 0.0075,
    0.01, 0.015, 0.025, 0.05, 0.1,
    0.25, 0.5, 1.0, 5.0,
)

journal_prepare_latency = Histogram(
    "market_data_journal_prepare_seconds",
    "Duration of durable tick preparation",
    buckets=PERF_BUCKETS,
)

kafka_publish_latency = Histogram(
    "market_data_kafka_publish_seconds",
    "Duration of synchronous Kafka publication",
    buckets=PERF_BUCKETS,
)

journal_ack_latency = Histogram(
    "market_data_journal_ack_seconds",
    "Duration of durable tick acknowledgment",
    buckets=PERF_BUCKETS,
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


def open_journal():
    return Journal(os.path.join(os.getenv("PRODUCER_STATE_DIR", "/data"), "producer.sqlite"), symbols)


def close_producer(producer, timeout):
    try:
        producer.close(timeout=timeout)
    except Exception:
        log.exception("Kafka producer cleanup failed")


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
    global worker_failure

    producer = None
    journal = None
    index = 0

    try:
        journal = open_journal()

        while not stop.is_set():
            started = time.monotonic()

            # Persist the exact tick before attempting publication.
            prepare_started = time.monotonic()
            try:
                tick = journal.prepare(
                    symbols[index % len(symbols)],
                    time.time(),
                    (random() - 0.5) * 0.5,
                )
            finally:
                journal_prepare_latency.observe(
                    time.monotonic() - prepare_started
                )

            try:
                if producer is None:
                    producer = KafkaProducer(
                        bootstrap_servers=os.getenv(
                            "KAFKA_BOOTSTRAP_SERVERS", "kafka:9092"
                        ),
                        security_protocol=os.getenv(
                            "KAFKA_SECURITY_PROTOCOL", "PLAINTEXT"
                        ),
                        value_serializer=lambda value: json.dumps(
                            value, allow_nan=False
                        ).encode(),
                        key_serializer=lambda value: value.encode(),
                        acks="all",
                        max_block_ms=3000,
                        request_timeout_ms=3000,
                        # max_block_ms does not bound the constructor's
                        # bootstrap (default 30 s). Without this, a rebuild
                        # while the broker is unreachable (for example, DNS
                        # down) blocks the publish loop for 30 s per attempt
                        # and delays recovery by up to that much.
                        bootstrap_timeout_ms=3000,
                        max_in_flight_requests_per_connection=1,
                    )

                kafka_started = time.monotonic()
                try:
                    publish_tick_with_trace(
                        producer,
                        os.getenv("KAFKA_TICKS_TOPIC", "ticks-v2"),
                        tick,
                    )
                finally:
                    kafka_publish_latency.observe(
                        time.monotonic() - kafka_started
                    )

            except Exception:
                errors.inc()
                log.exception(
                    "Kafka publication failed; exact pending tick "
                    "will be retried"
                )

                if producer is not None:
                    close_producer(producer, timeout=0)
                    producer = None

            else:
                ack_started = time.monotonic()
                try:
                    journal.acknowledge(tick)
                finally:
                    journal_ack_latency.observe(
                        time.monotonic() - ack_started
                    )

                with lock:
                    latest[tick["symbol"]] = tick
                    last_published[tick["symbol"]] = time.monotonic()

                index = (
                    symbols.index(tick["symbol"]) + 1
                ) % len(symbols)

                published.inc()
                latency.observe(time.monotonic() - started)

            finally:
                producer_cycle_latency.observe(
                    time.monotonic() - started
                )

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
        if producer is not None:
            close_producer(producer, timeout=2)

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
            return JSONResponse({"error": "No fresh Kafka-acknowledged tick available"}, status_code=503)
        return dict(tick)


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
