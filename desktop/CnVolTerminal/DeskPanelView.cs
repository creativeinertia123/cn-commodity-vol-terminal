using System.Drawing;
using System.Text.Json.Nodes;
using CnVolProtocol;

namespace CnVolTerminal;

public sealed class DeskPanelView : UserControl
{
    private readonly string _panelId;
    private readonly Label _heading;
    private readonly Label _context;
    private readonly List<BufferedGrid> _gridOrder = new();
    private BufferedGrid? _activeGrid;
    private PlotlyChartView? _chart;
    private ComboBox? _modelBox;
    private TextBox? _noteBox;
    private JsonObject? _volChartNode;
    private JsonObject? _skewChartNode;
    private JsonObject? _greeksChartNode;
    private JsonObject? _lastProductView;
    private JsonNode? _lastRoot;
    private string _product = "SC";
    private string _selectedExpiry = "";
    private string _greeksView = "cum_pnl";
    private readonly List<Button> _greeksButtons = new();
    private bool _loading;
    private bool _suppressModel;

    private static readonly (string Id, string Label)[] GreeksViews =
    {
        ("cum_pnl", "Cumulative PnL"), ("price", "Price Path"), ("delta", "Delta Position"),
        ("gamma", "Gamma"), ("vega", "Vega"), ("theta", "Theta"),
    };

    public event Action<string>? DrilldownRequested;
    public event Action<string>? ExpiryChanged;
    public event Action<string>? ModelChanged;

    public DragGrip DragHandle { get; }

