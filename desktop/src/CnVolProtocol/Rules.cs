using System.Text;
using System.Text.Json;

namespace CnVolProtocol;

public readonly record struct Rgb(int R, int G, int B);

public static class ColourRules
{
    public static Rgb DirectionColour(string convention, double change)
    {
        return convention switch
        {
            "Bloomberg" => change >= 0 ? new Rgb(27, 122, 75) : new Rgb(179, 58, 58),
            "Chinese" => change >= 0 ? new Rgb(179, 58, 58) : new Rgb(27, 122, 75),
            _ => throw new ArgumentException($"Unknown colour convention {convention}", nameof(convention))
        };
    }
}

public static class LabelRules
{
    public static bool IsValidLabel(string? label)
    {
        if (string.IsNullOrWhiteSpace(label)) return false;
        var words = label.Trim().Split(' ', StringSplitOptions.RemoveEmptyEntries);
        if (words.Length > 3) return false;
        foreach (var ch in label)
            if (!char.IsLetterOrDigit(ch) && ch != ' ') return false;
        return true;
    }
}

public static class ExportRules
{
    public static string ToRangePaste(IReadOnlyList<string> headers, IReadOnlyList<IReadOnlyList<string>> rows)
    {
        static string Clean(string? s) => (s ?? "").Replace('\t', ' ').Replace('\r', ' ').Replace('\n', ' ');
        var sb = new StringBuilder();
        sb.Append(string.Join("\t", headers.Select(Clean))).Append('\n');
        foreach (var row in rows) sb.Append(string.Join("\t", row.Select(Clean))).Append('\n');
        return sb.ToString();
    }

    public static string ToCsv(IReadOnlyList<string> headers, IReadOnlyList<IReadOnlyList<string>> rows)
    {
        static string Q(string? s)
        {
            var v = s ?? "";
            return (v.Contains(',') || v.Contains('"') || v.Contains('\n') || v.Contains('\r')) ? "\"" + v.Replace("\"", "\"\"") + "\"" : v;
        }
        var sb = new StringBuilder();
        sb.AppendLine(string.Join(",", headers.Select(Q)));
        foreach (var row in rows) sb.AppendLine(string.Join(",", row.Select(Q)));
        return sb.ToString();
    }
}

public sealed record CommandIntent(string? LocalPanel, string? LocalProduct, string? ServerJson, string LocalNotice);

public static class CommandParser
{
    public static readonly IReadOnlyDictionary<string, string> PanelMnemonics = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase)
    {
        ["SURF"] = "vol", ["VOL"] = "vol", ["VRP"] = "vrp", ["SKEW"] = "skew", ["SPRD"] = "spread",
        ["GREEKS"] = "greeks", ["STR"] = "structures", ["CAND"] = "candidates", ["HLTH"] = "health",
        ["HEALTH"] = "health", ["GUIDE"] = "guide"
    };

    public static CommandIntent Parse(string? input)
    {
        var text = (input ?? "").Trim();
        if (text.Length == 0) return new CommandIntent(null, null, null, "Empty command");
        var parts = text.Split(' ', StringSplitOptions.RemoveEmptyEntries);
        var head = parts[0].ToUpperInvariant();
        if (PanelMnemonics.TryGetValue(head, out var panel))
        {
            var prod = parts.Length > 1 ? parts[1].ToUpperInvariant() : null;
            return new CommandIntent(panel, prod, null, "Panel switched");
        }
        if (head is "ADD" or "DEL" or "RUN")
        {
            if (parts.Length < 2 && head != "RUN")
                return new CommandIntent(null, null, null, "Ticker required");
            var val = parts.Length >= 2 ? parts[1].ToUpperInvariant() : "";
            string payload = head switch
            {
                "ADD" => JsonSerializer.Serialize(new { type = "ticker", action = "add", value = val }),
                "DEL" => JsonSerializer.Serialize(new { type = "ticker", action = "remove", value = val }),
                _ => JsonSerializer.Serialize(new { type = "command", value = string.IsNullOrEmpty(val) ? "RUN" : $"RUN {val}" })
            };
            return new CommandIntent(null, null, payload, "Command sent");
        }
        if (head is "SAVE" or "RECALL" && parts.Length >= 2)
        {
            var payload = head == "SAVE"
                ? JsonSerializer.Serialize(new { type = "spread_save", name = parts[1], product = parts.Length > 2 ? parts[2].ToUpperInvariant() : null, pairs = Array.Empty<object>() })
                : JsonSerializer.Serialize(new { type = "spread_recall", name = parts[1] });
            return new CommandIntent(null, null, payload, "Spread command sent");
        }
        if (head.All(char.IsLetter) && head.Length <= 3)
        {
            return new CommandIntent(null, head, null, "Product selected");
        }
        return new CommandIntent(null, null, null, "Unknown mnemonic");
    }

    private static Dictionary<string, object?> ToDict(object extra) => new() { ["command"] = extra.ToString() };
}

public sealed class PaintBudgetTracker
{
    private readonly Queue<double> _samples = new();
    private readonly object _sync = new();
    private readonly int _capacity;

    public PaintBudgetTracker(int capacity = 300) => _capacity = capacity;

    public void Record(double milliseconds)
    {
        lock (_sync)
        {
            _samples.Enqueue(milliseconds);
            while (_samples.Count > _capacity) _samples.Dequeue();
        }
    }

    public double P95()
    {
        double[] copy;
        lock (_sync) copy = _samples.ToArray();
        if (copy.Length == 0) return 0.0;
        Array.Sort(copy);
        var idx = (int)Math.Ceiling(0.95 * copy.Length) - 1;
        return copy[Math.Clamp(idx, 0, copy.Length - 1)];
    }
}
