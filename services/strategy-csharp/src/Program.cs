using System.Text.Json;
using System.Diagnostics;
using System.Text;
using OpenTelemetry;
using OpenTelemetry.Resources;
using OpenTelemetry.Trace;
using OpenTelemetry.Exporter;
using System.Net;
using Prometheus;

if (args.Contains("--replay")) return ReplayRunner.Run(args);
var builder = WebApplication.CreateBuilder(args);
var tracingEnabled = string.Equals(
    Environment.GetEnvironmentVariable("OTEL_TRACES_ENABLED"), "true",
    StringComparison.OrdinalIgnoreCase);
using var activitySource = new ActivitySource("MarketData.StrategyEngine");
using var tracerProvider = tracingEnabled
    ? Sdk.CreateTracerProviderBuilder()
        .SetResourceBuilder(ResourceBuilder.CreateDefault().AddService(
            Environment.GetEnvironmentVariable("OTEL_SERVICE_NAME") ?? "strategy-engine"))
        .AddSource("MarketData.StrategyEngine")
        .AddOtlpExporter(options => {
            options.Protocol = OtlpExportProtocol.HttpProtobuf;
            options.Endpoint = new Uri(Environment.GetEnvironmentVariable(
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") ?? "http://alloy:4318/v1/traces");
        })
        .Build()
    : null;
var app = builder.Build();
var symbols = (Environment.GetEnvironmentVariable("MARKET_SYMBOLS") ?? "FAKE,FAKE2,FAKE3").Split(',');
if (symbols.Length != symbols.Distinct().Count() || symbols.Any(s => !System.Text.RegularExpressions.Regex.IsMatch(s, "^FAKE[0-9]*$")))
    throw new InvalidDataException("Use distinct FAKE simulation symbols");
var directory = Environment.GetEnvironmentVariable("STRATEGY_STATE_DIR") ?? "/data";
using var store = new StateStore(directory, symbols);
string Setting(string name, string fallback) => Environment.GetEnvironmentVariable(name) is { Length: > 0 } value ? value : fallback;
var feedGroup = IPAddress.Parse(Setting("FEED_GROUP", "239.192.10.1"));
var feedPort = int.Parse(Setting("FEED_PORT", "31001"));
var feedInterface = Environment.GetEnvironmentVariable("FEED_INTERFACE") is { Length: > 0 } nic ? IPAddress.Parse(nic) : null;
var receiveBuffer = int.Parse(Setting("FEED_RCVBUF_BYTES", "4194304"));
// Empty disables repair (isolated experiments); gaps then stay blocked.
var retransmitUrl = Environment.GetEnvironmentVariable("FEED_RETRANSMIT_URL")
    ?? Environment.GetEnvironmentVariable("MARKET_DATA_URL") ?? "http://market-data:7001";
var tickCounter = Metrics.CreateCounter("strategy_ticks_total", "Durably accepted unique ticks");
var tradeCounter = Metrics.CreateCounter("strategy_trades_total", "Durably recorded simulated BUY signals");
var errorCounter = Metrics.CreateCounter("strategy_errors_total", "Durably quarantined input records");
var duplicateCounter = Metrics.CreateCounter("strategy_duplicates_total", "Duplicate event identities suppressed");
var gapCounter = Metrics.CreateCounter("strategy_sequence_gaps_total", "Sequence gaps opened by a datagram beyond the expected sequence");
var reorderedCounter = Metrics.CreateCounter("strategy_out_of_order_total", "Events older than their stream sequence");
var staleCounter = Metrics.CreateCounter("strategy_stale_ticks_total", "Accepted stale ticks with signals suppressed");
var datagrams = Metrics.CreateCounter("strategy_feed_datagrams_total", "Datagrams received from the multicast feed");
var socketDrops = Metrics.CreateCounter("strategy_feed_socket_drops_total", "Datagrams the kernel dropped because the feed socket buffer was full (SO_RXQ_OVFL)");
var socketBuffer = Metrics.CreateGauge("strategy_feed_socket_rcvbuf_bytes", "Receive buffer the kernel granted the feed socket (capped by net.core.rmem_max)");
var retransmitRequests = Metrics.CreateCounter("strategy_retransmit_requests_total", "Gap repair requests by outcome", new CounterConfiguration { LabelNames = new[] { "outcome" } });
var retransmitted = Metrics.CreateCounter("strategy_retransmitted_ticks_total", "Ticks received through gap repair");
var latencyBuckets = new[] { 0.000005, 0.00001, 0.000025, 0.00005, 0.0001, 0.00025, 0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.5 };
// Sender CLOCK_REALTIME to receiver kernel stamp: needs synchronized clocks
// across hosts (chrony or PTP); compare against node_timex_maxerror_seconds.
var oneWay = Metrics.CreateHistogram("strategy_feed_one_way_latency_seconds", "Sender send() to receiver kernel receive timestamp (SO_TIMESTAMPNS)", new HistogramConfiguration { Buckets = latencyBuckets });
var negativeOneWay = Metrics.CreateCounter("strategy_feed_negative_one_way_total", "Datagrams stamped as received before they were sent: clock offset larger than the path latency");
var dispatch = Metrics.CreateHistogram("strategy_feed_rx_dispatch_seconds", "Kernel receive timestamp to userspace receive (same clock, no sync needed)", new HistogramConfiguration { Buckets = latencyBuckets });
var repairTime = Metrics.CreateHistogram("strategy_feed_gap_repair_seconds", "Gap opened to gap closed by retransmission", new HistogramConfiguration { Buckets = new[] { 0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1, 5, 30, 120 } });
var lastPrice = Metrics.CreateGauge("strategy_last_price", "Last FAKE price");
var lastAge = Metrics.CreateGauge("strategy_last_tick_age_seconds", "Age of FAKE source tick");
var symbolAge = Metrics.CreateGauge("strategy_symbol_last_tick_age_seconds", "Age of source tick by symbol", new GaugeConfiguration { LabelNames = new[] { "symbol" } });
var blocked = Metrics.CreateGauge("strategy_symbol_sequence_blocked", "Sequence recovery required", new GaugeConfiguration { LabelNames = new[] { "symbol" } });
var symbolSequence = Metrics.CreateGauge("strategy_symbol_sequence", "Last accepted sequence by symbol (compare with market_data_journal_head_sequence)", new GaugeConfiguration { LabelNames = new[] { "symbol" } });
var latency = Metrics.CreateHistogram("strategy_tick_latency_seconds", "Generation to durable strategy processing latency");
var processing = Metrics.CreateHistogram("strategy_processing_time_seconds", "Consume to local durable checkpoint time");
var initial = store.Read();
tickCounter.Inc(initial.Accepted); tradeCounter.Inc(initial.Trades); errorCounter.Inc(initial.Quarantined);
duplicateCounter.Inc(initial.Duplicates); gapCounter.Inc(initial.Gaps); reorderedCounter.Inc(initial.OutOfOrder); staleCounter.Inc(initial.Stale);
var cts = new CancellationTokenSource();
var workerFailed = false;
var fixedClockText = Environment.GetEnvironmentVariable("STRATEGY_TEST_CLOCK_SECONDS");
if (fixedClockText is not null && Environment.GetEnvironmentVariable("STRATEGY_TEST_MODE") != "1")
    throw new InvalidDataException("Fixed clock is allowed only in explicit test mode");
var fixedClock = fixedClockText is null ? (double?)null : double.Parse(fixedClockText, System.Globalization.CultureInfo.InvariantCulture);
if (fixedClock is not null && (!double.IsFinite(fixedClock.Value) || fixedClock <= 0))
    throw new InvalidDataException("Test clock must be finite and positive");
double Now() => fixedClock ?? DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() / 1000.0;
void CrashOnce(string eventId) {
    if (Environment.GetEnvironmentVariable("STRATEGY_TEST_MODE") != "1")
        throw new InvalidDataException("Crash injection is allowed only in explicit test mode");
    var marker = Path.Combine(directory, "crash-fired-" + Convert.ToHexString(System.Security.Cryptography.SHA256.HashData(System.Text.Encoding.UTF8.GetBytes(eventId))));
    if (!File.Exists(marker)) {
        using(var file = new FileStream(marker, FileMode.CreateNew)) { file.WriteByte(1); file.Flush(true); }
        Environment.Exit(86);
    }
}
var openGaps = new Dictionary<string, long>();
var nextRepair = new Dictionary<string, DateTime>();
var repairBackoff = TimeSpan.FromSeconds(1);

void Publish(ProcessResult result, System.Diagnostics.Stopwatch timer) {
    var current = result.State;
    tickCounter.IncTo(current.Accepted); tradeCounter.IncTo(current.Trades); errorCounter.IncTo(current.Quarantined);
    duplicateCounter.IncTo(current.Duplicates); gapCounter.IncTo(current.Gaps);
    reorderedCounter.IncTo(current.OutOfOrder); staleCounter.IncTo(current.Stale);
    if (result.Outcome == "accepted") latency.Observe(Math.Max(0, Now() - result.Tick!.timestamp));
    processing.Observe(timer.Elapsed.TotalSeconds);
    if (result.StreamKey is { } key && current.Streams.TryGetValue(key, out var stream)) {
        if (stream.LastSequence < stream.MaxSeen) openGaps.TryAdd(key, System.Diagnostics.Stopwatch.GetTimestamp());
        else if (openGaps.Remove(key, out var opened))
            repairTime.Observe(System.Diagnostics.Stopwatch.GetElapsedTime(opened).TotalSeconds);
    }
    Console.WriteLine(JsonSerializer.Serialize(new { eventId=result.Tick?.event_id, symbol=result.Tick?.symbol,
        sequence=result.Tick?.sequence, transport=result.Transport, outcome=result.Outcome, simulatedBuy=result.Trade }));
}

ProcessResult Handle(string transport, string tickJson, Activity? span) {
    var timer = System.Diagnostics.Stopwatch.StartNew();
    var crashEvent = Environment.GetEnvironmentVariable("STRATEGY_CRASH_EVENT_ID");
    var crashBefore = Environment.GetEnvironmentVariable("STRATEGY_CRASH_BOUNDARY") == "before";
    Action? beforeCommit = null;
    if (crashBefore && crashEvent is not null) {
        try {
            using var document = JsonDocument.Parse(tickJson);
            if (document.RootElement.ValueKind == JsonValueKind.Object
                && document.RootElement.TryGetProperty("event_id", out var id) && id.GetString() == crashEvent)
                beforeCommit = () => CrashOnce(crashEvent);
        } catch(JsonException) { }
    }
    var result = store.Process(transport, tickJson, Now(), beforeCommit) with { Transport = transport };
    span?.SetTag("mdp.processing.outcome", result.Outcome);
    span?.SetTag("mdp.simulated_buy", result.Trade);
    Publish(result, timer);
    // Optional, explicit lab-only one-shot crash AFTER the SQLite commit.
    // The marker survives process restart.
    if (!crashBefore && crashEvent is not null && result.Tick?.event_id == crashEvent && result.Outcome == "accepted")
        CrashOnce(crashEvent);
    return result;
}

// Fetch every open gap back from the producer journal, oldest first. A gap
// that cannot be repaired keeps its symbol blocked: no signal is ever
// computed on an incomplete history.
void RepairGaps(Retransmitter retransmitter) {
    foreach (var (key, stream) in store.Read().Streams) {
        if (stream.LastSequence >= stream.MaxSeen) { nextRepair.Remove(key); continue; }
        if (nextRepair.TryGetValue(key, out var due) && due > DateTime.UtcNow) continue;
        while (!cts.IsCancellationRequested) {
            var current = store.Read().Streams[key];
            if (current.LastSequence >= current.MaxSeen) { nextRepair.Remove(key); break; }
            var first = current.LastSequence + 1;
            var last = Math.Min(current.MaxSeen, first + Retransmitter.MaxTicksPerRequest - 1);
            var fetched = retransmitter.Fetch(current.Symbol, current.StreamId, first, last);
            retransmitRequests.WithLabels(fetched.Label).Inc();
            if (fetched.Outcome != RetransmitOutcome.Ok) {
                // A retired stream or a range past retention will not heal by
                // retrying quickly; an operator has to act (see the runbook).
                nextRepair[key] = DateTime.UtcNow + (fetched.Outcome is RetransmitOutcome.UnknownStream or RetransmitOutcome.Gone
                    ? TimeSpan.FromSeconds(30) : repairBackoff);
                Console.Error.WriteLine(JsonSerializer.Serialize(new { component="retransmit", stream=key, first, last, outcome=fetched.Label }));
                break;
            }
            retransmitted.Inc(fetched.Ticks.Count);
            foreach (var tick in fetched.Ticks) Handle("retransmit", tick, null);
            if (store.Read().Streams[key].LastSequence < first) { nextRepair[key] = DateTime.UtcNow + repairBackoff; break; }
        }
    }
}

var receiverTask = Task.Factory.StartNew(() => {
    using var feed = new FeedSocket(feedGroup, feedPort, feedInterface, receiveBuffer, TimeSpan.FromMilliseconds(250));
    using var retransmitter = new Retransmitter(retransmitUrl, TimeSpan.FromSeconds(3));
    socketBuffer.Set(feed.ReceiveBufferBytes);
    Console.WriteLine(JsonSerializer.Serialize(new { component="feed", group=feedGroup.ToString(), port=feedPort,
        rcvbufBytes=feed.ReceiveBufferBytes, retransmit=string.IsNullOrWhiteSpace(retransmitUrl) ? "disabled" : retransmitUrl }));
    try {
        RepairGaps(retransmitter); // gaps persisted before a restart
        while (!cts.IsCancellationRequested) {
            var packet = feed.Receive();
            if (packet is { } datagram) {
                datagrams.Inc();
                if (datagram.Drops is { } drops) socketDrops.IncTo(drops);
                var bytes = datagram.Buffer.AsSpan(0, datagram.Length);
                if (!FeedDatagram.TryParse(bytes, out var envelope, out var reason)) {
                    var snapshot = store.RecordInvalid("multicast", reason, FeedDatagram.Printable(bytes), Now());
                    errorCounter.IncTo(snapshot.Quarantined);
                    Console.Error.WriteLine(JsonSerializer.Serialize(new { component="feed", outcome=reason }));
                    continue;
                }
                if (datagram.KernelRxNs > 0) {
                    var wire = (datagram.KernelRxNs - envelope!.SentAtNs) / 1e9;
                    if (wire < 0) negativeOneWay.Inc(); else oneWay.Observe(wire);
                    dispatch.Observe(Math.Max(0, (datagram.UserRxNs - datagram.KernelRxNs) / 1e9));
                }
                ActivityContext parentContext = default;
                if (tracingEnabled && envelope!.TraceParent is { Length: > 0 } traceparent)
                    ActivityContext.TryParse(traceparent, envelope.TraceState, out parentContext);
                using var span = tracingEnabled
                    ? activitySource.StartActivity("feed process tick", ActivityKind.Consumer, parentContext)
                    : null;
                span?.SetTag("messaging.system", "mdp.multicast");
                span?.SetTag("messaging.destination.name", $"{feedGroup}:{feedPort}");
                span?.SetTag("network.transport", "udp");
                var result = Handle("multicast", envelope!.TickJson, span);
                if (result.Outcome != "sequence-gap") continue;
            }
            RepairGaps(retransmitter);
        }
    }
    catch (OperationCanceledException) when (cts.IsCancellationRequested) { }
    catch (Exception error) {
        workerFailed = true; Environment.ExitCode = 1;
        Console.Error.WriteLine(JsonSerializer.Serialize(new { component="strategy", fatal=error.Message }));
        app.Lifetime.StopApplication();
    }
}, TaskCreationOptions.LongRunning);
app.Lifetime.ApplicationStopping.Register(() => cts.Cancel());
app.MapGet("/health", () => Results.Json(new { status=workerFailed ? "worker-failed" : "ok" }, statusCode:workerFailed ? 503 : 200));
app.MapGet("/state", (string? symbol) => GetState(symbol ?? "FAKE"));
app.MapGet("/ready", () => {
    var state = store.Read(); var now = Now();
    return Results.Json(new { status=state.Symbols.Values.All(s => !s.Blocked && TickRules.Fresh(s.Timestamp,now)) ? "ready" : "stale" },
        statusCode:!workerFailed && state.Symbols.Values.All(s => !s.Blocked && TickRules.Fresh(s.Timestamp,now)) ? 200 : 503);
});
app.MapGet("/integrity", () => Results.Json(store.Read()));
app.MapGet("/quarantine", (int? limit) => Results.Json(store.Quarantine(limit ?? 20)));
IResult GetState(string symbol) {
    var state = store.Read();
    if (!state.Symbols.TryGetValue(symbol, out var value)) return Results.NotFound(new { error="Unsupported simulated symbol" });
    var fresh = !workerFailed && !value.Blocked && TickRules.Fresh(value.Timestamp,Now());
    return Results.Json(new { status=fresh ? "ok" : value.Blocked ? "sequence-blocked" : "stale",
        lastPrice=value.LastPrice, lastSymbol=symbol, lastSource="market-data-python", timestamp=value.Timestamp,
        ageSeconds=value.Timestamp > 0 ? Math.Max(0,Now()-value.Timestamp) : (double?)null,
        lastLatencySeconds=value.Timestamp > 0 ? Math.Max(0,Now()-value.Timestamp) : (double?)null,
        processedTicks=value.ProcessedTicks, signal=value.Signal,
        allSymbolsFresh=state.Symbols.Values.All(s => !s.Blocked && TickRules.Fresh(s.Timestamp,Now())), eventId=value.EventId,
        streamId=value.StreamId, sequence=value.Sequence, sequenceBlocked=value.Blocked }, statusCode:fresh ? 200 : 503);
}
app.Use(async (context, next) => {
    var snapshot = store.Read();
    foreach(var (symbol, value) in snapshot.Symbols) {
        var age = value.Timestamp > 0 ? Math.Max(0,Now()-value.Timestamp) : double.PositiveInfinity;
        symbolAge.WithLabels(symbol).Set(age); blocked.WithLabels(symbol).Set(value.Blocked ? 1 : 0);
        symbolSequence.WithLabels(symbol).Set(value.Sequence);
        if(symbol == "FAKE") { lastAge.Set(age); lastPrice.Set((double)value.LastPrice); }
    }
    await next(context);
});
app.UseHttpMetrics(); app.MapMetrics("/metrics");
await app.RunAsync("http://0.0.0.0:7002");
await receiverTask;
return Environment.ExitCode;
