using System.Text.Json.Nodes;
using CnVolProtocol;

namespace CnVolTerminal;

public sealed class DeskPanelView : UserControl
{
    private readonly string _panelId;
    private readonly Label _heading;
    private readonly Button _detachButton;
    private readonly Dictionary<BufferedGrid, (string[] Headers, List<string[]> Rows)> _grids = new();
    private readonly List<BufferedGrid> _gridOrder = new();
    private BufferedGrid? _activeGrid;
    private HeatmapControl? _heat;
    private PolylineControl? _poly;
    private JsonObject? _lastProductView;
    private JsonNode? _lastRoot;
    private string _product = "SC";

    public event Action<DeskPanelView>? DetachRequested;
    public event Action<string, string>? DismissRequested;
    public event Action<string>? DrilldownRequested;

    public DeskPanelView(string panelId, string title, string[] mainHeaders, Action<string>? onProductSwitch = null)
    {
        _panelId = panelId;
        BackColor = UiTokens.Canvas;
        ForeColor = UiTokens.Ink;
        Font = UiTokens.Body;
        Dock = DockStyle.Fill;

        var root = new TableLayoutPanel { Dock = DockStyle.Fill, RowCount = 2, ColumnCount = 1, BackColor = UiTokens.Canvas, Padding = new Padding(12, 8, 12, 12) };
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 42));
        root.RowStyles.Add(new RowStyle(SizeType.Percent, 100));

        // Level-1 heading row with functional controls only (no notes, badges or endnotes).
        var top = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, RowCount = 1, BackColor = UiTokens.Canvas, Margin = new Padding(0) };
        top.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        top.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
        _heading = new Label { Text = title, AutoSize = false, Dock = DockStyle.Fill, ForeColor = UiTokens.Ink, Font = UiTokens.Heading, TextAlign = ContentAlignment.MiddleLeft, Margin = new Padding(2, 0, 8, 0) };
        var actions = new FlowLayoutPanel { AutoSize = true, FlowDirection = FlowDirection.RightToLeft, BackColor = UiTokens.Canvas, Margin = new Padding(0) };

        _detachButton = MakeButton("Detach", (_, _) => DetachRequested?.Invoke(this));
        actions.Controls.Add(_detachButton);
        if (panelId == "candidates")
        {
            var dismiss = MakeButton("Dismiss", (_, _) =>
            {
                if (_activeGrid is not null && _activeGrid.CurrentRow?.Index is int idx)
                {
                    if (idx >= 0 && idx < _grids[_activeGrid].Rows.Count && _lastRoot?["candidate_index"] is JsonArray ci && idx < ci.Count)
                    {
                        var prod = ci[idx]?["product"]?.ToString() ?? "";
                        DismissRequested?.Invoke(prod + "|" + (ci[idx]?["row"] as JsonArray)?[0]?.ToString(), prod);
                    }
                }
            });
            actions.Controls.Add(dismiss);
        }
        if (panelId == "greeks")
        {
            var drill = MakeButton("Drilldown", (_, _) => DrilldownRequested?.Invoke(_product));
            actions.Controls.Add(drill);
        }
        top.Controls.Add(_heading, 0, 0);
        top.Controls.Add(actions, 1, 0);
        root.Controls.Add(top, 0, 0);

        var body = new Panel { Dock = DockStyle.Fill, BackColor = UiTokens.Canvas, Margin = new Padding(0) };
        root.Controls.Add(body, 0, 1);
        Controls.Add(root);

        if (panelId == "vol")
        {
            // One supporting chart column and the tabular spine; layout explains without sub-captions.
            var split = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, RowCount = 1, BackColor = UiTokens.Canvas, Margin = new Padding(0) };
            split.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 58));
            split.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 42));
            var g = CreateGrid(mainHeaders);
            g.Margin = new Padding(0, 0, 8, 0);
            split.Controls.Add(g, 0, 0);
            var right = new TableLayoutPanel { Dock = DockStyle.Fill, RowCount = 2, BackColor = UiTokens.Canvas, Margin = new Padding(0) };
            right.RowStyles.Add(new RowStyle(SizeType.Percent, 52));
            right.RowStyles.Add(new RowStyle(SizeType.Percent, 48));
            _poly = new PolylineControl { Dock = DockStyle.Fill, Margin = new Padding(0, 0, 0, 4) };
            _heat = new HeatmapControl { Dock = DockStyle.Fill, Margin = new Padding(0, 4, 0, 0) };
            right.Controls.Add(_poly, 0, 0);
            right.Controls.Add(_heat, 0, 1);
            split.Controls.Add(right, 1, 0);
            body.Controls.Add(split);
        }
        else if (panelId == "greeks")
        {
            var layout = new TableLayoutPanel { Dock = DockStyle.Fill, RowCount = 3, BackColor = UiTokens.Canvas, Margin = new Padding(0) };
            for (int i = 0; i < 3; i++) layout.RowStyles.Add(new RowStyle(SizeType.Percent, i == 0 ? 22 : 39));
            var g0 = CreateGrid(mainHeaders.Take(5).ToArray()); g0.Margin = new Padding(0, 0, 0, 4);
            var g1 = CreateGrid(new[] { "Scenario", "Shock PnL" }); g1.Margin = new Padding(0, 4, 0, 4);
            var g2 = CreateGrid(new[] { "Expiry", "Delta", "Gamma", "Vega 1PCT", "Theta Day", "Rho 1PCT" }); g2.Margin = new Padding(0, 4, 0, 0);
            layout.Controls.Add(g0, 0, 0);
            layout.Controls.Add(g1, 0, 1);
            layout.Controls.Add(g2, 0, 2);
            body.Controls.Add(layout);
        }
        else if (panelId == "skew")
        {
            var split = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, RowCount = 1, BackColor = UiTokens.Canvas, Margin = new Padding(0) };
            split.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 70));
            split.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 30));
            var g = CreateGrid(mainHeaders); g.Margin = new Padding(0, 0, 8, 0);
            _poly = new PolylineControl { Dock = DockStyle.Fill };
            split.Controls.Add(g, 0, 0);
            split.Controls.Add(_poly, 1, 0);
            body.Controls.Add(split);
        }
        else
        {
            body.Controls.Add(CreateGrid(mainHeaders));
        }
    }

    private static Button MakeButton(string text, EventHandler handler)
    {
        var b = new Button
        {
            Text = text, AutoSize = true, Height = 32, Width = 86, FlatStyle = FlatStyle.Flat,
            BackColor = UiTokens.Toolbar, ForeColor = UiTokens.Ink, Font = UiTokens.ButtonFont,
            Margin = new Padding(4, 4, 0, 2), Cursor = Cursors.Hand, TabStop = true,
        };
        b.FlatAppearance.BorderColor = UiTokens.Rule;
        b.FlatAppearance.BorderSize = 1;
        b.GotFocus += (_, _) => b.FlatAppearance.BorderColor = UiTokens.Accent;
        b.LostFocus += (_, _) => b.FlatAppearance.BorderColor = UiTokens.Rule;
        b.Click += handler;
        return b;
    }

    private BufferedGrid CreateGrid(string[] headers)
    {
        var g = new BufferedGrid { Dock = DockStyle.Fill, Font = UiTokens.Body };
        g.SetData(headers, Array.Empty<string[]>());
        g.Enter += (_, _) => _activeGrid = g;
        g.MouseDown += (_, _) => _activeGrid = g;
        _grids[g] = (headers, new List<string[]>());
        _gridOrder.Add(g);
        _activeGrid ??= g;
        return g;
    }

    private static void Put(BufferedGrid grid, List<string[]> rows) => grid.SetData(grid.Headers, rows);

    public void Bind(string product, JsonNode root)
    {
        _product = product;
        _lastRoot = root;
        _lastProductView = root["products"]?[product] as JsonObject;
        var pv = _lastProductView?[_panelId] as JsonObject;
        switch (_panelId)
        {
            case "vol":
                Put(_gridOrder[0], PanelJson.Rows(pv));
                var lines = new List<JsonArray?>();
                if (pv?["chart"]?["polylines"] is JsonArray polys)
                    foreach (var item in polys) lines.Add(item?["points"] as JsonArray);
                _poly?.SetPolylines(lines);
                _heat?.SetCells(pv?["chart"]?["heatmap_cells"] as JsonArray);
                break;
            case "vrp":
            case "spread":
            case "structures":
                Put(_gridOrder[0], PanelJson.Rows(pv));
                break;
            case "skew":
                Put(_gridOrder[0], PanelJson.Rows(pv));
                var termLine = new List<JsonArray?>();
                if (pv?["chart"]?["term_polyline"] is JsonArray tp) termLine.Add(tp);
                _poly?.SetPolylines(termLine);
                break;
            case "greeks":
                Put(_gridOrder[0], PanelJson.Rows(pv));
                Put(_gridOrder[1], ReadArr(pv?["scenario_rows"]));
                Put(_gridOrder[2], ReadLadderRows(pv));
                break;
            case "candidates":
                Put(_gridOrder[0], ReadCandidateRows(root));
                break;
            case "health":
                Put(_gridOrder[0], PanelJson.RootRows(root, "health_rows"));
                break;
        }
    }

    private static List<string[]> ReadCandidateRows(JsonNode root)
    {
        var rows = new List<string[]>();
        if (root["candidate_index"] is JsonArray ci)
            foreach (var item in ci)
                if (item?["row"] is JsonArray a) rows.Add(a.Select(x => x?.ToString() ?? "").ToArray());
        return rows;
    }

    private static List<string[]> ReadArr(JsonNode? node)
    {
        var rows = new List<string[]>();
        if (node is JsonArray arr)
            foreach (var r in arr) if (r is JsonArray a) rows.Add(a.Select(x => x?.ToString() ?? "").ToArray());
        return rows;
    }

    private static List<string[]> ReadLadderRows(JsonObject? pv)
    {
        var rows = new List<string[]>();
        if (pv?["ladder"] is JsonArray arr)
            foreach (var o in arr)
                rows.Add(new[] { o?["expiry"]?.ToString() ?? "", S(o?["delta"]), S(o?["gamma"]), S(o?["vega"]), S(o?["theta"]), S(o?["rho"]) });
        return rows;
    }

    private static string S(JsonNode? n) => n is null ? "" : Convert.ToDouble(n.ToString()).ToString("0.####");

    public (string[] Headers, List<string[]> Rows) ActiveTable()
    {
        if (_activeGrid is not null && _grids.TryGetValue(_activeGrid, out var v)) return v;
        return _grids[_gridOrder[0]];
    }

    public double PaintP95()
    {
        var p = _grids.Count == 0 ? 0 : _gridOrder.Max(g => g.PaintP95);
        if (_heat is not null) p = Math.Max(p, _heat.PaintP95);
        if (_poly is not null) p = Math.Max(p, _poly.PaintP95);
        return p;
    }
}
