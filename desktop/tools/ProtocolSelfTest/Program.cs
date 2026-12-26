using System.Text.Json.Nodes;
using CnVolProtocol;

static void Check(bool cond, string name)
{
    if (!cond) { Console.Error.WriteLine("FAIL " + name); Environment.Exit(1); }
    Console.WriteLine("PASS " + name);
}

var snap = "{\"type\":\"snapshot\",\"seq\":10,\"view\":{\"products\":{\"SC\":{\"vol\":{\"rows\":[[\"a\",\"1\"]]},\"greeks\":{\"rows\":[[\"g\"]]}},\"CU\":{\"vol\":{\"rows\":[]}}}}}";
var r0 = ViewStateReducer.Apply(null, 0, snap);
Check(r0.Seq == 10 && r0.Dirty.Contains("*"), "snapshot applies");

var diff = "{\"type\":\"diff\",\"base_seq\":10,\"seq\":11,\"ops\":[{\"op\":\"replace\",\"path\":[\"products\",\"SC\",\"vol\",\"rows\"],\"value\":[[\"b\",\"2\"]]}]}";
var r1 = ViewStateReducer.Apply(r0.View, r0.Seq, diff);
Check(!r1.NeedsResync && r1.Seq == 11 && r1.Dirty.Count == 1 && r1.Dirty.Contains("vol"), "diff marks only dirty vol panel");
Check(r1.View["products"]!["SC"]!["vol"]!["rows"]![0]![0]!.ToString() == "b", "diff value applied");

var badBase = "{\"type\":\"diff\",\"base_seq\":9,\"seq\":12,\"ops\":[]}";
var r2 = ViewStateReducer.Apply(r1.View, r1.Seq, badBase);
Check(r2.NeedsResync, "sequence gap triggers resync");

var addOp = "{\"type\":\"diff\",\"base_seq\":11,\"seq\":13,\"ops\":[{\"op\":\"add\",\"path\":[\"products\",\"SC\",\"vol\",\"badges\"],\"value\":\"SABR Slice1\"}]}";
var r3 = ViewStateReducer.Apply(r1.View, r1.Seq, addOp);
Check(r3.View["products"]!["SC"]!["vol"]!["badges"]!.ToString() == "SABR Slice1", "add path creates missing node");

Check(ColourRules.DirectionColour("Bloomberg", 1).G > ColourRules.DirectionColour("Bloomberg", 1).R, "Bloomberg up green");
Check(ColourRules.DirectionColour("Chinese", 1).R > ColourRules.DirectionColour("Chinese", 1).G, "Chinese up red");
try { ColourRules.DirectionColour("Mixed", 1); Check(false, "mixed convention must throw"); } catch (ArgumentException) { Check(true, "mixed convention rejected"); }

Check(LabelRules.IsValidLabel("Vol Surface"), "valid label");
Check(!LabelRules.IsValidLabel("Vega (1%)") && !LabelRules.IsValidLabel("One Two Three Four"), "labels reject punctuation and over three words");

var paste = ExportRules.ToRangePaste(new[] { "A", "B" }, new[] { new[] { "1\t2", "x\ny" } });
Check(paste.StartsWith("A\tB\n") && paste.Contains("1 2\tx y"), "Bloomberg TSV paste sanitises delimiters");
var csv = ExportRules.ToCsv(new[] { "A" }, new[] { new[] { "a,b\"c" } });
Check(csv.Contains("\"a,b\"\"c\""), "CSV quote escaping");

var c1 = CommandParser.Parse("SURF CU");
Check(c1.LocalPanel == "vol" && c1.LocalProduct == "CU", "SURF mnemonic switches product locally");
Check(CommandParser.Parse("ADD CL").ServerJson is not null, "ADD command goes to async server validation");

var tracker = new PaintBudgetTracker(100);
for (int i = 1; i <= 100; i++) tracker.Record(i);
Check(Math.Abs(tracker.P95() - 95) < 0.01, "paint p95 computed correctly");

Console.WriteLine("ALL PROTOCOL SELF TESTS PASSED");

if (args.Length >= 1 && File.Exists(args[0]))
{
    var samples = new List<double>();
    var content = File.ReadAllText(args[0]);
    for (int i = 0; i < 100; i++)
    {
        var sw = System.Diagnostics.Stopwatch.StartNew();
        var parsed = JsonNode.Parse(content);
        sw.Stop();
        samples.Add(sw.Elapsed.TotalMilliseconds);
    }
    samples.Sort();
    var p95 = samples[94];
    Console.WriteLine($"Initial state JSON parse p95 ms = {p95:F3} (budget 2000)");
    if (p95 > 2000) { Console.Error.WriteLine("Cold state parse budget failed"); Environment.Exit(1); }
}
