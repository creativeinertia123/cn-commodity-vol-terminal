using System.Diagnostics;
using System.Text.Json;
using System.Text.Json.Nodes;
using CnVolProtocol;

namespace CnVolTerminal;

public sealed class MainForm : Form
{
    private readonly AppSettings _settings;
    private readonly EngineProcessManager _engineManager;
    private readonly TerminalSocket _socket;
    private readonly PaintBudgetTracker _paintTracker = new();
    private readonly string _cacheDir;
    private readonly string _cacheFile;
    private readonly object _viewLock = new();
    private readonly HashSet<string> _dirtyPanels = new();
    private JsonNode _view = new JsonObject();
    private long _seq;
    private int _pumpQueued;
    private int _cacheSaving;
    private DateTime _lastCacheWrite = DateTime.MinValue;
    private DateTime _lastTelemetrySent = DateTime.MinValue;
    private long _coldStartMs;
    private double _lastPushMs;
    private string _connText = "Offline";
    private string _noticeText = "Awaiting TqSdk data";

    private readonly TextBox _commandBox;
    private readonly ComboBox _productBox;
    private readonly Label _connLabel;
    private readonly Label _statusLabel;
    private readonly TabControl _tabs;
    private readonly Dictionary<string, DeskPanelView> _panels = new();
    private readonly Dictionary<string, TabPage> _tabPages = new();
    private readonly Dictionary<DeskPanelView, (TabPage Page, Form? Float)> _dockMap = new();
    private string _selectedProduct = "SC";
    private string _selectedPanel = "vol";
    private readonly System.Windows.Forms.Timer _statusTimer;
    private readonly System.Windows.Forms.Timer _coalesceTimer;

    public MainForm(AppSettings settings, EngineProcessManager engineManager, long initialTicksMs)
    {
        _settings = settings;
        _engineManager = engineManager;
        _coldStartMs = initialTicksMs;
        _cacheDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "CnVolTerminal");
        Directory.CreateDirectory(_cacheDir);
        _cacheFile = Path.Combine(_cacheDir, "view_cache.json");

        Text = "RB Vol Terminal";
        Icon = AppIcon.Load();
        BackColor = UiTokens.Canvas;
        ForeColor = UiTokens.Ink;
        Font = UiTokens.Body;
        Width = 1500;
        Height = 880;
        MinimumSize = new Size(1080, 660);
        KeyPreview = true;
        StartPosition = FormStartPosition.CenterScreen;

        var guideRoot = LoadGuideRoot();
        var (initialView, loadMs) = LoadInitialView();
        lock (_viewLock) { _view = initialView; _seq = ReadSeq(initialView); }

