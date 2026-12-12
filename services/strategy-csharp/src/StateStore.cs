using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.Data.Sqlite;

public sealed class SymbolState
{
    public decimal LastPrice { get; set; }
    public double Timestamp { get; set; }
    public long ProcessedTicks { get; set; }
    public string Signal { get; set; } = "WAIT";
    public string EventId { get; set; } = "";
    public string StreamId { get; set; } = "";
    public long Sequence { get; set; }
    public bool Blocked { get; set; }
}
public sealed class StreamState
{
    public string Symbol { get; set; } = "";
    public string Source { get; set; } = "";
    public string StreamId { get; set; } = "";
    // Contiguous prefix accepted; MaxSeen beyond it means a gap awaiting retransmission.
    public long LastSequence { get; set; }
    public long MaxSeen { get; set; }
}
public sealed class Snapshot
{
    public Dictionary<string, SymbolState> Symbols { get; set; } = new();
    public Dictionary<string, StreamState> Streams { get; set; } = new();
    public long Received { get; set; }
    public long Accepted { get; set; }
    public long Trades { get; set; }
    public long Duplicates { get; set; }
    public long OutOfOrder { get; set; }
    public long Gaps { get; set; }
    public long Quarantined { get; set; }
    public long Stale { get; set; }
}
public sealed record ProcessResult(string Outcome, Tick? Tick, bool Trade, Snapshot State, string? StreamKey = null, string? Transport = null);

// One active writer; the durable transaction contains application state, event
// ledger and quarantine. An HTTP reader never sees uncommitted state. There are
// no transport offsets: the event ledger makes any redelivery (multicast
// duplicate or retransmission) idempotent, and per-stream sequences find loss.
public sealed class StateStore : IDisposable
{
    private readonly SqliteConnection db;
    private readonly FileStream writerLease;
    private readonly object gate = new();
    private readonly HashSet<string> symbols;
    private Snapshot state;

    public StateStore(string directory, IEnumerable<string> configuredSymbols)
    {
        Directory.CreateDirectory(directory);
        writerLease = new FileStream(Path.Combine(directory, "writer.lock"), FileMode.OpenOrCreate,
            FileAccess.ReadWrite, FileShare.None);
        try
        {
            symbols = new HashSet<string>(configuredSymbols, StringComparer.Ordinal);
            db = new SqliteConnection(new SqliteConnectionStringBuilder {
                DataSource = Path.Combine(directory, "strategy.sqlite"), Pooling = false }.ToString());
            db.Open();
            Execute(null, "PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA busy_timeout=5000;");
            if (Scalar(null, "SELECT 1 FROM sqlite_master WHERE type='table' AND name='receipts'") is not null)
                throw new InvalidDataException("State directory was written by the Kafka-era engine; use a fresh STRATEGY_STATE_DIR");
            Execute(null, """
                CREATE TABLE IF NOT EXISTS checkpoint(id INTEGER PRIMARY KEY CHECK(id=1), state TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events(event_id TEXT PRIMARY KEY, payload_hash TEXT NOT NULL,
                    payload TEXT NOT NULL, signal TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS quarantine(id INTEGER PRIMARY KEY AUTOINCREMENT, transport TEXT NOT NULL,
                    reason TEXT NOT NULL, payload TEXT NOT NULL, received_at REAL NOT NULL);
                """);
            var saved = Scalar(null, "SELECT state FROM checkpoint WHERE id=1") as string;
            state = saved is null ? new Snapshot() : JsonSerializer.Deserialize<Snapshot>(saved)
                ?? throw new InvalidDataException("Checkpoint cannot be decoded");
            if (state.Symbols.Keys.Any(symbol => !symbols.Contains(symbol)))
                throw new InvalidDataException("Configured symbols no longer include checkpoint symbols");
            foreach (var symbol in symbols) state.Symbols.TryAdd(symbol, new SymbolState());
        }
        catch { writerLease.Dispose(); throw; }
    }

