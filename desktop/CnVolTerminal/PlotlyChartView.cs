using System.Reflection;
using System.Text.Json;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace CnVolTerminal;

/// <summary>Files the embedded Plotly page needs, extracted to the per-user cache directory.</summary>
internal static class ChartAssets
{
    public const string HostName = "cnvol.charts";
    public const string PageUrl = "https://cnvol.charts/chart.html";
    private static string? _webDir;

    public static string UserDataFolder =>
        Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "CnVolTerminal", "WebView2");

    public static string EnsureExtracted()
    {
        if (_webDir is not null) return _webDir;
        var dir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "CnVolTerminal", "web");
        Directory.CreateDirectory(dir);
        Extract("CnVolTerminal.plotly.min.js", Path.Combine(dir, "plotly.min.js"));
        Extract("CnVolTerminal.chart.html", Path.Combine(dir, "chart.html"));
        _webDir = dir;
        return dir;
    }

    private static void Extract(string resourceName, string target)
    {
        using var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream(resourceName);
        if (stream is null) return;
        var bytes = new byte[stream.Length];
        stream.ReadExactly(bytes);
        if (File.Exists(target) && new FileInfo(target).Length == bytes.Length && File.ReadAllBytes(target).AsSpan().SequenceEqual(bytes)) return;
        var tmp = target + ".tmp";
        File.WriteAllBytes(tmp, bytes);
        File.Move(tmp, target, true);
    }
}

/// <summary>Lazy WebView2 host that renders a Plotly chart and re-renders on new payloads.</summary>
public sealed class PlotlyChartView : UserControl
{
    private readonly string _kind;
    private readonly object _gate = new();
    private WebView2? _web;
    private Label? _fallback;
    private bool _initStarted;
    private bool _ready;
    private string? _pendingJson;

    public PlotlyChartView(string kind)
    {
        _kind = kind;
        Dock = DockStyle.Fill;
        BackColor = UiTokens.Surface;
        DoubleBuffered = true;
        AccessibleName = kind == "vol" ? "Volatility surface charts" : "Skew term chart";
    }

    public double PaintP95 => 0.0;

    public void SetPayload(string payloadJson)
    {
        lock (_gate) _pendingJson = payloadJson;
        if (_ready) Push();
        else EnsureInit();
    }

    protected override void OnVisibleChanged(EventArgs e)
    {
        base.OnVisibleChanged(e);
        if (Visible) EnsureInit();
    }

    protected override void OnHandleCreated(EventArgs e)
    {
        base.OnHandleCreated(e);
        if (Visible) EnsureInit();
    }

    private void EnsureInit()
    {
        if (_initStarted || IsDisposed || !IsHandleCreated || !Visible) return;
        _initStarted = true;
        _ = InitAsync();
    }

    private async Task InitAsync()
    {
        try
        {
            var webDir = ChartAssets.EnsureExtracted();
            var env = await CoreWebView2Environment.CreateAsync(null, ChartAssets.UserDataFolder);
            if (IsDisposed) return;
            void Create()
            {
                _web = new WebView2 { Dock = DockStyle.Fill, DefaultBackgroundColor = UiTokens.Surface };
                Controls.Add(_web);
            }
            if (InvokeRequired) BeginInvoke(Create); else Create();
            await _web!.EnsureCoreWebView2Async(env);
            if (IsDisposed) return;
            var core = _web.CoreWebView2;
            core.Settings.AreDefaultContextMenusEnabled = false;
            core.Settings.AreDevToolsEnabled = false;
            core.Settings.IsZoomControlEnabled = false;
            core.Settings.IsStatusBarEnabled = false;
            core.SetVirtualHostNameToFolderMapping(ChartAssets.HostName, webDir, CoreWebView2HostResourceAccessKind.Allow);
            core.NavigationCompleted += (_, args) =>
            {
                if (!args.IsSuccess) return;
                _ready = true;
                Push();
            };
            var nav = new Uri(ChartAssets.PageUrl + "?kind=" + _kind);
            core.Navigate(nav.ToString());
        }
        catch (Exception ex)
        {
            try { BeginInvoke(() => ShowFallback(ex.Message)); } catch { }
        }
    }

    private void ShowFallback(string message)
    {
        if (IsDisposed) return;
        if (_fallback is null)
        {
            _fallback = new Label
            {
                Dock = DockStyle.Fill,
                TextAlign = ContentAlignment.MiddleCenter,
                ForeColor = UiTokens.Muted,
                BackColor = UiTokens.Surface,
                Font = UiTokens.Body,
            };
            Controls.Add(_fallback);
            _fallback.BringToFront();
        }
        _fallback.Text = "Plotly charts need the Microsoft Edge WebView2 Runtime.\n" + message;
    }

    private void Push()
    {
        string? json;
        lock (_gate) json = _pendingJson;
        if (!_ready || json is null) return;
        var web = _web;
        if (web?.CoreWebView2 is null) return;
        var script = "window.__renderFromJson(" + JsonSerializer.Serialize(_kind) + "," + JsonSerializer.Serialize(json) + ");";
        _ = web.CoreWebView2.ExecuteScriptAsync(script);
    }

    protected override void Dispose(bool disposing)
    {
        if (disposing)
        {
            try { _web?.Dispose(); } catch { }
            _web = null;
        }
        base.Dispose(disposing);
    }
}