    public DeskPanelView(string panelId, string title, string[] mainHeaders, Action<string>? onProductSwitch = null)
    {
        _panelId = panelId;
        BackColor = UiTokens.Canvas;
        ForeColor = UiTokens.Ink;
        Font = UiTokens.Body;
        Dock = DockStyle.Fill;

        var root = new TableLayoutPanel { Dock = DockStyle.Fill, RowCount = 3, ColumnCount = 1, BackColor = UiTokens.Canvas, Padding = new Padding(12, 8, 12, 12) };
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 44));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, panelId == "greeks" || panelId == "skew" ? 24 : 0));
        root.RowStyles.Add(new RowStyle(SizeType.Percent, 100));

        // Level-1 heading row with functional controls only (no notes, badges or endnotes).
        var top = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 3, RowCount = 1, BackColor = UiTokens.Canvas, Margin = new Padding(0) };
        top.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 24));
        top.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        top.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
        DragHandle = new DragGrip { Anchor = AnchorStyles.Left | AnchorStyles.Top, Margin = new Padding(0, 6, 4, 0) };
        _heading = new Label { Text = title, AutoSize = false, Dock = DockStyle.Fill, ForeColor = UiTokens.Ink, Font = UiTokens.Heading, TextAlign = ContentAlignment.MiddleLeft, Margin = new Padding(2, 0, 8, 0) };
        var actions = new FlowLayoutPanel { AutoSize = true, AutoSizeMode = AutoSizeMode.GrowAndShrink, WrapContents = false, FlowDirection = FlowDirection.RightToLeft, BackColor = UiTokens.Canvas, Margin = new Padding(0) };

        if (panelId == "vol")
        {
            _modelBox = new ComboBox
            {
                Width = 210, Height = 30, DropDownStyle = ComboBoxStyle.DropDownList,
                BackColor = UiTokens.Surface, ForeColor = UiTokens.Ink, Font = UiTokens.Body,
                Margin = new Padding(4, 5, 0, 2), AccessibleName = "Vol model"
            };
            _modelBox.Items.AddRange(new object[] { "AUTO", "SABR", "SVI", "BLACK", "BLACK_SCHOLES", "BLACK_SCHOLES_MERTON", "HESTON", "PDE", "FOURIER", "BINOMIAL" });
            _modelBox.SelectedIndex = 0;
            _modelBox.SelectedIndexChanged += (_, _) =>
            {
                if (_suppressModel) return;
                if (_modelBox.SelectedItem is string m && m.Length > 0) ModelChanged?.Invoke(m);
            };
            actions.Controls.Add(_modelBox);
        }
        top.Controls.Add(DragHandle, 0, 0);
        top.Controls.Add(_heading, 1, 0);
        top.Controls.Add(actions, 2, 0);
        root.Controls.Add(top, 0, 0);

        _context = new Label
        {
            Dock = DockStyle.Fill, AutoSize = false, ForeColor = UiTokens.Muted, Font = UiTokens.Body,
            TextAlign = ContentAlignment.MiddleLeft, Margin = new Padding(0),
        };
        root.Controls.Add(_context, 0, 1);

        var body = new Panel { Dock = DockStyle.Fill, BackColor = UiTokens.Canvas, Margin = new Padding(0) };
        root.Controls.Add(body, 0, 2);
        Controls.Add(root);

        if (panelId == "vol")
        {
            // Expiry table and merged VRP table on the left drive the Plotly smile and surface heatmap on the right.
            var split = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, RowCount = 1, BackColor = UiTokens.Canvas, Margin = new Padding(0) };
            split.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 54));
            split.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 46));
            var left = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 1, RowCount = 2, BackColor = UiTokens.Canvas, Margin = new Padding(0) };
            left.RowStyles.Add(new RowStyle(SizeType.Percent, 66));
            left.RowStyles.Add(new RowStyle(SizeType.Percent, 34));
            var g = CreateGrid(mainHeaders);
            g.Margin = new Padding(0, 0, 8, 0);
            g.RowActivated += OnGridRowActivated;
            var gv = CreateGrid(new[] { "ATM 30D", "ATM 60D", "ATM 90D", "RV 30D", "VRP 30D" });
            gv.Margin = new Padding(0, 6, 8, 0);
            left.Controls.Add(g, 0, 0);
            left.Controls.Add(gv, 0, 1);
            split.Controls.Add(left, 0, 0);
            _chart = new PlotlyChartView("vol") { Margin = new Padding(0) };
            split.Controls.Add(_chart, 1, 0);
            body.Controls.Add(split);
        }
        else if (panelId == "greeks")
        {
            // Sidebar lists the DeltaLab Greek charts; the main area keeps the hedge summary, daily grid and chart.
            var outer = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, RowCount = 1, BackColor = UiTokens.Canvas, Margin = new Padding(0) };
            outer.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 150));
            outer.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            var side = new FlowLayoutPanel
            {
                Dock = DockStyle.Fill, FlowDirection = FlowDirection.TopDown, WrapContents = false,
                BackColor = UiTokens.Toolbar, Padding = new Padding(6, 6, 6, 6), Margin = new Padding(0, 0, 8, 0),
            };
            side.Controls.Add(new Label
            {
                Text = "Greeks charts", AutoSize = false, Width = 128, Height = 26, ForeColor = UiTokens.Muted,
                Font = UiTokens.TableHead, TextAlign = ContentAlignment.MiddleLeft, Margin = new Padding(2, 0, 0, 4),
            });
            foreach (var (viewId, label) in GreeksViews)
            {
                var b = new Button
                {
                    Text = label, Width = 128, Height = 32, FlatStyle = FlatStyle.Flat, TextAlign = ContentAlignment.MiddleLeft,
                    Padding = new Padding(8, 0, 0, 0), BackColor = UiTokens.Toolbar, ForeColor = UiTokens.Ink,
                    Font = UiTokens.ButtonFont, Cursor = Cursors.Hand, Margin = new Padding(0, 2, 0, 0),
                };
                b.FlatAppearance.BorderSize = 0;
                b.FlatAppearance.MouseOverBackColor = UiTokens.TabHover;
                string captured = viewId;
                b.Click += (_, _) => SelectGreeksView(captured);
                _greeksButtons.Add(b);
                side.Controls.Add(b);
            }
            var layout = new TableLayoutPanel { Dock = DockStyle.Fill, RowCount = 2, ColumnCount = 1, BackColor = UiTokens.Canvas, Margin = new Padding(0) };
            layout.RowStyles.Add(new RowStyle(SizeType.Absolute, 170));
            layout.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            var g0 = CreateGrid(mainHeaders);
            g0.Margin = new Padding(0, 0, 0, 4);
            var lower = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, RowCount = 1, BackColor = UiTokens.Canvas, Margin = new Padding(0) };
            lower.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 52));
            lower.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 48));
            var g1 = CreateGrid(new[] { "Date", "Spot", "Option Value", "Delta", "Hedge Position", "Cum PnL" });
            g1.Margin = new Padding(0, 4, 8, 0);
            _chart = new PlotlyChartView("greeks") { Margin = new Padding(0, 4, 0, 0) };
            lower.Controls.Add(g1, 0, 0);
            lower.Controls.Add(_chart, 1, 0);
            layout.Controls.Add(g0, 0, 0);
            layout.Controls.Add(lower, 0, 1);
            outer.Controls.Add(side, 0, 0);
            outer.Controls.Add(layout, 1, 0);
            body.Controls.Add(outer);
            SelectGreeksView(_greeksView);
        }
        else if (panelId == "skew")
        {
            var split = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, RowCount = 1, BackColor = UiTokens.Canvas, Margin = new Padding(0) };
            split.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 46));
            split.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 54));
            var left = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 1, RowCount = 2, BackColor = UiTokens.Canvas, Margin = new Padding(0, 0, 8, 0) };
            left.RowStyles.Add(new RowStyle(SizeType.Percent, 52));
            left.RowStyles.Add(new RowStyle(SizeType.Percent, 48));
            var g = CreateGrid(mainHeaders);
            g.Margin = new Padding(0);
            _noteBox = new TextBox
            {
                Dock = DockStyle.Fill, Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Vertical,
                BackColor = UiTokens.Surface, ForeColor = UiTokens.Ink, Font = UiTokens.Body,
                BorderStyle = BorderStyle.FixedSingle, Margin = new Padding(0, 6, 0, 0),
            };
            left.Controls.Add(g, 0, 0);
            left.Controls.Add(_noteBox, 0, 1);
            _chart = new PlotlyChartView("skew") { Margin = new Padding(0) };
            split.Controls.Add(left, 0, 0);
            split.Controls.Add(_chart, 1, 0);
            body.Controls.Add(split);
        }
        else
        {
            body.Controls.Add(CreateGrid(mainHeaders));
        }
    }

    private void SelectGreeksView(string viewId)
    {
        _greeksView = viewId;
        for (int i = 0; i < _greeksButtons.Count && i < GreeksViews.Length; i++)
        {
            bool on = GreeksViews[i].Id == viewId;
            var b = _greeksButtons[i];
            b.BackColor = on ? UiTokens.Surface : UiTokens.Toolbar;
            b.ForeColor = on ? UiTokens.Accent : UiTokens.Ink;
            b.Font = on ? UiTokens.TableStrong : UiTokens.ButtonFont;
        }
        PushCharts();
    }

    private BufferedGrid CreateGrid(string[] headers)
    {
        var g = new BufferedGrid { Font = UiTokens.Body };
        g.SetData(headers, Array.Empty<string[]>());
        g.Enter += (_, _) => _activeGrid = g;
        g.MouseDown += (_, _) => _activeGrid = g;
        _gridOrder.Add(g);
        _activeGrid ??= g;
        return g;
    }

    private static void Put(BufferedGrid grid, List<string[]> rows) => grid.SetData(grid.Headers, rows);

    private void OnGridRowActivated(string key)
    {
        if (_loading) return;
        if (key == _selectedExpiry) return;
        _selectedExpiry = key;
        PushCharts();
        ExpiryChanged?.Invoke(key);
    }

    public void SetSelectedExpiry(string expiry)
    {
        if (string.IsNullOrEmpty(expiry) || expiry == _selectedExpiry) return;
        _selectedExpiry = expiry;
        _loading = true;
        try
        {
            if (_panelId == "vol" && _gridOrder.Count > 0)
                _gridOrder[0].SelectFirstColumnValue(expiry);
        }
        finally { _loading = false; }
        PushCharts();
    }

    public void Bind(string product, JsonNode root, string notice = "", string selectedExpiry = "")
    {
        _product = product;
        _lastRoot = root;
        _lastProductView = root["products"]?[product] as JsonObject;
        var pv = _lastProductView?[_panelId] as JsonObject;
        if (!string.IsNullOrEmpty(selectedExpiry)) _selectedExpiry = selectedExpiry;
        string emptyTitle = "", emptyDetail = "";
        bool globalPanel = _panelId is "health" or "candidates" or "basis";
        if (_lastProductView is null && !globalPanel)
        {
            emptyTitle = $"No calibrated state for {product}";
            emptyDetail = string.IsNullOrWhiteSpace(notice) ? "Pick a verified product or press F5 to run the watchlist." : notice;
        }
        else if (_lastProductView is not null && pv is null && !globalPanel)
        {
            emptyTitle = $"No {_heading.Text} data for {product}";
            emptyDetail = notice;
        }
        else if (_lastProductView is null && globalPanel)
        {
            emptyTitle = "No rows yet";
            emptyDetail = string.IsNullOrWhiteSpace(notice) ? "Press F5 to run the watchlist." : notice;
        }
        if (_panelId == "greeks" && pv is not null && pv["ok"] is JsonValue okv && !okv.GetValue<bool>())
        {
            emptyTitle = "No hedge backtest for " + product;
            emptyDetail = pv["error"]?.ToString() ?? notice;
        }
        foreach (var grid in _gridOrder) grid.SetEmptyState(emptyTitle, emptyDetail);

        _loading = true;
        string defaultChosen = "";
        try
        {
            switch (_panelId)
            {
                case "vol":
                    Put(_gridOrder[0], PanelJson.Rows(pv));
                    if (_gridOrder.Count > 1) Put(_gridOrder[1], ReadArr(pv?["vrp_rows"]));
                    _volChartNode = pv?["chart"] as JsonObject;
                    SyncModelBox(pv?["models"] as JsonArray, pv?["model_choice"]?.ToString() ?? "AUTO", pv is not null);
                    var rows = _gridOrder[0].DataRows;
                    if (rows.Count > 0)
                    {
                        bool found = false;
                        if (!string.IsNullOrEmpty(_selectedExpiry))
                            for (int i = 0; i < rows.Count; i++)
                                if (rows[i].Length > 0 && rows[i][0] == _selectedExpiry) { found = true; break; }
                        string expiry = found ? _selectedExpiry : (rows[0].Length > 0 ? rows[0][0] : "");
                        if (!found) defaultChosen = expiry;
                        _selectedExpiry = expiry;
                        _gridOrder[0].SelectFirstColumnValue(expiry);
                    }
                    break;
                case "spread":
                    Put(_gridOrder[0], PanelJson.Rows(pv));
                    break;
                case "skew":
                    Put(_gridOrder[0], PanelJson.Rows(pv));
                    if (_noteBox is not null) _noteBox.Text = pv?["note"]?.ToString() ?? "";
                    _skewChartNode = pv?["chart"] as JsonObject;
                    break;
                case "greeks":
                    Put(_gridOrder[0], PanelJson.Rows(pv));
                    Put(_gridOrder[1], ReadArr(pv?["daily_rows"]));
                    _greeksChartNode = pv?["chart"] as JsonObject;
                    _context.Text = pv?["context"]?.ToString() ?? "";
                    break;
                case "candidates":
                    Put(_gridOrder[0], ReadCandidateRows(root));
                    break;
                case "health":
                    Put(_gridOrder[0], PanelJson.RootRows(root, "health_rows"));
                    break;
                case "basis":
                    Put(_gridOrder[0], PanelJson.RootRows(root, "basis_rows"));
                    break;
            }
        }
        finally { _loading = false; }
        PushCharts();
        if (!string.IsNullOrEmpty(defaultChosen) && defaultChosen != selectedExpiry)
            ExpiryChanged?.Invoke(defaultChosen);
    }

    private void SyncModelBox(JsonArray? models, string current, bool hasData)
    {
        if (_modelBox is null) return;
        _suppressModel = true;
        try
        {
            if (models is not null && models.Count > 0)
            {
                var list = models.Select(x => x?.ToString() ?? "").Where(s => s.Length > 0).ToList();
                if (list.Count > 0 && (_modelBox.Items.Count != list.Count || list.Where((s, i) => (_modelBox.Items[i] as string) != s).Any()))
                {
                    _modelBox.Items.Clear();
                    foreach (var m in list) _modelBox.Items.Add(m);
                }
            }
            if (hasData)
            {
                _modelBox.Enabled = true;
                var idx = _modelBox.Items.IndexOf(current);
                if (idx >= 0 && _modelBox.SelectedIndex != idx) _modelBox.SelectedIndex = idx;
            }
            else
            {
                _modelBox.Enabled = false;
            }
        }
        finally { _suppressModel = false; }
    }

    private void PushCharts()
    {
        if (_chart is null) return;
        if (_panelId == "vol")
            _chart.SetPayload(BuildVolPayload(_volChartNode, _selectedExpiry));
        else if (_panelId == "skew")
            _chart.SetPayload(BuildSkewPayload(_skewChartNode, _selectedExpiry));
        else if (_panelId == "greeks")
            _chart.SetPayload(BuildGreeksPayload(_greeksChartNode, _greeksView));
    }

    private static string BuildVolPayload(JsonObject? chartNode, string selectedExpiry)
    {
        var slices = new JsonArray();
        if (chartNode?["polylines"] is JsonArray polys)
        {
            foreach (var p in polys)
            {
                if (p is not JsonObject po) continue;
                var strikes = new JsonArray();
                var ivs = new JsonArray();
                if (po["points"] is JsonArray pts)
                {
                    foreach (var pt in pts)
                    {
                        if (pt is not JsonArray a || a.Count < 2) continue;
                        strikes.Add(a[0]?.DeepClone());
                        double iv = 0.0;
                        try { iv = a[1]?.GetValue<double>() ?? 0.0; } catch { }
                        ivs.Add(Math.Round(iv * 100.0, 3));
                    }
                }
                slices.Add(new JsonObject
                {
                    ["expiry"] = po["expiry"]?.ToString() ?? "",
                    ["model"] = po["model"]?.ToString() ?? "",
                    ["strikes"] = strikes,
                    ["ivs"] = ivs,
                });
            }
        }
        var heatX = new JsonArray();
        var heatY = new JsonArray();
        var heatZ = new JsonArray();
        if (chartNode?["heatmap_columns"] is JsonArray cols)
            foreach (var c in cols) heatX.Add(c?.DeepClone());
        if (chartNode?["heatmap_rows"] is JsonArray rows)
        {
            foreach (var r in rows)
            {
                if (r is not JsonObject ro) continue;
                heatY.Add(ro["label"]?.ToString() ?? ro["expiry"]?.ToString() ?? "");
                var zr = new JsonArray();
                if (ro["values"] is JsonArray vals)
                {
                    foreach (var v in vals)
                    {
                        double iv = 0.0;
                        try { iv = v?.GetValue<double>() ?? 0.0; } catch { }
                        zr.Add(Math.Round(iv * 100.0, 3));
                    }
                }
                heatZ.Add(zr);
            }
        }
        var root = new JsonObject
        {
            ["selected"] = selectedExpiry,
            ["slices"] = slices,
            ["heat"] = new JsonObject { ["x"] = heatX, ["y"] = heatY, ["z"] = heatZ },
            ["theme"] = ThemeJson(),
        };
        return root.ToJsonString();
    }

    private static string BuildSkewPayload(JsonObject? chartNode, string selectedExpiry)
    {
        var points = new JsonArray();
        if (chartNode?["term_points"] is JsonArray arr)
        {
            foreach (var item in arr)
            {
                if (item is not JsonObject o) continue;
                points.Add(new JsonObject
                {
                    ["expiry"] = o["expiry"]?.ToString() ?? "",
                    ["tenor_days"] = o["tenor_days"]?.DeepClone(),
                    ["skew_vol_pts"] = o["skew_vol_pts"]?.DeepClone(),
                    ["atm_iv"] = o["atm_iv"]?.DeepClone(),
                    ["model"] = o["model"]?.ToString() ?? "",
                });
            }
        }
        var root = new JsonObject
        {
            ["selected"] = selectedExpiry,
            ["term_points"] = points,
            ["term_label"] = chartNode?["term_label"]?.ToString() ?? "",
            ["theme"] = ThemeJson(),
        };
        return root.ToJsonString();
    }

    private static string BuildGreeksPayload(JsonObject? chartNode, string view)
    {
        var root = new JsonObject
        {
            ["chart"] = chartNode?.DeepClone() ?? new JsonObject(),
            ["view"] = view,
            ["theme"] = ThemeJson(),
        };
        return root.ToJsonString();
    }

    private static JsonObject ThemeJson()
    {
        var series = new JsonArray();
        foreach (var c in UiTokens.SeriesPalette) series.Add(ColorTranslator.ToHtml(c));
        return new JsonObject
        {
            ["surface"] = ColorTranslator.ToHtml(UiTokens.Surface),
            ["ink"] = ColorTranslator.ToHtml(UiTokens.Ink),
            ["muted"] = ColorTranslator.ToHtml(UiTokens.Muted),
            ["grid"] = ColorTranslator.ToHtml(UiTokens.Rule),
            ["accent"] = ColorTranslator.ToHtml(UiTokens.Accent),
            ["series"] = series,
        };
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

    public (string[] Headers, List<string[]> Rows) ActiveTable()
    {
        if (_activeGrid is not null) return (_activeGrid.Headers, _activeGrid.DataRows.ToList());
        return (_gridOrder[0].Headers, _gridOrder[0].DataRows.ToList());
    }

    public double PaintP95()
    {
        var p = _gridOrder.Count == 0 ? 0 : _gridOrder.Max(g => g.PaintP95);
        if (_chart is not null) p = Math.Max(p, _chart.PaintP95);
        return p;
    }

    public double ForceSettlePaint()
    {
        var p = PaintP95();
        if (p > 0) return p;
        try
        {
            var grid = _gridOrder.FirstOrDefault(g => !g.IsDisposed && g.Visible && g.Width > 0 && g.Height > 0);
            if (grid is not null)
            {
                grid.Refresh();
                Application.DoEvents();
                p = grid.PaintP95;
            }
        }
        catch { }
        return p;
    }
}
