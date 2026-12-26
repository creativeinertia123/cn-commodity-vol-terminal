using System.Text.Json;
using System.Text.Json.Nodes;

namespace CnVolProtocol;

public sealed record ReductionResult(JsonNode View, long Seq, bool NeedsResync, IReadOnlySet<string> Dirty);

public static class ViewStateReducer
{
    public static ReductionResult Apply(JsonNode? currentView, long currentSeq, string rawMessage)
    {
        var msg = JsonNode.Parse(rawMessage) as JsonObject;
        if (msg is null) return new ReductionResult(currentView?.DeepClone() ?? new JsonObject(), currentSeq, true, new HashSet<string>());
        var type = msg["type"]?.GetValue<string>();
        if (type == "snapshot")
        {
            var view = msg["view"]?.DeepClone() ?? new JsonObject();
            var seq = msg["seq"]?.GetValue<long>() ?? 0;
            return new ReductionResult(view, seq, false, new HashSet<string> { "*" });
        }
        if (type != "diff")
        {
            return new ReductionResult(currentView?.DeepClone() ?? new JsonObject(), currentSeq, false, new HashSet<string>());
        }
        var baseSeq = msg["base_seq"]?.GetValue<long>() ?? -1;
        var newSeq = msg["seq"]?.GetValue<long>() ?? currentSeq;
        if (currentView is null || baseSeq != currentSeq)
        {
            return new ReductionResult(currentView?.DeepClone() ?? new JsonObject(), currentSeq, true, new HashSet<string>());
        }
        var next = currentView.DeepClone() as JsonObject ?? new JsonObject();
        var dirty = new HashSet<string>();
        if (msg["ops"] is JsonArray ops)
        {
            foreach (var item in ops)
            {
                if (item is not JsonObject op) continue;
                var opKind = op["op"]?.GetValue<string>() ?? "replace";
                var path = ReadPath(op["path"] as JsonArray);
                if (path.Count == 0) continue;
                dirty.Add(DirtyKey(path));
                if (opKind == "remove") RemoveAt(next, path);
                else SetAt(next, path, op["value"]?.DeepClone());
            }
        }
        return new ReductionResult(next, newSeq, false, dirty);
    }

    private static List<string> ReadPath(JsonArray? arr)
    {
        var result = new List<string>();
        if (arr is null) return result;
        foreach (var n in arr) result.Add(n?.ToString() ?? "");
        return result;
    }

    private static string DirtyKey(IReadOnlyList<string> path)
    {
        if (path.Count >= 3 && path[0] == "products") return path[2];
        return "global";
    }

    private static JsonNode? EnsureChild(JsonNode node, string key, bool nextIsIndex)
    {
        if (node is JsonObject obj)
        {
            if (obj[key] is null)
                obj[key] = nextIsIndex ? new JsonArray() : new JsonObject();
            return obj[key];
        }
        if (node is JsonArray arr && int.TryParse(key, out var idx) && idx >= 0)
        {
            while (arr.Count <= idx) arr.Add(null);
            arr[idx] ??= nextIsIndex ? new JsonArray() : new JsonObject();
            return arr[idx];
        }
        return null;
    }

    private static void SetAt(JsonObject root, IReadOnlyList<string> path, JsonNode? value)
    {
        JsonNode cur = root;
        for (int i = 0; i < path.Count - 1; i++)
        {
            var nextChild = EnsureChild(cur, path[i], int.TryParse(path[i + 1], out _));
            if (nextChild is null) return;
            cur = nextChild;
        }
        var leaf = path[^1];
        if (cur is JsonObject obj) obj[leaf] = value;
        else if (cur is JsonArray arr && int.TryParse(leaf, out var idx) && idx >= 0)
        {
            if (idx < arr.Count) arr[idx] = value; else arr.Add(value);
        }
    }

    private static void RemoveAt(JsonObject root, IReadOnlyList<string> path)
    {
        JsonNode? cur = root;
        for (int i = 0; i < path.Count - 1 && cur is not null; i++) cur = EnsureChild(cur, path[i], false);
        var leaf = path[^1];
        if (cur is JsonObject obj) obj.Remove(leaf);
        else if (cur is JsonArray arr && int.TryParse(leaf, out var idx) && idx >= 0 && idx < arr.Count) arr.RemoveAt(idx);
    }
}
