using System.Collections.Concurrent;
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
    private long _lastPushTimestamp;
    private int _pumpQueued;
    private int _cacheSaving;
    private DateTime _lastCacheWrite = DateTime.MinValue;
    private DateTime _lastTelemetrySent = DateTime.MinValue;
    private long _coldStartMs;

    private readonly TextBox _commandBox;
    private readonly ComboBox _productBox;
    private readonly Label _colourLabel;
    private readonly TabControl _tabs;
    private readonly StatusStrip _status;
    private readonly ToolStripStatusLabel _connStatus;
    private readonly ToolStripStatusLabel _vintageStatus;
    private readonly ToolStripStatusLabel _latencyStatus;
    private readonly ToolStripStatusLabel _paintStatus;
    private readonly Dictionary<string, DeskPanelView> _panels = new();
    private readonly Dictionary<string, TabPage> _tabPages = new();
    private readonly Dictionary<DeskPanelView, (TabPage Page, Form? Float)> _dockMap = new();
    private readonly Dictionary<string, string> _panelIds = new();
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

        Text = "Commodity Vol Terminal";
        BackColor = Color.FromArgb(10, 13, 16);
        ForeColor = Color.Gainsboro;
        Width = 1580;
        Height = 920;
        MinimumSize = new Size(1100, 700);
        KeyPreview = true;
        StartPosition = FormStartPosition.CenterScreen;

        var guideRoot = LoadGuideRoot();
        var (initialView, loadMs) = LoadInitialView();
        lock (_viewLock) { _view = initialView; _seq = ReadSeq(initialView); }

        _tabs = new TabControl { Dock = DockStyle.Fill, Appearance = TabAppearance.FlatButtons, Font = new Font("Consolas", 10f, FontStyle.Bold) };
        var panelSpecs = guideRoot["panels"] as JsonArray ?? new JsonArray();
        int order = 0;
        foreach (var ps in panelSpecs)
        {
            if (ps is null) continue;
            var id = ps["id"]?.ToString() ?? $"p{order}";
            var title = ps["title"]?.ToString() ?? id;
            var headers = (ps["labels"] as JsonArray)?.Select(x => x?.ToString() ?? "").ToArray() ?? Array.Empty<string>();
            if (id == "greeks") headers = headers.Take(5).ToArray();
            var tab = new TabPage(title) { BackColor = Color.FromArgb(12, 16, 20), ForeColor = Color.Gainsboro };
            _tabs.TabPages.Add(tab);
            _tabPages[id] = tab;
            _panelIds[id] = title;
            _panels[id] = new DeskPanelView(id, title, headers);
            _panels[id].DetachRequested += OnDetach;
            _panels[id].DismissRequested += OnDismiss;
            _panels[id].DrilldownRequested += OnDrilldown;
            tab.Controls.Add(_panels[id]);
            order++;
        }
        // Candidate and health views display cross-product tables from root view.
        var guideTab = new TabPage("Guide") { BackColor = Color.FromArgb(12, 16, 20), ForeColor = Color.Gainsboro };
        var guideBox = new RichTextBox
        {
            Dock = DockStyle.Fill, ReadOnly = true, BackColor = Color.FromArgb(12, 16, 20), ForeColor = Color.FromArgb(225, 232, 238),
            Font = new Font("Consolas", 10f), BorderStyle = BorderStyle.None, Text = LoadGuideText()
        };
        guideTab.Controls.Add(guideBox);
        _tabs.TabPages.Add(guideTab);
        _tabPages["guide"] = guideTab;

        _commandBox = new TextBox
        {
            Dock = DockStyle.Top, Height = 30, BackColor = Color.FromArgb(24, 32, 40), ForeColor = Color.FromArgb(255, 210, 110),
            Font = new Font("Consolas", 11f), BorderStyle = BorderStyle.FixedSingle
        };
        _commandBox.KeyDown += OnCommandKeyDown;
        _productBox = new ComboBox { DropDownStyle = ComboBoxStyle.DropDownList, Width = 90, BackColor = Color.FromArgb(24, 32, 40), ForeColor = Color.Gainsboro, Font = new Font("Consolas", 10f) };
        RefreshProductList();
        _productBox.SelectedItem = _selectedProduct;
        _productBox.SelectedIndexChanged += (_, _) =>
        {
            if (_productBox.SelectedItem is string p && p != _selectedProduct) { _selectedProduct = p; RefreshCurrentPanel(true); }
        };
        _colourLabel = new Label { Text = _settings.ColourConvention, AutoSize = true, ForeColor = Color.FromArgb(255, 190, 70), Font = new Font("Consolas", 10f), Padding = new Padding(10, 6, 4, 0) };
        var strip = new Panel { Dock = DockStyle.Top, Height = 30, BackColor = Color.FromArgb(20, 28, 36) };
        strip.Controls.Add(_colourLabel);
        strip.Controls.Add(_productBox);
        var topPanel = new Panel { Dock = DockStyle.Top, Height = 60, BackColor = Color.FromArgb(12, 16, 20) };
        topPanel.Controls.Add(strip);
        topPanel.Controls.Add(_commandBox);

        _status = new StatusStrip { BackColor = Color.FromArgb(24, 32, 40), ForeColor = Color.Gainsboro, Dock = DockStyle.Bottom };
        _connStatus = new ToolStripStatusLabel("Offline");
        _vintageStatus = new ToolStripStatusLabel("Vintage Pending");
        _latencyStatus = new ToolStripStatusLabel("Push Pending");
        _paintStatus = new ToolStripStatusLabel("Paint 0ms");
        _status.Items.AddRange(new ToolStripItem[] { _connStatus, _vintageStatus, _latencyStatus, _paintStatus });

        Controls.Add(_tabs);
        Controls.Add(topPanel);
        Controls.Add(_status);
        _tabs.SelectedIndexChanged += (_, _) =>
        {
            var id = _tabPages.FirstOrDefault(kv => kv.Value == _tabs.SelectedTab).Key;
            if (id is not null)
            {
                _selectedPanel = id;
                if (_panels.TryGetValue(id, out var p)) RefreshCurrentPanel(true);
            }
        };

        _socket = new TerminalSocket(_settings.EngineUrl);
        _socket.MessageReceived += OnSocketMessage;
        _socket.ConnectionChanged += OnConnectionChanged;

        _coalesceTimer = new System.Windows.Forms.Timer { Interval = 16 };
        _coalesceTimer.Tick += (_, _) => DrainDirtyPanels();
        _coalesceTimer.Start();

        _statusTimer = new System.Windows.Forms.Timer { Interval = 1000 };
        _statusTimer.Tick += (_, _) => UpdateStatusBar();
        _statusTimer.Start();

        Shown += (_, _) =>
        {
            _coldStartMs = Program.ColdStopwatch.ElapsedMilliseconds;
            _paintTracker.Record(0);
            WriteTelemetry(initialLoadMs: loadMs);
            _ = _engineManager.TryStartLocalEngineIfNeededAsync();
            _socket.Start();
            _commandBox.Focus();
            if (Environment.GetEnvironmentVariable("CNVOL_SMOKE_EXIT") == "1")
            {
                var smokeTimer = new System.Windows.Forms.Timer { Interval = 3000 };
                smokeTimer.Tick += (_, _) => { smokeTimer.Stop(); WriteTelemetry(initialLoadMs: 0); Close(); };
                smokeTimer.Start();
            }
        };
        FormClosing += (_, _) => _engineManager.Dispose();
    }

    private JsonNode LoadGuideRoot()
    {
        var p = Path.Combine(AppContext.BaseDirectory, "guide.json");
        return File.Exists(p) ? JsonNode.Parse(File.ReadAllText(p)) ?? new JsonObject() : new JsonObject();
    }

    private string LoadGuideText()
    {
        var p = Path.Combine(AppContext.BaseDirectory, "guide.txt");
        return File.Exists(p) ? File.ReadAllText(p) : "Guide file missing";
    }

    private static long ReadSeq(JsonNode view)
    {
        try { return view["seq"]?.GetValue<long>() ?? 0; } catch { return 0; }
    }

    private (JsonNode View, double LoadMs) LoadInitialView()
    {
        var sw = Stopwatch.StartNew();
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
            _ = _socket.SendAsync("{\"type\":\"hello\",\"client_version\":\"1.0.0\",\"panels\":[\"vol\",\"vrp\",\"skew\",\"spread\",\"greeks\",\"structures\",\"candidates\",\"health\"]}");
        try
        {
            if (IsHandleCreated) BeginInvoke(() => { _connStatus.Text = connected ? "Linked" : "Offline"; });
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
                _lastPushTimestamp = Stopwatch.GetTimestamp();
                sw.Stop();
                _latencyStatus.Tag = sw.ElapsedMilliseconds;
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
                var code = (result["reason_code"]?.ToString() ?? result["status"]?.ToString() ?? "Done").Replace('_', ' ');
                BeginInvoke(() => { _vintageStatus.Text = code.Length > 28 ? code[..28] : code; RefreshProductList(); });
            }
            else if (type == "drilldown" && msg?["rows"] is JsonArray rows)
            {
                BeginInvoke(() => ShowDrilldown(msg["product"]?.ToString() ?? "", msg["expiry"]?.ToString() ?? "", rows));
            }
            else if (type == "command_ack" && msg?["result"]?["next_session_open"] is not null)
            {
                BeginInvoke(() => _vintageStatus.Text = "Queued session");
            }
        }
        catch { }
    }

    private void DrainDirtyPanels()
    {
        if (Interlocked.Exchange(ref _pumpQueued, 0) == 1) { }
        List<string> dirty;
        lock (_viewLock)
        {
            if (_dirtyPanels.Count == 0) return;
            dirty = _dirtyPanels.ToList();
            _dirtyPanels.Clear();
        }
        var sw = Stopwatch.StartNew();
        // Only dirty subscribed visible panels update on push; hidden dirty tabs update on open.
        if (dirty.Contains("*") || dirty.Contains("global") || dirty.Contains(_selectedPanel))
            RefreshCurrentPanel(false);
        sw.Stop();
        _latencyStatus.Tag = sw.Elapsed.TotalMilliseconds;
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
        lock (_viewLock) codes = _view["products"] is JsonObject p ? p.Select(kv => kv.Key).OrderBy(x => x).ToList() : new List<string> { "SC" };
        if (!codes.Contains("SC")) codes.Insert(0, "SC");
        if (!_selectedProduct.Equals(_productBox.SelectedItem as string) || _productBox.Items.Count != codes.Count)
        {
            var current = _selectedProduct;
            _productBox.BeginUpdate();
            _productBox.Items.Clear();
            foreach (var c in codes) _productBox.Items.Add(c);
            _productBox.EndUpdate();
            _productBox.SelectedItem = codes.Contains(current) ? current : codes[0];
            _selectedProduct = _productBox.SelectedItem as string ?? "SC";
        }
    }

    private void UpdateStatusBar()
    {
        string vintage = "";
        lock (_viewLock)
        {
            var metaAsOf = _view["products"]?[_selectedProduct]?["meta"]?["as_of"];
            if (metaAsOf is not null)
                vintage = metaAsOf.ToString().Replace('-', ' ').Replace('T', ' ');
        }
        _vintageStatus.Text = vintage.Length > 19 ? vintage[..19] : (vintage.Length > 0 ? vintage : "Vintage Pending");
        var p95 = Math.Max(_panels.Values.Where(v => !v.IsDisposed && v.Visible).Select(v => v.PaintP95()).DefaultIfEmpty(0).Max(), _paintTracker.P95());
        _paintStatus.Text = $"Paint {p95:0}ms";
        if ((DateTime.UtcNow - _lastTelemetrySent).TotalSeconds >= 30)
        {
            _lastTelemetrySent = DateTime.UtcNow;
            var payload = JsonSerializer.Serialize(new { type = "telemetry", cold_start_ms = _coldStartMs, panel_paint_p95_ms = p95, push_update_ms = _latencyStatus.Tag is double d ? d : 0 });
            _ = _socket.SendAsync(payload);
        }
    }

    private void WriteTelemetry(double initialLoadMs)
    {
        try
        {
            File.WriteAllText(Path.Combine(_cacheDir, "telemetry.json"), JsonSerializer.Serialize(new { cold_start_ms = _coldStartMs, initial_load_ms = initialLoadMs, colour_convention = _settings.ColourConvention }));
        }
        catch { }
    }

    private void OnCommandKeyDown(object? sender, KeyEventArgs e)
    {
        if (e.KeyCode == Keys.Enter)
        {
            e.SuppressKeyPress = true;
            var sw = Stopwatch.StartNew();
            ExecuteCommand(_commandBox.Text);
            sw.Stop();
            _latencyStatus.Text = $"Cmd {sw.ElapsedMilliseconds}ms";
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
        lock (_viewLock) codes = _view["products"] is JsonObject p ? p.Select(kv => kv.Key).ToList() : new List<string>();
        if (codes.Contains(product)) { _selectedProduct = product; RefreshProductList(); RefreshCurrentPanel(true); }
    }

    protected override bool ProcessCmdKey(ref Message msg, Keys keyData)
    {
        if (keyData == (Keys.Control | Keys.K)) { _commandBox.Focus(); return true; }
        if (keyData == (Keys.Control | Keys.C)) { CopyActive(false); return true; }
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

    private BufferedGrid? ActiveGridControl()
    {
        if (_panels.TryGetValue(_selectedPanel, out var pv))
        {
            var active = pv.Controls.OfType<TableLayoutPanel>().SelectMany(t => t.Controls.OfType<Panel>()).SelectMany(p => p.Controls.OfType<BufferedGrid>()).FirstOrDefault();
            return active ?? pv.Controls.OfType<TableLayoutPanel>().FirstOrDefault()?.Controls.OfType<BufferedGrid>().FirstOrDefault();
        }
        return FindGridRecursive(_panels.Values.FirstOrDefault(p => p.Visible));
    }

    private static BufferedGrid? FindGridRecursive(Control? root)
    {
        if (root is null) return null;
        if (root is BufferedGrid bg) return bg;
        foreach (Control c in root.Controls) { var g = FindGridRecursive(c); if (g is not null) return g; }
        return null;
    }

    private void CopyActive(bool csv)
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
            var f = new FloatForm { Text = view.GetType().Name, Width = 1100, Height = 700, BackColor = BackColor, StartPosition = FormStartPosition.Manual, Location = new Point(Location.X + 80, Location.Y + 80) };
            view.Dock = DockStyle.Fill;
            f.Controls.Add(view);
            _dockMap[view] = (entry.Page, f);
            f.FormClosing += (_, _) =>
            {
                if (f.Controls.Contains(view)) f.Controls.Remove(view);
                entry.Page.Controls.Add(view);
                _dockMap[view] = (entry.Page, null);
                f.Dispose();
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
        // composite is product|preset label; server key format is product:preset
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
        var f = new Form { Text = "Expiry Ladder", Width = 950, Height = 520, BackColor = Color.FromArgb(12, 16, 20), StartPosition = FormStartPosition.CenterParent };
        var grid = new BufferedGrid { Dock = DockStyle.Fill };
        grid.SetData(new[] { "Symbol", "Type", "Strike", "Price", "Delta", "Gamma", "Vega 1PCT" }, rows.Select(r => r is JsonArray a ? a.Select(x => x?.ToString() ?? "").ToArray() : Array.Empty<string>()).ToList());
        f.Controls.Add(grid);
        f.Show(this);
    }

    private sealed class FloatForm : Form
    {
        public FloatForm() { BackColor = Color.FromArgb(12, 16, 20); }
    }
}