    private object? Scalar(SqliteTransaction? tx, string sql, params (string, object?)[] parameters)
    {
        using var command = db.CreateCommand(); command.Transaction = tx; command.CommandText = sql;
        foreach (var (key, value) in parameters) command.Parameters.AddWithValue(key, value ?? DBNull.Value);
        return command.ExecuteScalar();
    }
    private void Execute(SqliteTransaction? tx, string sql, params (string, object?)[] parameters)
    {
        using var command = db.CreateCommand(); command.Transaction = tx; command.CommandText = sql;
        foreach (var (key, value) in parameters) command.Parameters.AddWithValue(key, value ?? DBNull.Value);
        command.ExecuteNonQuery();
    }
    private static string Hash(string value) => Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(value)));
    private static Snapshot Copy(Snapshot value) => JsonSerializer.Deserialize<Snapshot>(JsonSerializer.Serialize(value))!;
    public Snapshot Read() { lock(gate) return Copy(state); }

    private const int MaxQuarantinedPayload = 4096;
    private void Quarantine(SqliteTransaction tx, Snapshot next, string transport, string reason, string payload, double now)
    {
        next.Quarantined++;
        Execute(tx, "INSERT INTO quarantine(transport,reason,payload,received_at) VALUES ($t,$reason,$payload,$now)",
            ("$t", transport), ("$reason", reason),
            ("$payload", payload.Length > MaxQuarantinedPayload ? payload[..MaxQuarantinedPayload] : payload), ("$now", now));
    }
    private void Checkpoint(SqliteTransaction tx, Snapshot next, Action? beforeCommit)
    {
        Execute(tx, "INSERT INTO checkpoint VALUES (1,$state) ON CONFLICT(id) DO UPDATE SET state=excluded.state",
            ("$state", JsonSerializer.Serialize(next)));
        beforeCommit?.Invoke(); // Crash/rollback seam used by the contract tests.
        tx.Commit();
        state = next;
    }

    // A datagram whose envelope cannot be read never reaches Process.
    public Snapshot RecordInvalid(string transport, string reason, string payload, double now)
    {
        lock(gate)
        {
            using var tx = db.BeginTransaction();
            var next = Copy(state);
            next.Received++;
            Quarantine(tx, next, transport, reason, payload, now);
            Checkpoint(tx, next, null);
            return Copy(state);
        }
    }

    public ProcessResult Process(string transport, string payload, double now, Action? beforeCommit = null)
    {
        lock(gate)
        {
            using var tx = db.BeginTransaction();
            var next = Copy(state);
            next.Received++;
            Tick? tick = null;
            string? streamKey = null;
            var outcome = "accepted";
            var trade = false;
            try
            {
                tick = JsonSerializer.Deserialize<Tick>(payload);
                TickRules.Validate(tick, now, symbols);
                streamKey = $"{tick!.source}:{tick.stream_id}:{tick.symbol}";
                if (!next.Streams.TryGetValue(streamKey, out var stream))
                    next.Streams[streamKey] = stream = new StreamState {
                        Symbol = tick.symbol, Source = tick.source, StreamId = tick.stream_id };
                var symbol = next.Symbols[tick.symbol];
                tick = tick with { price = decimal.Parse(tick.price.ToString("G29", System.Globalization.CultureInfo.InvariantCulture), System.Globalization.CultureInfo.InvariantCulture) };
                var canonical = JsonSerializer.Serialize(tick);
                var acceptedHash = Scalar(tx, "SELECT payload_hash FROM events WHERE event_id=$id", ("$id", tick.event_id)) as string;
                if (tick.sequence < stream.LastSequence) next.OutOfOrder++;
                if (acceptedHash is not null)
                {
                    if (acceptedHash != Hash(canonical)) outcome = "event-id-conflict";
                    else { outcome = "duplicate"; next.Duplicates++; }
                }
                else if (tick.sequence <= stream.LastSequence) outcome = "out-of-order";
                else if (tick.sequence != stream.LastSequence + 1)
                {
                    // Not accepted and not quarantined: the tick is inside the
                    // range the engine will fetch back by retransmission. Only
                    // the datagram that opens a gap counts as a new gap.
                    outcome = "sequence-gap";
                    if (stream.MaxSeen <= stream.LastSequence) next.Gaps++;
                    stream.MaxSeen = Math.Max(stream.MaxSeen, tick.sequence);
                    symbol.Blocked = true; symbol.Signal = "BLOCKED";
                }
                else if (tick.timestamp < symbol.Timestamp) outcome = "timestamp-regression";
                else
                {
                    stream.LastSequence = tick.sequence;
                    stream.MaxSeen = Math.Max(stream.MaxSeen, tick.sequence);
                    symbol.Blocked = next.Streams.Values.Any(s => s.Symbol == tick.symbol && s.LastSequence < s.MaxSeen);
                    var fresh = TickRules.Fresh(tick.timestamp, now);
                    var signal = !fresh ? "STALE" : symbol.Blocked ? "BLOCKED" : TickRules.Signal(symbol.LastPrice, tick.price);
                    trade = signal == "BUY";
                    if (trade) next.Trades++;
                    if (!fresh) next.Stale++;
                    next.Accepted++; symbol.ProcessedTicks++;
                    symbol.LastPrice = tick.price; symbol.Timestamp = tick.timestamp;
                    symbol.EventId = tick.event_id; symbol.StreamId = tick.stream_id;
                    symbol.Sequence = tick.sequence; symbol.Signal = signal;
                    Execute(tx, "INSERT INTO events VALUES ($id,$hash,$payload,$signal)",
                        ("$id", tick.event_id), ("$hash", Hash(canonical)), ("$payload", canonical), ("$signal", signal));
                }
            }
            catch (JsonException) { outcome = "invalid-tick"; }
            if (outcome is not "accepted" and not "duplicate" and not "sequence-gap")
                Quarantine(tx, next, transport, outcome, payload, now);
            Checkpoint(tx, next, beforeCommit);
            return new ProcessResult(outcome, tick, trade, Copy(state), streamKey);
        }
    }

    public object[] Quarantine(int limit)
    {
        lock(gate)
        {
            using var cmd = db.CreateCommand();
            cmd.CommandText = "SELECT transport,reason,payload,received_at FROM quarantine ORDER BY id DESC LIMIT $n";
            cmd.Parameters.AddWithValue("$n", Math.Clamp(limit, 1, 100));
            using var reader = cmd.ExecuteReader(); var rows = new List<object>();
            while(reader.Read()) rows.Add(new { transport=reader.GetString(0), reason=reader.GetString(1),
                payload=reader.GetString(2), receivedAt=reader.GetDouble(3) });
            return rows.ToArray();
        }
    }
    public void Dispose() { lock(gate) { db.Dispose(); writerLease.Dispose(); } }
}