        // Single-row control bar: dropdown for all TqSdk tickers, command box, one level-1 status text.
        var topBar = new TableLayoutPanel { Dock = DockStyle.Top, Height = 46, ColumnCount = 4, BackColor = UiTokens.Toolbar, Padding = new Padding(10, 6, 10, 6) };
        topBar.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 170));
        topBar.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 340));
        topBar.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));

        _socket = new TerminalSocket(_settings.EngineUrl);
        _socket.MessageReceived += OnSocketMessage;
        _socket.ConnectionChanged += OnConnectionChanged;

        _productBox = new ComboBox { Dock = DockStyle.Fill, DropDownStyle = ComboBoxStyle.DropDownList, BackColor = UiTokens.Surface, ForeColor = UiTokens.Ink, Font = UiTokens.Body };
        RefreshProductList();
        _productBox.SelectedItem = _selectedProduct;
        // Only user-committed selections persist watchlist_user.confirmed; programmatic refreshes never do.
        _productBox.SelectionChangeCommitted += (_, _) =>
        {
            if (_productBox.SelectedItem is not string p) return;
            _selectedProduct = p;
            RefreshCurrentPanel(true);
            _ = _socket.SendAsync(JsonSerializer.Serialize(new { type = "registry_select", symbol = p, value = p, action = "select", source = "tqsdk_registry_dropdown" }));
        };

        _commandBox = new TextBox { Dock = DockStyle.Fill, Height = 30, BackColor = UiTokens.Surface, ForeColor = UiTokens.Ink, Font = UiTokens.Body, BorderStyle = BorderStyle.FixedSingle };
        _commandBox.KeyDown += OnCommandKeyDown;
        _commandBox.PlaceholderText = "Command or ticker";

        _connLabel = new Label { Text = _connText, AutoSize = false, Dock = DockStyle.Left, Width = 82, Font = UiTokens.Body, ForeColor = UiTokens.Ink, TextAlign = ContentAlignment.MiddleLeft };
        _statusLabel = new Label { Text = _noticeText, AutoSize = false, Dock = DockStyle.Fill, Font = UiTokens.Body, ForeColor = UiTokens.Ink, TextAlign = ContentAlignment.MiddleLeft };

        var rightStatus = new Panel { Dock = DockStyle.Fill, BackColor = UiTokens.Toolbar, Margin = new Padding(0) };
        rightStatus.Controls.Add(_statusLabel);
        rightStatus.Controls.Add(_connLabel);

        topBar.Controls.Add(_productBox, 0, 0);
        topBar.Controls.Add(_commandBox, 1, 0);
        topBar.Controls.Add(rightStatus, 2, 0);

        _tabs = new TabControl { Dock = DockStyle.Fill, Font = UiTokens.Body, Appearance = TabAppearance.Normal, DrawMode = TabDrawMode.OwnerDrawFixed };
        _tabs.ItemSize = new Size(112, 32);
        _tabs.DrawItem += OnDrawTab;
        var panelSpecs = guideRoot["panels"] as JsonArray ?? new JsonArray();
        int order = 0;
        foreach (var ps in panelSpecs)
        {
            if (ps is null) continue;
            var id = ps["id"]?.ToString() ?? $"p{order}";
            var title = ps["title"]?.ToString() ?? id;
            var headers = (ps["labels"] as JsonArray)?.Select(x => x?.ToString() ?? "").ToArray() ?? Array.Empty<string>();
            if (id == "greeks") headers = headers.Take(5).ToArray();
            var tab = new TabPage(title) { BackColor = UiTokens.Canvas, ForeColor = UiTokens.Ink };
            _tabs.TabPages.Add(tab);
            _tabPages[id] = tab;
            _panels[id] = new DeskPanelView(id, title, headers);
            _panels[id].DetachRequested += OnDetach;
            _panels[id].DismissRequested += OnDismiss;
            _panels[id].DrilldownRequested += OnDrilldown;
            tab.Controls.Add(_panels[id]);
            order++;
        }
        // Desk Guide: sole level-1 heading plus flat level-1 Calibri text (no subheadings, top notes or footnotes).
        var guideTab = new TabPage("Desk Guide") { BackColor = UiTokens.Canvas, ForeColor = UiTokens.Ink };
        var guideLayout = new TableLayoutPanel { Dock = DockStyle.Fill, RowCount = 2, ColumnCount = 1, BackColor = UiTokens.Canvas, Padding = new Padding(16, 12, 16, 12) };
        guideLayout.RowStyles.Add(new RowStyle(SizeType.Absolute, 38));
        guideLayout.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
        guideLayout.Controls.Add(new Label { Text = "Desk Guide", Dock = DockStyle.Fill, Font = UiTokens.Heading, ForeColor = UiTokens.Ink, TextAlign = ContentAlignment.MiddleLeft }, 0, 0);
        guideLayout.Controls.Add(new TextBox { Dock = DockStyle.Fill, Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Vertical, BackColor = UiTokens.Surface, ForeColor = UiTokens.Ink, Font = UiTokens.Body, BorderStyle = BorderStyle.FixedSingle, Text = LoadGuideText() }, 0, 1);
        guideTab.Controls.Add(guideLayout);
        _tabs.TabPages.Add(guideTab);
        _tabPages["guide"] = guideTab;

        Controls.Add(_tabs);
        Controls.Add(topBar);
        _tabs.SelectedIndexChanged += (_, _) =>
        {
            var id = _tabPages.FirstOrDefault(kv => kv.Value == _tabs.SelectedTab).Key;
            if (id is not null)
            {
                _selectedPanel = id;
                if (_panels.TryGetValue(id, out var p)) RefreshCurrentPanel(true);
            }
        };


        _coalesceTimer = new System.Windows.Forms.Timer { Interval = 16 };
        _coalesceTimer.Tick += (_, _) => DrainDirtyPanels();
        _coalesceTimer.Start();

        _statusTimer = new System.Windows.Forms.Timer { Interval = 1000 };
        _statusTimer.Tick += (_, _) => UpdateStatusBar();
        _statusTimer.Start();

        Shown += (_, _) =>
        {
            _coldStartMs = Program.ColdStopwatch.ElapsedMilliseconds;
            WriteTelemetry(loadMs);
            _ = _engineManager.TryStartLocalEngineIfNeededAsync();
            _socket.Start();
            _commandBox.Focus();
            if (Environment.GetEnvironmentVariable("CNVOL_SMOKE_EXIT") == "1")
            {
                int secs = 4;
                if (int.TryParse(Environment.GetEnvironmentVariable("CNVOL_SMOKE_SECONDS"), out var s)) secs = Math.Clamp(s, 2, 20);
                var smokeTimer = new System.Windows.Forms.Timer { Interval = secs * 1000 };
                smokeTimer.Tick += (_, _) =>
                {
                    smokeTimer.Stop();
                    UpdateStatusBar();
                    WriteTelemetry(0);
                    Close();
                };
                smokeTimer.Start();
            }
        };
        FormClosing += (_, _) => _engineManager.Dispose();
    }

    private void OnDrawTab(object? sender, DrawItemEventArgs e)
    {
        var text = _tabs.TabPages[e.Index].Text;
        var selected = (e.State & DrawItemState.Selected) == DrawItemState.Selected;
        using var brush = new SolidBrush(selected ? UiTokens.Surface : UiTokens.Toolbar);
        e.Graphics.FillRectangle(brush, e.Bounds);
        using var textBrush = new SolidBrush(UiTokens.Ink);
        using var sf = new StringFormat { Alignment = StringAlignment.Center, LineAlignment = StringAlignment.Center };
        e.Graphics.DrawString(text, UiTokens.Body, textBrush, e.Bounds, sf);
    }

    private JsonNode LoadGuideRoot()
    {
        var p = Path.Combine(AppContext.BaseDirectory, "guide.json");
        return File.Exists(p) ? JsonNode.Parse(File.ReadAllText(p)) ?? new JsonObject() : new JsonObject();
    }

    private string LoadGuideText()
    {
        var p = Path.Combine(AppContext.BaseDirectory, "guide.txt");
        return File.Exists(p) ? File.ReadAllText(p) : "Guide content unavailable";
    }

    private static long ReadSeq(JsonNode view)
    {
        try { return view["seq"]?.GetValue<long>() ?? 0; } catch { return 0; }
    }

    private (JsonNode View, double LoadMs) LoadInitialView()
    {
        var sw = Stopwatch.StartNew();
        // Client's own previous WebSocket view cache only, never a dumped vendor data file.
        foreach (var path in new[] { _cacheFile, Path.Combine(AppContext.BaseDirectory, "initial_state.json") })
        {
            try
            {
                if (!File.Exists(path)) continue;
                var node = JsonNode.Parse(File.ReadAllText(path));
                if (node is not null) { sw.Stop(); return (node, sw.Elapsed.TotalMilliseconds); }
            }
            catch { }
        }
        return (new JsonObject { ["products"] = new JsonObject() }, sw.Elapsed.TotalMilliseconds);
    }

    private void OnConnectionChanged(bool connected)
    {
        if (connected)
            _ = _socket.SendAsync("{\"type\":\"hello\",\"client_version\":\"1.1.0\",\"panels\":[\"vol\",\"vrp\",\"skew\",\"spread\",\"greeks\",\"structures\",\"candidates\",\"health\"]}");
        try
        {
            if (IsHandleCreated) BeginInvoke(() => { _connText = connected ? "Linked" : "Offline"; _connLabel.Text = _connText; });
        }
        catch { }
    }

    private void OnSocketMessage(string raw)
    {
        try
        {
            var msg = JsonNode.Parse(raw) as JsonObject;
            var type = msg?["type"]?.GetValue<string>();
            if (type == "snapshot" || type == "diff")
            {
                var sw = Stopwatch.StartNew();
                ReductionResult res;
                lock (_viewLock)
                {
                    res = ViewStateReducer.Apply(_view, _seq, raw);
                    _view = res.View;
                    _seq = res.Seq;
                    foreach (var d in res.Dirty) _dirtyPanels.Add(d);
                }
                sw.Stop();
                _lastPushMs = sw.Elapsed.TotalMilliseconds;
                if (res.NeedsResync)
                    _ = _socket.SendAsync("{\"type\":\"hello\"}");
                ScheduleCacheWrite();
                if (Interlocked.Exchange(ref _pumpQueued, 1) == 0)
                {
                    try { BeginInvoke(new Action(DrainDirtyPanels)); } catch { Interlocked.Exchange(ref _pumpQueued, 0); }
                }
            }
            else if (type == "ticker_result" && msg?["result"] is JsonObject result)
            {
                var msgText = result["message"]?.ToString();
                var code = (msgText ?? result["reason_code"]?.ToString() ?? result["status"]?.ToString() ?? "Done").Replace('_', ' ');
                BeginInvoke(() => { _noticeText = code; _statusLabel.Text = code; });
            }
            else if (type == "drilldown" && msg?["rows"] is JsonArray rows)
            {
                BeginInvoke(() => ShowDrilldown(msg["product"]?.ToString() ?? "", msg["expiry"]?.ToString() ?? "", rows));
            }
            else if (type == "command_ack" && msg?["result"]?["next_session_open"] is not null)
            {
                BeginInvoke(() => { _noticeText = "Queued to next session"; _statusLabel.Text = _noticeText; });
            }
        }
        catch { }
    }

    private void DrainDirtyPanels()
    {
        Interlocked.Exchange(ref _pumpQueued, 0);
        List<string> dirty;
        lock (_viewLock)
        {
            if (_dirtyPanels.Count == 0) return;
            dirty = _dirtyPanels.ToList();
            _dirtyPanels.Clear();
        }
        if (dirty.Contains("*") || dirty.Contains(_selectedPanel) || (dirty.Contains("global") && _selectedPanel is "health" or "candidates"))
            RefreshCurrentPanel(false);
        if (dirty.Contains("global") || dirty.Contains("*"))
            RefreshProductList();
        UpdateStatusBar();
    }

    private void ScheduleCacheWrite()
    {
        if ((DateTime.UtcNow - _lastCacheWrite).TotalSeconds < 2 || Interlocked.Exchange(ref _cacheSaving, 1) == 1) return;
        string json;
        lock (_viewLock) json = _view.ToJsonString();
        Task.Run(() =>
        {
            try
            {
                var tmp = _cacheFile + ".tmp";
                File.WriteAllText(tmp, json);
                File.Move(tmp, _cacheFile, true);
                _lastCacheWrite = DateTime.UtcNow;
            }
            catch { }
            finally { Interlocked.Exchange(ref _cacheSaving, 0); }
        });
    }

    private void RefreshCurrentPanel(bool force)
    {
        if (_panels.TryGetValue(_selectedPanel, out var view))
        {
            JsonNode snapshot;
            lock (_viewLock) snapshot = _view.DeepClone();
            view.Bind(_selectedProduct, snapshot);
        }
        RefreshProductList();
    }

    private void RefreshProductList()
    {
        List<string> codes;
        lock (_viewLock)
        {
            if (_view["registry_options"] is JsonArray reg && reg.Count > 0)
                codes = reg.Select(x => x?["symbol"]?.ToString() ?? "").Where(s => s.Length > 0).OrderBy(s => s).ToList();
            else
                codes = _view["products"] is JsonObject p ? p.Select(kv => kv.Key).OrderBy(x => x).ToList() : new List<string> { "SC" };
        }
        if (!codes.Contains("SC")) codes.Insert(0, "SC");
        var currentSelection = _productBox.SelectedItem as string;
        if (_productBox.Items.Count != codes.Count || currentSelection is null || !codes.Contains(currentSelection) && !_productBox.Focused)
        {
            bool desiredInCodes = codes.Contains(_selectedProduct);
            _productBox.BeginUpdate();
            _productBox.Items.Clear();
            foreach (var c in codes) _productBox.Items.Add(c);
            _productBox.EndUpdate();
            _productBox.SelectedItem = desiredInCodes ? _selectedProduct : codes[0];
        }
    }

    private void UpdateStatusBar()
    {
        string vintage = "";
        string health = "";
        string relGate = "Release pending human review";
        lock (_viewLock)
        {
            var metaAsOf = _view["products"]?[_selectedProduct]?["meta"]?["as_of"];
            if (metaAsOf is not null) vintage = metaAsOf.ToString()[..Math.Min(10, metaAsOf.ToString().Length)];
            health = _view["products"]?[_selectedProduct]?["health"]?["status"]?.ToString() ?? "";
            if (_view["release_review"]?["release_approved_aggregate"]?.GetValue<bool>() == true)
                relGate = "Release approved";
        }
        var p95 = Math.Max(_panels.Values.Where(v => !v.IsDisposed).Select(v => v.PaintP95()).DefaultIfEmpty(0).Max(), _paintTracker.P95());
        _paintTracker.Record(p95);
        string status = string.Join(", ", new[] { $"{_selectedProduct} {health}".Trim(), vintage, $"push {_lastPushMs:0} ms", $"paint {p95:0} ms", relGate }.Where(s => !string.IsNullOrWhiteSpace(s)));
        _statusLabel.Text = string.IsNullOrEmpty(_noticeText) || _noticeText == "Awaiting TqSdk data" ? status : _noticeText;
        if ((DateTime.UtcNow - _lastTelemetrySent).TotalSeconds >= 30)
        {
            _lastTelemetrySent = DateTime.UtcNow;
            var payload = JsonSerializer.Serialize(new { type = "telemetry", cold_start_ms = _coldStartMs, panel_paint_p95_ms = p95, push_update_ms = _lastPushMs });
            _ = _socket.SendAsync(payload);
        }
    }

    private void WriteTelemetry(double initialLoadMs)
    {
        try
        {
            var p95 = Math.Max(_panels.Values.Where(v => !v.IsDisposed).Select(v => v.PaintP95()).DefaultIfEmpty(0).Max(), _paintTracker.P95());
            File.WriteAllText(Path.Combine(_cacheDir, "telemetry.json"), JsonSerializer.Serialize(new
            {
                cold_start_ms = _coldStartMs, initial_load_ms = initialLoadMs, panel_paint_p95_ms = p95,
                paint_budget_ms = 16, cold_start_budget_ms = 2000, colour_convention = _settings.ColourConvention,
                font_family = "Calibri"
            }));
        }
        catch { }
    }

    private void OnCommandKeyDown(object? sender, KeyEventArgs e)
    {
        if (e.KeyCode == Keys.Enter)
        {
            e.SuppressKeyPress = true;
            ExecuteCommand(_commandBox.Text);
        }
    }

    private void ExecuteCommand(string input)
    {
        var intent = CommandParser.Parse(input);
        if (intent.LocalPanel is not null) SwitchPanel(intent.LocalPanel);
        if (intent.LocalProduct is not null) SwitchProduct(intent.LocalProduct);
        if (intent.ServerJson is not null) _ = _socket.SendAsync(intent.ServerJson);
        _commandBox.Clear();
        _commandBox.Focus();
    }

    private void SwitchPanel(string id)
    {
        if (_tabPages.TryGetValue(id, out var tab)) { _tabs.SelectedTab = tab; _selectedPanel = id; RefreshCurrentPanel(true); }
    }

    private void SwitchProduct(string product)
    {
        List<string> codes;
        lock (_viewLock) codes = _view["registry_options"] is JsonArray reg ? reg.Select(x => x?["symbol"]?.ToString() ?? "").ToList() : new List<string>();
        if (codes.Contains(product) || product == "SC") { _selectedProduct = product; RefreshProductList(); RefreshCurrentPanel(true); }
    }

    protected override bool ProcessCmdKey(ref Message msg, Keys keyData)
    {
        if (keyData == (Keys.Control | Keys.K)) { _commandBox.Focus(); return true; }
        if (keyData == (Keys.Control | Keys.C)) { CopyActive(); return true; }
        if (keyData == (Keys.Control | Keys.S)) { SaveCsv(); return true; }
        if (keyData == Keys.F5) { _ = _socket.SendAsync("{\"type\":\"command\",\"value\":\"RUN\"}"); return true; }
        if (keyData >= Keys.F1 && keyData <= Keys.F9)
        {
            string[] ids = { "vol", "vrp", "skew", "spread", "greeks", "structures", "candidates", "health", "guide" };
            SwitchPanel(ids[keyData - Keys.F1]);
            return true;
        }
        return base.ProcessCmdKey(ref msg, keyData);
    }

    private void CopyActive()
    {
        var table = _panels.TryGetValue(_selectedPanel, out var p) ? p.ActiveTable() : (Array.Empty<string>(), new List<string[]>());
        var text = ExportRules.ToRangePaste(table.Item1, table.Item2);
        if (!string.IsNullOrEmpty(text)) Clipboard.SetText(text);
    }

    private void SaveCsv()
    {
        var table = _panels.TryGetValue(_selectedPanel, out var p) ? p.ActiveTable() : (Array.Empty<string>(), new List<string[]>());
        using var dlg = new SaveFileDialog { Filter = "CSV files|*.csv", FileName = $"{_selectedPanel}.csv" };
        if (dlg.ShowDialog(this) == DialogResult.OK)
            File.WriteAllText(dlg.FileName, ExportRules.ToCsv(table.Item1, table.Item2));
    }

    private void OnDetach(DeskPanelView view)
    {
        if (!_dockMap.TryGetValue(view, out var entry)) return;
        if (entry.Float is null)
        {
            entry.Page.Controls.Remove(view);
            var f = new FloatForm(view) { Text = "Panel", Width = 1080, Height = 680, StartPosition = FormStartPosition.Manual, Location = new Point(Location.X + 80, Location.Y + 80) };
            view.Dock = DockStyle.Fill;
            f.Controls.Add(view);
            _dockMap[view] = (entry.Page, f);
            f.FormClosing += (_, _) =>
            {
                if (f.Controls.Contains(view)) f.Controls.Remove(view);
                entry.Page.Controls.Add(view);
                _dockMap[view] = (entry.Page, null);
            };
            f.Show(this);
        }
        else
        {
            entry.Float.Close();
        }
    }

    private void OnDismiss(string composite, string product)
    {
        var parts = composite.Split('|');
        var preset = parts.Length > 1 ? parts[1].Replace(' ', '_').ToLowerInvariant() : "";
        var key = $"{product}:{preset}";
        _ = _socket.SendAsync(JsonSerializer.Serialize(new { type = "dismiss_trade", key, reason = "Desktop dismiss" }));
    }

    private void OnDrilldown(string product)
    {
        string expiry = "";
        lock (_viewLock) expiry = _view["products"]?[product]?["greeks"]?["ladder"]?[0]?["expiry"]?.ToString() ?? "";
        _ = _socket.SendAsync(JsonSerializer.Serialize(new { type = "drilldown", product, expiry }));
    }

    private void ShowDrilldown(string product, string expiry, JsonArray rows)
    {
        var f = new Form { Text = "Expiry Ladder", Icon = AppIcon.Load(), Width = 940, Height = 520, BackColor = UiTokens.Canvas, Font = UiTokens.Body, StartPosition = FormStartPosition.CenterParent };
        var grid = new BufferedGrid { Dock = DockStyle.Fill };
        grid.SetData(new[] { "Symbol", "Type", "Strike", "Price", "Delta", "Gamma", "Vega 1PCT" }, rows.Select(r => r is JsonArray a ? a.Select(x => x?.ToString() ?? "").ToArray() : Array.Empty<string>()).ToList());
        f.Controls.Add(grid);
        f.Show(this);
    }

    private sealed class FloatForm : Form
    {
        public FloatForm(DeskPanelView view) { BackColor = UiTokens.Canvas; Icon = AppIcon.Load(); Font = UiTokens.Body; Text = view.Text; }
    }
}
