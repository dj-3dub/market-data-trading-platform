"""Optional OTel traces for the journal-backed multicast market-data producer.

Never changes the tick payload or sequence semantics. The W3C trace context
travels in the feed datagram envelope, next to (not inside) the tick.
"""
import json
import os
import time

from opentelemetry import propagate, trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.trace import Status, StatusCode, SpanKind

FEED_VERSION = 1
_enabled = False
_initialized = False


def configure_tracing():
    global _initialized, _enabled
    if _initialized:
        return
    _initialized = True
    _enabled = os.getenv('OTEL_TRACES_ENABLED', 'false').lower() in ('1', 'true', 'yes')
    if not _enabled:
        return
    provider = TracerProvider(resource=Resource.create({
        'service.name': os.getenv('OTEL_SERVICE_NAME', 'market-data'),
        'deployment.environment.name': 'homelab',
    }))
    provider.add_span_processor(BatchSpanProcessor(
        OTLPSpanExporter(
            endpoint=os.getenv('OTEL_EXPORTER_OTLP_TRACES_ENDPOINT', 'http://alloy:4318/v1/traces'),
            timeout=3,
        ),
        max_queue_size=256,
        max_export_batch_size=64,
        schedule_delay_millis=2000,
    ))
    trace.set_tracer_provider(provider)


def encode_datagram(tick, carrier=None):
    """feed-v1 envelope. sent_at_ns is CLOCK_REALTIME taken just before send,
    so its accuracy across hosts is exactly the clock sync (chrony/PTP) error."""
    envelope = {'feed_version': FEED_VERSION, 'sent_at_ns': time.time_ns(), 'tick': tick}
    if carrier:
        envelope.update({key: value for key, value in carrier.items() if key in ('traceparent', 'tracestate')})
    return json.dumps(envelope, allow_nan=False, separators=(',', ':')).encode()


def send_tick_with_trace(sock, destination, tick):
    """Send one tick datagram; errors propagate so the caller counts them."""
    if not _enabled:
        return sock.sendto(encode_datagram(tick), destination)

    tracer = trace.get_tracer('mdp.market-data.feed-publisher')
    with tracer.start_as_current_span(
        'feed publish tick', kind=SpanKind.PRODUCER,
        attributes={
            'messaging.system': 'mdp.multicast',
            'messaging.destination.name': f'{destination[0]}:{destination[1]}',
            'messaging.operation.name': 'send',
            'network.transport': 'udp',
            # Keep symbol only; avoid trace-per-sequence attributes/cardinality.
            'market.symbol': tick['symbol'],
        },
    ) as span:
        carrier = {}
        propagate.inject(carrier)
        try:
            return sock.sendto(encode_datagram(tick, carrier), destination)
        except Exception as exc:
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, str(exc)))
            raise
