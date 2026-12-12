using System.Net;
using System.Text;
using System.Text.Json;

// feed-v1 envelope (contracts/feed-v1.schema.json). The tick inside stays a
// raw JSON string so StateStore validates exactly the bytes the producer sent.
public sealed record FeedDatagram(long SentAtNs, string TickJson, string? TraceParent, string? TraceState)
{
    public static bool TryParse(ReadOnlySpan<byte> payload, out FeedDatagram? datagram, out string reason)
    {
        datagram = null; reason = "invalid-datagram";
        try
        {
            using var document = JsonDocument.Parse(payload.ToArray());
            var root = document.RootElement;
            if (root.ValueKind != JsonValueKind.Object) return false;
            if (!root.TryGetProperty("feed_version", out var version) || version.ValueKind != JsonValueKind.Number
                || !version.TryGetInt32(out var number) || number != 1)
            { reason = "unsupported-feed-version"; return false; }
            if (!root.TryGetProperty("sent_at_ns", out var sent) || sent.ValueKind != JsonValueKind.Number
                || !sent.TryGetInt64(out var sentAt) || sentAt <= 0) return false;
            if (!root.TryGetProperty("tick", out var tick) || tick.ValueKind != JsonValueKind.Object) return false;
            string? Text(string name) => root.TryGetProperty(name, out var value) && value.ValueKind == JsonValueKind.String
                ? value.GetString() : null;
            datagram = new FeedDatagram(sentAt, tick.GetRawText(), Text("traceparent"), Text("tracestate"));
            return true;
        }
        catch (JsonException) { return false; }
    }

    public static string Printable(ReadOnlySpan<byte> payload) =>
        new UTF8Encoding(false, false).GetString(payload);
}

public enum RetransmitOutcome { Ok, UnknownStream, Gone, NotYetSequenced, Error, Disabled }

public sealed record RetransmitResult(RetransmitOutcome Outcome, IReadOnlyList<string> Ticks)
{
    public string Label => Outcome switch {
        RetransmitOutcome.Ok => "ok", RetransmitOutcome.UnknownStream => "unknown-stream",
        RetransmitOutcome.Gone => "gone", RetransmitOutcome.NotYetSequenced => "not-yet-sequenced",
        RetransmitOutcome.Disabled => "disabled", _ => "error" };
}

// Gap repair over HTTP from the producer's journal (TCP, so a repair is
// either complete and ordered or an error: never another silent loss).
public sealed class Retransmitter : IDisposable
{
    public const int MaxTicksPerRequest = 1000;
    private readonly HttpClient? client;

    public Retransmitter(string? baseUrl, TimeSpan timeout)
    {
        if (!string.IsNullOrWhiteSpace(baseUrl))
            client = new HttpClient { BaseAddress = new Uri(baseUrl), Timeout = timeout };
    }

    public RetransmitResult Fetch(string symbol, string streamId, long first, long last)
    {
        if (client is null) return new(RetransmitOutcome.Disabled, Array.Empty<string>());
        try
        {
            var path = $"/retransmit?symbol={Uri.EscapeDataString(symbol)}&stream_id={Uri.EscapeDataString(streamId)}&from={first}&to={last}";
            using var response = client.Send(new HttpRequestMessage(HttpMethod.Get, path));
            var outcome = response.StatusCode switch {
                HttpStatusCode.OK => RetransmitOutcome.Ok,
                HttpStatusCode.Conflict => RetransmitOutcome.UnknownStream,
                HttpStatusCode.Gone => RetransmitOutcome.Gone,
                HttpStatusCode.RequestedRangeNotSatisfiable => RetransmitOutcome.NotYetSequenced,
                _ => RetransmitOutcome.Error };
            if (outcome != RetransmitOutcome.Ok) return new(outcome, Array.Empty<string>());
            using var stream = response.Content.ReadAsStream();
            using var document = JsonDocument.Parse(stream);
            var ticks = document.RootElement.GetProperty("ticks").EnumerateArray().Select(t => t.GetRawText()).ToList();
            return ticks.Count == last - first + 1 ? new(RetransmitOutcome.Ok, ticks) : new(RetransmitOutcome.Error, Array.Empty<string>());
        }
        catch (Exception error) when (error is HttpRequestException or TaskCanceledException or JsonException
                                          or KeyNotFoundException or InvalidOperationException or IOException)
        {
            return new(RetransmitOutcome.Error, Array.Empty<string>());
        }
    }

    public void Dispose() => client?.Dispose();
}
