using System.Text.Json;

public static class ReplayRunner
{
    public static int Run(string[] args)
    {
        string Arg(string key) => args[Array.IndexOf(args, key) + 1];
        var fixture = Arg("--replay");
        var directory = Arg("--state-dir");
        var clock = double.Parse(Arg("--clock"), System.Globalization.CultureInfo.InvariantCulture);
        if (!double.IsFinite(clock) || clock <= 0) throw new InvalidDataException("Replay clock must be finite and positive");
        using var store = new StateStore(directory, new[] { "FAKE", "FAKE2", "FAKE3" });
        var crashBoundary = args.Contains("--crash-boundary") ? Arg("--crash-boundary") : null;
        // Zero-based fixture row at which to crash, before or after its checkpoint.
        var crashRow = args.Contains("--crash-at") ? long.Parse(Arg("--crash-at")) : -1;
        if (crashBoundary is not null && crashBoundary is not "before" and not "after")
            throw new ArgumentException("Crash boundary must be before or after");
        void CrashOnce() {
            var marker = Path.Combine(directory, "replay-crash-fired");
            if (!File.Exists(marker)) {
                using(var file = new FileStream(marker, FileMode.CreateNew)) { file.WriteByte(1); file.Flush(true); }
                Environment.Exit(86);
            }
        }
        // Received counts rows committed durably (it moves in the same SQLite
        // transaction as the rest of the state), so a rerun resumes exactly
        // after the last committed row, like a feed handler asking for
        // retransmission from its own checkpoint. A crash before a row's
        // commit therefore redelivers that row; one after it does not.
        // --redeliver-all ignores the cursor to prove that full redelivery
        // only moves duplicate counters.
        var resumeAt = args.Contains("--redeliver-all") ? 0 : store.Read().Received;
        long row = 0;
        foreach (var line in File.ReadLines(fixture).Where(line => !string.IsNullOrWhiteSpace(line)))
        {
            if (row < resumeAt) { row++; continue; }
            using var document = JsonDocument.Parse(line); var record = document.RootElement;
            Action? beforeCommit = crashBoundary == "before" && row == crashRow ? CrashOnce : null;
            store.Process(record.GetProperty("transport").GetString()!, record.GetProperty("payload").GetString()!, clock, beforeCommit);
            if (crashBoundary == "after" && row == crashRow) CrashOnce();
            row++;
        }
        Console.WriteLine(JsonSerializer.Serialize(store.Read()));
        return 0;
    }
}
