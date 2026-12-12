using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.Json;
using Xunit;

public class TickRulesTests
{
    static readonly string Stream = "00000000000000000000000000000001";
    static readonly HashSet<string> Symbols = new() { "FAKE", "FAKE2", "FAKE3" };
    static Tick Tick(long sequence, decimal price=100m, string symbol="FAKE", double timestamp=999) =>
        new(1, Stream, $"{Stream}:{symbol}:{sequence}", sequence, symbol, price, "market-data-python", timestamp);
    static string Payload(Tick tick) => JsonSerializer.Serialize(tick);
    static string DirectoryPath() => Path.Combine(Path.GetTempPath(), "strategy-test-" + Guid.NewGuid().ToString("N"));

    [Theory]
    [InlineData(0,100,"HOLD")]
    [InlineData(100,100.1,"HOLD")]
    [InlineData(100,100.2,"BUY")]
    [InlineData(100,99,"HOLD")]
    public void SignalBoundary(double previous, double current, string expected) =>
        Assert.Equal(expected, TickRules.Signal((decimal)previous,(decimal)current));
    [Theory]
    [InlineData(990,false)] [InlineData(991,true)] [InlineData(1002,true)] [InlineData(1003,false)]
    public void FreshnessBoundary(double timestamp, bool expected) => Assert.Equal(expected, TickRules.Fresh(timestamp,1000));
    [Fact]
    public void RejectInvalidContractAndIdentity()
    {
        Assert.Throws<JsonException>(() => TickRules.Validate(null,1000,Symbols));
        foreach(var invalid in new[] { Tick(0), Tick(1,-1), Tick(1,timestamp:1003), Tick(1) with { schema_version=2 },
            Tick(1) with { event_id="forged" }, Tick(1) with { stream_id="bad" }, Tick(1,symbol:"OTHER") })
            Assert.Throws<JsonException>(() => TickRules.Validate(invalid,1000,Symbols));
    }
    [Fact]
    public void DuplicateAndLateDuplicateDoNotCreateTrades()
    {
        using var store = new StateStore(DirectoryPath(),Symbols);
        var first=Payload(Tick(1)); var second=Payload(Tick(2,100.2m));
        store.Process("multicast",first,1000);
        store.Process("multicast",second,1000);
        store.Process("multicast",second,1000);
        store.Process("multicast",first,1000);
        var state=store.Read();
        Assert.Equal(2,state.Accepted); Assert.Equal(1,state.Trades);
        Assert.Equal(2,state.Duplicates); Assert.Equal(1,state.OutOfOrder);
    }
    [Fact]
    public void GapBlocksSignalsUntilMissingPrefixIsReplayed()
    {
        using var store = new StateStore(DirectoryPath(),Symbols);
        store.Process("multicast",Payload(Tick(1)),1000);
        var gap=store.Process("multicast",Payload(Tick(4,104)),1000);
        Assert.Equal("sequence-gap",gap.Outcome); Assert.True(gap.State.Symbols["FAKE"].Blocked);
        store.Process("multicast",Payload(Tick(2,102)),1000);
        store.Process("multicast",Payload(Tick(3,103)),1000);
        Assert.Equal(0,store.Read().Trades);
        var recovered=store.Process("multicast",Payload(Tick(4,104)),1000);
        Assert.False(recovered.State.Symbols["FAKE"].Blocked); Assert.True(recovered.Trade);
        // Gap datagrams are refetched by retransmission, not quarantined.
        Assert.Empty(store.Quarantine(100)); Assert.Equal(1, recovered.State.Gaps);
    }
    [Fact]
    public void StaleTicksUpdateAnalyticalStateButCannotBuy()
    {
        using var store = new StateStore(DirectoryPath(),Symbols);
        store.Process("multicast",Payload(Tick(1,timestamp:970)),1000);
        var stale=store.Process("multicast",Payload(Tick(2,102,timestamp:971)),1000);
        Assert.Equal("STALE",stale.State.Symbols["FAKE"].Signal); Assert.Equal(0,stale.State.Trades);
        var fresh=store.Process("multicast",Payload(Tick(3,103)),1000);
        Assert.True(fresh.Trade); Assert.Equal(2,fresh.State.Stale);
    }
    [Fact]
    public void MalformedTicksAndDatagramsAreDurablyQuarantined()
    {
        var path=DirectoryPath();
        using(var store=new StateStore(path,Symbols)) {
            Assert.Equal("invalid-tick",store.Process("multicast","not-json",1000).Outcome);
            Assert.Equal("invalid-tick",store.Process("multicast",Payload(Tick(1,symbol:"OTHER")),1000).Outcome);
            store.RecordInvalid("multicast","invalid-datagram","\u0000garbage",1000);
        }
        using(var reopened=new StateStore(path,Symbols)) {
            Assert.Equal(3,reopened.Read().Quarantined); Assert.Equal(3,reopened.Read().Received);
            Assert.Equal(3,reopened.Quarantine(100).Length);
            Assert.Equal("accepted",reopened.Process("multicast",Payload(Tick(1)),1000).Outcome);
        }
    }
    [Fact]
    public void CrashBeforeCheckpointRollsBackState()
    {
        var path=DirectoryPath(); var payload=Payload(Tick(1));
        using(var store=new StateStore(path,Symbols)) {
            Assert.Throws<IOException>(() => store.Process("multicast",payload,1000,
                () => throw new IOException("crash before commit")));
            Assert.Equal(0,store.Read().Accepted); Assert.Equal(0,store.Read().Received);
        }
        using(var recovered=new StateStore(path,Symbols)) {
            recovered.Process("multicast",payload,1000);
            Assert.Equal(1,recovered.Read().Accepted);
        }
    }
    [Fact]
    public void RedeliveryAfterCrashIsASuppressedDuplicate()
    {
        var path=DirectoryPath(); var payload=Payload(Tick(1)); var next=Payload(Tick(2,100.2m));
        using(var store=new StateStore(path,Symbols)) { store.Process("multicast",payload,1000); store.Process("multicast",next,1000); }
        using(var recovered=new StateStore(path,Symbols)) {
            // The same tick arriving again (late multicast copy or a repair
            // overlapping what was already accepted) cannot trade twice.
            Assert.Equal("duplicate",recovered.Process("retransmit",next,1000).Outcome);
            Assert.Equal("duplicate",recovered.Process("multicast",payload,1000).Outcome);
            Assert.Equal(2,recovered.Read().Accepted); Assert.Equal(1,recovered.Read().Trades);
            Assert.Equal("event-id-conflict",recovered.Process("multicast",Payload(Tick(1,999)),1000).Outcome);
            Assert.Equal(100.2m,recovered.Read().Symbols["FAKE"].LastPrice);
        }
    }
    [Fact]
    public void EventIdConflictCannotPoisonPrice()
    {
        using var store=new StateStore(DirectoryPath(),Symbols);
        store.Process("multicast",Payload(Tick(1)),1000);
        Assert.Equal("event-id-conflict",store.Process("multicast",Payload(Tick(1,999)),1000).Outcome);
        Assert.Equal(100,store.Read().Symbols["FAKE"].LastPrice);
    }
    [Fact]
    public void OnlyTheDatagramThatOpensAGapCountsAsAGap()
    {
        using var store=new StateStore(DirectoryPath(),Symbols);
        store.Process("multicast",Payload(Tick(1)),1000);
        Assert.Equal("sequence-gap",store.Process("multicast",Payload(Tick(3,103)),1000).Outcome);
        Assert.Equal("sequence-gap",store.Process("multicast",Payload(Tick(4,104)),1000).Outcome);
        var stream=store.Read().Streams.Values.Single(s => s.Symbol=="FAKE");
        Assert.Equal(1,store.Read().Gaps); Assert.Equal(1,stream.LastSequence); Assert.Equal(4,stream.MaxSeen);
        Assert.Equal(Stream,stream.StreamId); Assert.Equal("market-data-python",stream.Source);
        // A retransmitted range closes it; the sequence head then matches MaxSeen.
        foreach(var sequence in new long[] { 2, 3, 4 }) store.Process("retransmit",Payload(Tick(sequence,100+sequence)),1000);
        Assert.False(store.Read().Symbols["FAKE"].Blocked);
        Assert.Equal(4,store.Read().Accepted); Assert.Equal(0,store.Read().Quarantined);
    }
    [Fact]
    public void KafkaEraStateDirectoryIsRefused()
    {
        var path=DirectoryPath(); Directory.CreateDirectory(path);
        using(var connection=new Microsoft.Data.Sqlite.SqliteConnection($"Data Source={Path.Combine(path,"strategy.sqlite")};Pooling=False")) {
            connection.Open(); using var command=connection.CreateCommand();
            command.CommandText="CREATE TABLE receipts(topic TEXT)"; command.ExecuteNonQuery();
        }
        Assert.Throws<InvalidDataException>(() => new StateStore(path,Symbols));
    }
    [Theory]
    [InlineData("{\"feed_version\":1,\"sent_at_ns\":5,\"tick\":{\"a\":1}}", true, "")]
    [InlineData("{\"feed_version\":2,\"sent_at_ns\":5,\"tick\":{}}", false, "unsupported-feed-version")]
    [InlineData("{\"feed_version\":1,\"sent_at_ns\":0,\"tick\":{}}", false, "invalid-datagram")]
    [InlineData("{\"feed_version\":1,\"sent_at_ns\":5,\"tick\":null}", false, "invalid-datagram")]
    [InlineData("not-json", false, "invalid-datagram")]
    [InlineData("null", false, "invalid-datagram")]
    public void FeedEnvelopeIsValidatedBeforeTheTick(string raw, bool valid, string reason)
    {
        var parsed=FeedDatagram.TryParse(System.Text.Encoding.UTF8.GetBytes(raw), out var datagram, out var why);
        Assert.Equal(valid,parsed);
        if (valid) { Assert.Equal(5,datagram!.SentAtNs); Assert.Equal("{\"a\":1}",datagram.TickJson); }
        else Assert.Equal(reason,why);
    }
    [Fact]
    public void DisabledRetransmitterNeverReportsSuccess() =>
        Assert.Equal(RetransmitOutcome.Disabled, new Retransmitter("", TimeSpan.FromSeconds(1)).Fetch("FAKE",Stream,1,2).Outcome);
    [Fact]
    public void SymbolsHaveIndependentPricesAndSequences()
    {
        using var store=new StateStore(DirectoryPath(),Symbols);
        store.Process("multicast",Payload(Tick(1)),1000);
        store.Process("multicast",Payload(Tick(1,900,"FAKE2")),1000);
        Assert.Equal(0,store.Read().Trades);
        Assert.Equal(1,store.Read().Symbols["FAKE2"].ProcessedTicks);
    }
}
