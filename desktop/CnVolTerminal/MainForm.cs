using System.Diagnostics;
using System.Globalization;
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
    private double _ctorMs;
    private long _ctorEndMs;
    private double _lastPushMs;
    private volatile bool _engineConnected;

    private readonly TextBox _commandBox;
    private readonly ComboBox _productBox;
    private readonly Label _statusLabel;
    private readonly DraggableTabControl _tabs;
    private readonly Dictionary<string, DeskPanelView> _panels = new();
    private readonly Dictionary<string, TabPage> _tabPages = new();
    private readonly Dictionary<string, (string Title, string[] Headers)> _panelDefs = new();
    private bool _panelsReady;
    private readonly Dictionary<string, string> _productNotes = new();
    private List<string> _allCodes = new();
    private string _filterText = "";
    private bool _suppressProductEvent;
    private string _selectedProduct = "SC";
    private string _selectedExpiry = "";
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

        var ctorWatch = Stopwatch.StartNew();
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
        // Only user-committed selections persist watchlist_user.confirmed; programmatic refreshes never do.
        _productBox.SelectionChangeCommitted += (_, _) => OnProductPicked();
        _productBox.SelectedIndexChanged += (_, _) => OnProductPicked();

        _commandBox = new TextBox { Dock = DockStyle.Fill, Height = 30, BackColor = UiTokens.Surface, ForeColor = UiTokens.Ink, Font = UiTokens.Body, BorderStyle = BorderStyle.FixedSingle };
        _commandBox.KeyDown += OnCommandKeyDown;
        _commandBox.PlaceholderText = "Ticker";
        _commandBox.TextChanged += (_, _) =>
        {
            _filterText = _commandBox.Text.Trim();
            RefreshProductList();
        };


        _statusLabel = new Label { Text = "", AutoSize = false, Dock = DockStyle.Fill, Font = UiTokens.Body, ForeColor = UiTokens.Ink, TextAlign = ContentAlignment.MiddleLeft };

        var rightStatus = new Panel { Dock = DockStyle.Fill, BackColor = UiTokens.Toolbar, Margin = new Padding(0) };
        rightStatus.Controls.Add(_statusLabel);

        topBar.Controls.Add(_productBox, 0, 0);
        topBar.Controls.Add(_commandBox, 1, 0);
        topBar.Controls.Add(rightStatus, 2, 0);

        _tabs = new DraggableTabControl { Dock = DockStyle.Fill, Font = UiTokens.Body, Appearance = TabAppearance.Normal, DrawMode = TabDrawMode.OwnerDrawFixed };
        _tabs.ItemSize = new Size(116, 34);
        _tabs.DrawItem += OnDrawTab;
        _tabs.TabOrderChanged += SaveTabOrder;
        var panelSpecs = guideRoot["panels"] as JsonArray ?? new JsonArray();
        int order = 0;
        foreach (var ps in panelSpecs)
        {
            if (ps is null) continue;
            var id = ps["id"]?.ToString() ?? $"p{order}";
            var title = ps["title"]?.ToString() ?? id;
            var headers = (ps["labels"] as JsonArray)?.Select(x => x?.ToString() ?? "").ToArray() ?? Array.Empty<string>();
            var tab = new TabPage(title) { BackColor = UiTokens.Canvas, ForeColor = UiTokens.Ink };
            _tabs.TabPages.Add(tab);
            _tabPages[id] = tab;
            // Panels are built lazily on first selection so cold start only constructs the visible tab.
            _panelDefs[id] = (title, headers);
            order++;
        }
        // Desk Guide tab shell only; its text panel is built on first selection.
        var guideTab = new TabPage("Desk Guide") { BackColor = UiTokens.Canvas, ForeColor = UiTokens.Ink };
        _tabs.TabPages.Add(guideTab);
        _tabPages["guide"] = guideTab;
        ApplySavedTabOrder();

        Controls.Add(_tabs);
        Controls.Add(topBar);
        _tabs.SelectedIndexChanged += (_, _) =>
        {
            if (!_panelsReady) return;
            var id = SyncSelectedPanelFromTab();
            if (id is not null)
            {
                EnsurePanel(id);
                RefreshCurrentPanel(true);
            }
        };


        _coalesceTimer = new System.Windows.Forms.Timer { Interval = 16 };
        _coalesceTimer.Tick += (_, _) => DrainDirtyPanels();
        _coalesceTimer.Start();

        _statusTimer = new System.Windows.Forms.Timer { Interval = 1000 };
        _statusTimer.Tick += (_, _) => UpdateStatusBar();
        _statusTimer.Start();

        EnsurePanel("vol");
        _panelsReady = true;
        _ctorMs = ctorWatch.Elapsed.TotalMilliseconds;
        _ctorEndMs = Program.ColdStopwatch.ElapsedMilliseconds;
        Shown += (_, _) =>
        {
            SyncSelectedPanelFromTab();
            _coldStartMs = Program.ColdStopwatch.ElapsedMilliseconds;
            WriteTelemetry(loadMs);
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
        if (e.Index < 0 || e.Index >= _tabs.TabPages.Count) return;
        var text = _tabs.TabPages[e.Index].Text;
        var rect = e.Bounds;
        bool selected = _tabs.SelectedIndex == e.Index;
        bool hover = _tabs.HoverIndex == e.Index;
        Color back = selected ? UiTokens.Surface : hover ? UiTokens.TabHover : UiTokens.Toolbar;
        using (var brush = new SolidBrush(back)) e.Graphics.FillRectangle(brush, rect);
        using (var rule = new Pen(UiTokens.Rule, 1f))
            e.Graphics.DrawLine(rule, rect.Right - 1, rect.Top + 7, rect.Right - 1, rect.Bottom - 4);
        if (selected)
        {
            using var accent = new Pen(UiTokens.Accent, 3f);
            e.Graphics.DrawLine(accent, rect.Left + 4, rect.Bottom - 2, rect.Right - 5, rect.Bottom - 2);
        }
        using (var textBrush = new SolidBrush(selected ? UiTokens.Ink : UiTokens.Muted))
        using (var sf = new StringFormat { Alignment = StringAlignment.Center, LineAlignment = StringAlignment.Center, FormatFlags = StringFormatFlags.NoWrap, Trimming = StringTrimming.EllipsisCharacter })
        {
            e.Graphics.DrawString(text, selected ? UiTokens.TableStrong : UiTokens.Body, textBrush,
                new RectangleF(rect.Left + 6, rect.Top, rect.Width - 12, rect.Height - 3), sf);
        }
        // Tab drag insertion marker: a 4px accent bar at the drop boundary.
        if (_tabs.DragFrom >= 0 && _tabs.DropIndex >= 0)
        {
            int drop = _tabs.DropIndex;
            using var guide = new SolidBrush(UiTokens.Accent);
            if (drop < _tabs.TabCount && e.Index == drop)
                e.Graphics.FillRectangle(guide, rect.Left, rect.Top + 4, 4, rect.Height - 8);
            else if (drop >= _tabs.TabCount && e.Index == _tabs.TabCount - 1)
                e.Graphics.FillRectangle(guide, rect.Right - 4, rect.Top + 4, 4, rect.Height - 8);
        }
    }

    private void WireGrip(DragGrip grip, string tabId)
    {
        Point start = Point.Empty;
        bool dragging = false;
        grip.MouseDown += (_, e) =>
        {
            if (e.Button != MouseButtons.Left) return;
            dragging = false;
            start = e.Location;
            grip.Capture = true;
        };
        grip.MouseMove += (_, e) =>
        {
            if (e.Button != MouseButtons.Left || !_tabPages.TryGetValue(tabId, out var page)) return;
            if (!dragging && (Math.Abs(e.X - start.X) > 4 || Math.Abs(e.Y - start.Y) > 4)) dragging = true;
            if (dragging) _tabs.SetHandleDrag(_tabs.TabPages.IndexOf(page), Cursor.Position);
        };
        grip.MouseUp += (_, _) =>
        {
            grip.Capture = false;
            if (dragging) _tabs.CommitHandleDrag(true);
            dragging = false;
        };
    }

    private void SaveTabOrder()
    {
        try
        {
            var order = new List<string>();
            foreach (TabPage page in _tabs.TabPages)
            {
                var id = _tabPages.FirstOrDefault(kv => kv.Value == page).Key;
                if (id is not null) order.Add(id);
            }
            File.WriteAllText(Path.Combine(_cacheDir, "tab_order.json"), JsonSerializer.Serialize(order));
        }
        catch { }
    }

    private void ApplySavedTabOrder()
    {
        try
        {
            var path = Path.Combine(_cacheDir, "tab_order.json");
            if (!File.Exists(path)) return;
            var order = JsonSerializer.Deserialize<List<string>>(File.ReadAllText(path));
            if (order is null) return;
            int pos = 0;
            foreach (var id in order)
            {
                if (!_tabPages.TryGetValue(id, out var page)) continue;
                int cur = _tabs.TabPages.IndexOf(page);
                if (cur < 0) continue;
                _tabs.TabPages.RemoveAt(cur);
                _tabs.TabPages.Insert(Math.Min(pos, _tabs.TabPages.Count), page);
                pos++;
            }
        }
        catch { }
        // Vol Surface is always the first tab.
        if (_tabPages.TryGetValue("vol", out var volPage))
        {
            int cur = _tabs.TabPages.IndexOf(volPage);
            if (cur > 0)
            {
                _tabs.TabPages.RemoveAt(cur);
                _tabs.TabPages.Insert(0, volPage);
            }
        }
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
            _ = _socket.SendAsync("{\"type\":\"hello\",\"client_version\":\"1.2.0\",\"panels\":[\"vol\",\"vrp\",\"skew\",\"spread\",\"greeks\",\"candidates\",\"health\"]}");
        try
        {
            BeginInvoke(() => { _engineConnected = connected; UpdateStatusBar(); });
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
                var prod = result["product"]?.ToString() ?? "";
                var note = ComposeTickerNote(result["status"]?.ToString() ?? "", result["reason_code"]?.ToString() ?? "",
                    result["next_session_open"]?.ToString() ?? "", result["message"]?.ToString() ?? result["detail"]?.ToString() ?? "");
                BeginInvoke(() =>
                {
                    var key = string.IsNullOrEmpty(prod) ? _selectedProduct : prod;
                    if (!string.IsNullOrEmpty(note)) _productNotes[key] = note;
                    UpdateStatusBar();
                    RefreshCurrentPanel(true);
                });
            }
            else if (type == "drilldown" && msg?["rows"] is JsonArray rows)
            {
                BeginInvoke(() => ShowDrilldown(msg["product"]?.ToString() ?? "", msg["expiry"]?.ToString() ?? "", rows));
            }
            else if (type == "model_result")
            {
                var res = msg?["result"] as JsonObject;
                var prod = msg?["product"]?.ToString() ?? _selectedProduct;
                var model = msg?["model"]?.ToString() ?? "";
                bool okModel = res?["ok"] is JsonValue okv && okv.TryGetValue<bool>(out var okb) && okb;
                var note = okModel ? $"Vol model {model} applied." : $"Vol model switch failed: {res?["error"]?.ToString() ?? "unknown error"}";
                BeginInvoke(() => { _productNotes[prod] = note; UpdateStatusBar(); RefreshCurrentPanel(true); });
            }
            else if (type == "command_ack" && msg?["result"]?["next_session_open"] is not null)
            {
                BeginInvoke(() => { UpdateStatusBar(); });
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

    private string? SyncSelectedPanelFromTab()
    {
        int idx = _tabs.SelectedIndex;
        if (idx < 0 || idx >= _tabs.TabPages.Count) return null;
        var id = _tabPages.FirstOrDefault(kv => kv.Value == _tabs.TabPages[idx]).Key;
        if (id is not null) _selectedPanel = id;
        return id;
    }

    private void EnsureGuideTab()
    {
        if (!_tabPages.TryGetValue("guide", out var guideTab) || guideTab.Controls.Count > 0) return;
        var guideLayout = new TableLayoutPanel { Dock = DockStyle.Fill, RowCount = 2, ColumnCount = 1, BackColor = UiTokens.Canvas, Padding = new Padding(16, 12, 16, 12) };
        guideLayout.RowStyles.Add(new RowStyle(SizeType.Absolute, 38));
        guideLayout.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
        var guideHeader = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, RowCount = 1, BackColor = UiTokens.Canvas, Margin = new Padding(0) };
        guideHeader.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 24));
        guideHeader.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        var guideGrip = new DragGrip { Anchor = AnchorStyles.Left | AnchorStyles.Top, Margin = new Padding(0, 4, 4, 0) };
        guideHeader.Controls.Add(guideGrip, 0, 0);
        guideHeader.Controls.Add(new Label { Text = "Desk Guide", Dock = DockStyle.Fill, Font = UiTokens.Heading, ForeColor = UiTokens.Ink, TextAlign = ContentAlignment.MiddleLeft }, 1, 0);
        guideLayout.Controls.Add(guideHeader, 0, 0);
        guideLayout.Controls.Add(new TextBox { Dock = DockStyle.Fill, Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Vertical, BackColor = UiTokens.Surface, ForeColor = UiTokens.Ink, Font = UiTokens.Body, BorderStyle = BorderStyle.FixedSingle, Text = LoadGuideText() }, 0, 1);
        guideTab.Controls.Add(guideLayout);
        WireGrip(guideGrip, "guide");
    }

    private DeskPanelView? EnsurePanel(string id)
    {
        if (string.IsNullOrEmpty(id)) return null;
        if (id == "guide") { EnsureGuideTab(); return null; }
        if (_panels.TryGetValue(id, out var existing)) return existing;
        if (!_tabPages.TryGetValue(id, out var tab) || !_panelDefs.TryGetValue(id, out var def)) return null;
        var view = new DeskPanelView(id, def.Title, def.Headers);
        view.DismissRequested += OnDismiss;
        view.DrilldownRequested += OnDrilldown;
        view.ExpiryChanged += OnExpiryChanged;
        view.ModelChanged += model => SendModelChange(id, model);
        tab.Controls.Add(view);
        WireGrip(view.DragHandle, id);
        _panels[id] = view;
        return view;
    }

    private void RefreshCurrentPanel(bool force)
    {
        EnsurePanel(_selectedPanel);
        if (_panels.TryGetValue(_selectedPanel, out var view))
        {
            JsonNode snapshot;
            lock (_viewLock) snapshot = _view.DeepClone();
            view.Bind(_selectedProduct, snapshot, NoticeFor(_selectedProduct), _selectedExpiry);
        }
        RefreshProductList();
    }

    private void OnProductPicked()
    {
        if (_suppressProductEvent) return;
        if (_productBox.SelectedItem is not string p || string.IsNullOrEmpty(p)) return;
        if (p == _selectedProduct) return;
        SelectProduct(p, "tqsdk_registry_dropdown");
    }

    private void SelectProduct(string product, string source)
    {
        _selectedProduct = product;
        _selectedExpiry = "";
        _productNotes[product] = $"Calibrating {product} from TqSdk...";
        RefreshCurrentPanel(true);
        UpdateStatusBar();
        _ = _socket.SendAsync(JsonSerializer.Serialize(new { type = "registry_select", symbol = product, value = product, action = "select", source }));
    }

    private void SendModelChange(string panelId, string model)
    {
        if (string.IsNullOrEmpty(_selectedProduct)) return;
        _productNotes[_selectedProduct] = $"Switching vol model to {model}...";
        UpdateStatusBar();
        _ = _socket.SendAsync(JsonSerializer.Serialize(new { type = "set_model", product = _selectedProduct, model }));
    }

    private void OnExpiryChanged(string expiry)
    {
        if (string.IsNullOrEmpty(expiry) || expiry == _selectedExpiry) return;
        _selectedExpiry = expiry;
        foreach (var p in _panels.Values)
            if (!p.IsDisposed) p.SetSelectedExpiry(expiry);
    }

    private string NoticeFor(string product)
    {
        if (_productNotes.TryGetValue(product, out var note) && !string.IsNullOrWhiteSpace(note)) return note;
        lock (_viewLock)
        {
            if (_view["registry_options"] is JsonArray reg)
            {
                foreach (var item in reg)
                {
                    if (item?["symbol"]?.ToString() != product) continue;
                    var vs = item["verification_state"]?.ToString() ?? "";
                    if (vs.Length > 0 && vs != "verified")
                    {
                        var code = item["reason_code"]?.ToString();
                        if (string.IsNullOrWhiteSpace(code)) code = "PRODUCT_LIFECYCLE_NOT_CONFIGURED";
                        return $"Selection saved in watchlist_user.confirmed. Calibration fails closed ({code}).";
                    }
                    break;
                }
            }
        }
        return "No calibrated snapshot yet. Press F5 to run the watchlist or wait for the next session window.";
    }

    private static string ComposeTickerNote(string status, string reason, string nextOpen, string message)
    {
        switch (status)
        {
            case "selected_calibration_blocked":
                return $"Selection saved; calibration fails closed ({(reason.Length > 0 ? reason : "PRODUCT_LIFECYCLE_NOT_CONFIGURED")}).";
            case "queued":
                string when = nextOpen;
                if (DateTimeOffset.TryParse(nextOpen, CultureInfo.InvariantCulture, DateTimeStyles.None, out var dto))
                    when = dto.ToString("d-M-yyyy HH:mm", CultureInfo.InvariantCulture);
                else if (DateTime.TryParse(nextOpen, CultureInfo.InvariantCulture, DateTimeStyles.None, out var dt))
                    when = dt.ToString("d-M-yyyy HH:mm", CultureInfo.InvariantCulture);
                return $"Market closed; calibration queued for {when}.";
            case "completed":
                return !string.IsNullOrWhiteSpace(message) ? message : "Calibration completed.";
            case "failed":
                if (!string.IsNullOrWhiteSpace(message)) return $"Calibration failed: {message}";
                return reason.Length > 0 ? $"Calibration failed ({reason})." : "Calibration failed.";
            default:
                return !string.IsNullOrWhiteSpace(message) ? message : reason;
        }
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
        _allCodes = codes;
        var filter = _filterText;
        var filtered = string.IsNullOrEmpty(filter)
            ? codes
            : codes.Where(c => c.StartsWith(filter, StringComparison.OrdinalIgnoreCase) || c.Contains(filter, StringComparison.OrdinalIgnoreCase)).ToList();
        bool listChanged = _productBox.Items.Count != filtered.Count;
        if (!listChanged)
            for (int i = 0; i < filtered.Count; i++)
                if (_productBox.Items[i] as string != filtered[i]) { listChanged = true; break; }
        _suppressProductEvent = true;
        try
        {
            if (listChanged)
            {
                _productBox.BeginUpdate();
                _productBox.Items.Clear();
                foreach (var c in filtered) _productBox.Items.Add(c);
                _productBox.EndUpdate();
            }
            if (filtered.Contains(_selectedProduct))
            {
                if ((_productBox.SelectedItem as string) != _selectedProduct) _productBox.SelectedItem = _selectedProduct;
            }
            else if (filtered.Count > 0 && string.IsNullOrEmpty(filter))
            {
                _productBox.SelectedItem = filtered.Contains("SC") ? "SC" : filtered[0];
            }
            else if (_productBox.SelectedIndex != -1)
            {
                _productBox.SelectedIndex = -1;
            }
        }
        finally { _suppressProductEvent = false; }
    }

    private void UpdateStatusBar()
    {
        string dmy = DateTime.Now.ToString("d-M-yyyy", CultureInfo.InvariantCulture);
        lock (_viewLock)
        {
            var raw = _view["products"]?[_selectedProduct]?["meta"]?["as_of"]?.ToString()
                      ?? _view["products"]?[_selectedProduct]?["health"]?["data_vintage"]?.ToString();
            if (!string.IsNullOrWhiteSpace(raw))
            {
                if (DateTimeOffset.TryParse(raw, CultureInfo.InvariantCulture, DateTimeStyles.None, out var dto))
                    dmy = dto.ToString("d-M-yyyy", CultureInfo.InvariantCulture);
                else if (DateTime.TryParse(raw, CultureInfo.InvariantCulture, DateTimeStyles.None, out var dt))
                    dmy = dt.ToString("d-M-yyyy", CultureInfo.InvariantCulture);
            }
        }
        string stateWord = _engineConnected ? "connected" : "disconnected";
        string baseStatus = $"Engine {stateWord} my lord, {_selectedProduct} @ {dmy}";
        string note = _productNotes.TryGetValue(_selectedProduct, out var n) ? n : "";
        _statusLabel.Text = string.IsNullOrEmpty(note) ? baseStatus : baseStatus + "  |  " + note;
        var p95 = Math.Max(_panels.Values.Where(v => !v.IsDisposed).Select(v => v.PaintP95()).DefaultIfEmpty(0).Max(), _paintTracker.P95());
        _paintTracker.Record(p95);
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
            if (p95 <= 0 && _panels.TryGetValue(_selectedPanel, out var active) && !active.IsDisposed)
                p95 = active.ForceSettlePaint();
            File.WriteAllText(Path.Combine(_cacheDir, "telemetry.json"), JsonSerializer.Serialize(new
            {
                cold_start_ms = _coldStartMs, ctor_ms = Math.Round(_ctorMs, 1), ctor_end_ms = _ctorEndMs, initial_load_ms = Math.Round(initialLoadMs, 1),
                panel_paint_p95_ms = p95, paint_budget_ms = 16, cold_start_budget_ms = 2000,
                colour_convention = _settings.ColourConvention, font_family = "Calibri"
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
        if (_tabPages.TryGetValue(id, out var tab))
        {
            _tabs.SelectedTab = tab;
            _selectedPanel = id;
            EnsurePanel(id);
            RefreshCurrentPanel(true);
        }
    }

    private void SwitchProduct(string product)
    {
        var p = product.ToUpperInvariant();
        List<string> codes;
        lock (_viewLock) codes = _view["registry_options"] is JsonArray reg ? reg.Select(x => x?["symbol"]?.ToString() ?? "").ToList() : new List<string>();
        if (!codes.Contains(p) && p != "SC") return;
        if (p == _selectedProduct) { RefreshCurrentPanel(true); return; }
        SelectProduct(p, "ticker_box");
    }

    protected override bool ProcessCmdKey(ref Message msg, Keys keyData)
    {
        if (keyData == (Keys.Control | Keys.K)) { _commandBox.Focus(); return true; }
        if (keyData == (Keys.Control | Keys.C)) { CopyActive(); return true; }
        if (keyData == (Keys.Control | Keys.S)) { SaveCsv(); return true; }
        if (keyData == Keys.F5) { _ = _socket.SendAsync("{\"type\":\"command\",\"value\":\"RUN\"}"); return true; }
        if (keyData >= Keys.F1 && keyData <= Keys.F9)
        {
            string[] ids = { "vol", "vrp", "skew", "spread", "greeks", "candidates", "health", "guide" };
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
}
