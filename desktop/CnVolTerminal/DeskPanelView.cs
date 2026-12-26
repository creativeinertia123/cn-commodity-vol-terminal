using System.Text.Json.Nodes;
using CnVolProtocol;

namespace CnVolTerminal;

public sealed class DeskPanelView : UserControl
{
    private readonly string _panelId;
    private readonly Label _noteLabel;
    private readonly Button _detachButton;
    private readonly Button? _dismissButton;
    private readonly Button? _drillButton;
    private readonly Dictionary<BufferedGrid, (string[] Headers, List<string[]> Rows)> _grids = new();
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
        BackColor = Color.FromArgb(12, 16, 20);
        ForeColor = Color.Gainsboro;
        Dock = DockStyle.Fill;

        var root = new TableLayoutPanel { Dock = DockStyle.Fill, RowCount = 2, ColumnCount = 1, BackColor = BackColor };
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 34));
        root.RowStyles.Add(new RowStyle(SizeType.Percent, 100));

        var top = new Panel { Dock = DockStyle.Fill, BackColor = Color.FromArgb(20, 28, 36) };
        _noteLabel = new Label { Text = title, AutoSize = false, Dock = DockStyle.Left, Width = 680, ForeColor = Color.FromArgb(255, 190, 70), Font = new Font("Consolas", 9f, FontStyle.Bold), TextAlign = ContentAlignment.MiddleLeft };
        _detachButton = MakeButton("Detach", (_, _) => DetachRequested?.Invoke(this));
        _detachButton.Dock = DockStyle.Right;
        top.Controls.Add(_noteLabel);
        top.Controls.Add(_detachButton);

        if (panelId == "candidates")
        {
            _dismissButton = MakeButton("Dismiss", (_, _) =>
            {
                if (_activeGrid is not null && _activeGrid.CurrentRow?.Index is int idx)
                {
                    var rows = _grids[_activeGrid].Rows;
                    if (idx >= 0 && idx < rows.Count && _lastRoot?["candidate_index"] is JsonArray ci && idx < ci.Count)
                    {
                        var prod = ci[idx]?["product"]?.ToString() ?? "";
                        DismissRequested?.Invoke(prod + "|" + (ci[idx]?["row"] as JsonArray)?[0]?.ToString(), prod);
                    }
                }
            });
            _dismissButton.Dock = DockStyle.Right;
            top.Controls.Add(_dismissButton);
        }
        if (panelId == "greeks")
        {
            _drillButton = MakeButton("Drilldown", (_, _) => DrilldownRequested?.Invoke(_product));
            _drillButton.Dock = DockStyle.Right;
            top.Controls.Add(_drillButton);
        }
        root.Controls.Add(top, 0, 0);
        var body = new Panel { Dock = DockStyle.Fill, BackColor = BackColor };
        root.Controls.Add(body, 0, 1);
        Controls.Add(root);

        if (panelId == "vol")
        {
            var split = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, RowCount = 1, BackColor = BackColor };
            split.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 62));
            split.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 38));
            split.Controls.Add(WrapGrid("Smile Table", mainHeaders), 0, 0);
            var right = new TableLayoutPanel { Dock = DockStyle.Fill, RowCount = 2, BackColor = BackColor };
            right.RowStyles.Add(new RowStyle(SizeType.Percent, 50));
            right.RowStyles.Add(new RowStyle(SizeType.Percent, 50));
            _poly = new PolylineControl { Dock = DockStyle.Fill };
            _heat = new HeatmapControl { Dock = DockStyle.Fill };
            right.Controls.Add(WrapCaption("Smile Lines", _poly), 0, 0);
            right.Controls.Add(WrapCaption("Heatmap Cells", _heat), 0, 1);
            split.Controls.Add(right, 1, 0);
            body.Controls.Add(split);
        }
        else if (panelId == "greeks")
        {
            var layout = new TableLayoutPanel { Dock = DockStyle.Fill, RowCount = 3, BackColor = BackColor };
            for (int i = 0; i < 3; i++) layout.RowStyles.Add(new RowStyle(SizeType.Percent, i == 0 ? 24 : 38));
            layout.Controls.Add(WrapGrid("Net Greeks", mainHeaders.Take(5).ToArray()), 0, 0);
            layout.Controls.Add(WrapGrid("Scenario Shock", new[] { "Scenario", "Shock PnL" }), 0, 1);
            layout.Controls.Add(WrapGrid("Expiry Ladder", new[] { "Expiry", "Delta", "Gamma", "Vega 1PCT", "Theta Day", "Rho 1PCT" }), 0, 2);
            body.Controls.Add(layout);
        }
        else if (panelId == "skew")
        {
            var split = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, RowCount = 1, BackColor = BackColor };
            split.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 70));
            split.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 30));
            split.Controls.Add(WrapGrid("Skew Table", mainHeaders), 0, 0);
            _poly = new PolylineControl { Dock = DockStyle.Fill };
            split.Controls.Add(WrapCaption("Term Curve", _poly), 1, 0);
            body.Controls.Add(split);
        }
        else
        {
            body.Controls.Add(CreateGrid(title, mainHeaders));
        }
    }

    private static Button MakeButton(string text, EventHandler handler)
    {
        var b = new Button { Text = text, Width = 88, BackColor = Color.FromArgb(36, 50, 64), ForeColor = Color.FromArgb(255, 200, 90), FlatStyle = FlatStyle.Flat, Font = new Font("Consolas", 9f), Margin = new Padding(2) };
        b.FlatAppearance.BorderColor = Color.FromArgb(70, 90, 110);
        b.Click += handler;
        return b;
    }

    private BufferedGrid CreateGrid(string caption, string[] headers)
    {
        var g = new BufferedGrid { Dock = DockStyle.Fill };
        g.SetData(headers, Array.Empty<string[]>());
        g.Enter += (_, _) => _activeGrid = g;
        g.MouseDown += (_, _) => _activeGrid = g;
        _grids[g] = (headers, new List<string[]>());
        _activeGrid ??= g;
        return g;
    }

    private Control WrapGrid(string caption, string[] headers) => WrapCaption(caption, CreateGrid(caption, headers));

    private static Control WrapCaption(string caption, Control child)
    {
        if (!LabelRules.IsValidLabel(caption)) throw new ArgumentException(caption);
        var panel = new Panel { Dock = DockStyle.Fill, BackColor = Color.FromArgb(12, 16, 20) };
        var lbl = new Label { Text = caption, Dock = DockStyle.Top, Height = 22, ForeColor = Color.FromArgb(255, 190, 70), Font = new Font("Consolas", 9f, FontStyle.Bold), TextAlign = ContentAlignment.MiddleLeft };
        child.Dock = DockStyle.Fill;
        panel.Controls.Add(child);
        panel.Controls.Add(lbl);
        return panel;
    }

    private void Put(BufferedGrid grid, IReadOnlyList<string[]> rows)
    {
        _grids[grid] = (grid.Headers, rows.ToList());
        grid.SetData(grid.Headers, rows);
    }

    private BufferedGrid FindGrid(string caption)
    {
        foreach (var kv in _grids) if (kv.Value.Headers.Length > 0 && kv.Key.Parent is Panel p) { }
        return _grids.Keys.ElementAt(caption == "Scenario Shock" ? 1 : caption == "Expiry Ladder" ? 2 : 0);
    }

    public void Bind(string product, JsonNode root)
    {
        _product = product;
        _lastRoot = root;
        _lastProductView = root["products"]?[product] as JsonObject;
        var pv = _lastProductView?[_panelId] as JsonObject;
        switch (_panelId)
        {
            case "vol":
                Put(_grids.Keys.First(), PanelJson.Rows(pv));
                var lines = new List<JsonArray?>();
                if (pv?["chart"]?["polylines"] is JsonArray polys)
                    foreach (var item in polys) lines.Add(item?["points"] as JsonArray);
                _poly?.SetPolylines(lines);
                _heat?.SetCells(pv?["chart"]?["heatmap_cells"] as JsonArray);
                _noteLabel.Text = ($"{pv?["badges"]} Seam {pv?["seam"]} {pv?["stale_badge"]}").Replace('-', ' ');
                break;
            case "vrp": Put(_grids.Keys.First(), PanelJson.Rows(pv)); break;
            case "skew":
                Put(_grids.Keys.First(), PanelJson.Rows(pv));
                var termLine = new List<JsonArray?>();
                if (pv?["chart"]?["term_polyline"] is JsonArray tp) termLine.Add(tp);
                _poly?.SetPolylines(termLine);
                _noteLabel.Text = pv?["rows"] is JsonArray { Count: > 0 } r0 ? "" : "No data";
                break;
            case "spread":
                Put(_grids.Keys.First(), PanelJson.Rows(pv));
                _noteLabel.Text = $"Curve {pv?["term"]} {pv?["roll"]}";
                break;
            case "greeks":
                Put(_grids.Keys.ElementAt(0), PanelJson.Rows(pv));
                Put(_grids.Keys.ElementAt(1), ReadScenarioRows(pv));
                Put(_grids.Keys.ElementAt(2), ReadLadderRows(pv));
                break;
            case "structures":
                Put(_grids.Keys.First(), PanelJson.Rows(pv));
                break;
            case "candidates":
                if (_panelId == "candidates" && root["candidate_index"] is JsonArray ci)
                {
                    var rows = new List<string[]>();
                    foreach (var item in ci)
                        if (item?["row"] is JsonArray a) rows.Add(a.Select(x => x?.ToString() ?? "").ToArray());
                    Put(_grids.Keys.First(), rows);
                }
                break;
        }
    }

    private static List<string[]> ReadScenarioRows(JsonObject? pv)
    {
        var rows = new List<string[]>();
        if (pv?["scenario_rows"] is JsonArray arr)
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
        var first = _grids.First();
        return first.Value;
    }

    public double PaintP95() => _grids.Count == 0 ? 0 : _grids.Keys.Max(g => g.PaintP95);
}
