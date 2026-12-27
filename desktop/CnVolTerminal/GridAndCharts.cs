using System.Diagnostics;
using System.Drawing.Drawing2D;
using System.Globalization;
using System.Text.Json.Nodes;
using CnVolProtocol;

namespace CnVolTerminal;

public sealed class BufferedGrid : DataGridView
{
    private IReadOnlyList<string[]> _rows = Array.Empty<string[]>();
    private string[] _headers = Array.Empty<string>();
    private readonly PaintBudgetTracker _paintTracker = new();

    public BufferedGrid()
    {
        VirtualMode = true;
        DoubleBuffered = true;
        BackgroundColor = UiTokens.Surface;
        GridColor = UiTokens.Rule;
        BorderStyle = BorderStyle.None;
        AllowUserToAddRows = false;
        AllowUserToDeleteRows = false;
        AllowUserToResizeRows = false;
        ReadOnly = true;
        SelectionMode = DataGridViewSelectionMode.FullRowSelect;
        MultiSelect = false;
        RowHeadersVisible = false;
        ColumnHeadersHeightSizeMode = DataGridViewColumnHeadersHeightSizeMode.DisableResizing;
        ColumnHeadersHeight = 34;
        RowTemplate.Height = 28;
        EnableHeadersVisualStyles = false;
        ColumnHeadersBorderStyle = DataGridViewHeaderBorderStyle.Single;
        CellBorderStyle = DataGridViewCellBorderStyle.SingleHorizontal;
        ColumnHeadersDefaultCellStyle.BackColor = UiTokens.Toolbar;
        ColumnHeadersDefaultCellStyle.ForeColor = UiTokens.Ink;
        ColumnHeadersDefaultCellStyle.Font = UiTokens.TableHead;
        ColumnHeadersDefaultCellStyle.Padding = new Padding(6, 0, 6, 0);
        DefaultCellStyle.BackColor = UiTokens.Surface;
        DefaultCellStyle.ForeColor = UiTokens.Ink;
        DefaultCellStyle.Font = UiTokens.Body;
        DefaultCellStyle.Padding = new Padding(6, 0, 6, 0);
        DefaultCellStyle.SelectionBackColor = UiTokens.Selection;
        DefaultCellStyle.SelectionForeColor = UiTokens.Ink;
        CellValueNeeded += OnCellValueNeeded;
    }

    public IReadOnlyList<string[]> DataRows => _rows;
    public string[] Headers => _headers;
    public double PaintP95 => _paintTracker.P95();

    public void SetData(string[] headers, IReadOnlyList<string[]> rows)
    {
        foreach (var h in headers)
            if (!LabelRules.IsValidLabel(h)) throw new ArgumentException($"Invalid label: {h}");
        _headers = headers.ToArray();
        _rows = rows;
        if (Columns.Count != _headers.Length)
        {
            Columns.Clear();
            foreach (var h in _headers) Columns.Add(new DataGridViewTextBoxColumn { HeaderText = h, MinimumWidth = 50 });
        }
        else
        {
            for (int i = 0; i < _headers.Length; i++) Columns[i].HeaderText = _headers[i];
        }
        for (int col = 0; col < _headers.Length; col++)
        {
            bool numeric = rows.Count > 0;
            foreach (var r in rows.Take(50))
            {
                if (col >= r.Length) continue;
                var v = r[col].Replace("%", "").Replace("pct", "", StringComparison.OrdinalIgnoreCase).Trim();
                if (v.Length == 0 || !double.TryParse(v, NumberStyles.Float, CultureInfo.InvariantCulture, out _))
                {
                    numeric = false;
                    break;
                }
            }
            Columns[col].DefaultCellStyle.Alignment = numeric ? DataGridViewContentAlignment.MiddleRight : DataGridViewContentAlignment.MiddleLeft;
        }
        RowCount = _rows.Count;
        Invalidate();
    }

    private void OnCellValueNeeded(object? sender, DataGridViewCellValueEventArgs e)
    {
        if (e.RowIndex < 0 || e.RowIndex >= _rows.Count) return;
        var row = _rows[e.RowIndex];
        e.Value = e.ColumnIndex < row.Length ? row[e.ColumnIndex] : "";
    }

    protected override void OnPaint(PaintEventArgs e)
    {
        var sw = Stopwatch.StartNew();
        base.OnPaint(e);
        sw.Stop();
        _paintTracker.Record(sw.Elapsed.TotalMilliseconds);
    }
}

public sealed class HeatmapControl : Control
{
    private List<(int R, int C, double Value, double Norm)> _cells = new();
    private int _rows, _cols;
    private readonly PaintBudgetTracker _paintTracker = new();

    public HeatmapControl()
    {
        DoubleBuffered = true;
        BackColor = UiTokens.Surface;
        Font = UiTokens.Body;
    }

    public double PaintP95 => _paintTracker.P95();

    public void SetCells(JsonArray? cells)
    {
        var list = new List<(int, int, double, double)>();
        int mr = 0, mc = 0;
        if (cells is not null)
        {
            foreach (var item in cells)
            {
                if (item is not JsonArray a || a.Count < 4) continue;
                int r = a[0]?.GetValue<int>() ?? 0, c = a[1]?.GetValue<int>() ?? 0;
                double v = a[2]?.GetValue<double>() ?? 0, n = a[3]?.GetValue<double>() ?? 0;
                list.Add((r, c, v, Math.Clamp(n, 0, 1)));
                mr = Math.Max(mr, r + 1);
                mc = Math.Max(mc, c + 1);
            }
        }
        _cells = list;
        _rows = Math.Max(1, mr);
        _cols = Math.Max(1, mc);
        Invalidate();
    }

    protected override void OnPaint(PaintEventArgs e)
    {
        var sw = Stopwatch.StartNew();
        base.OnPaint(e);
        var g = e.Graphics;
        g.SmoothingMode = SmoothingMode.None;
        using var bg = new SolidBrush(UiTokens.Surface);
        g.FillRectangle(bg, ClientRectangle);
        float cw = Math.Max(2f, (Width - 4f) / _cols);
        float ch = Math.Max(2f, (Height - 4f) / _rows);
        foreach (var (r, c, _, n) in _cells)
        {
            Color col = UiTokens.Blend(UiTokens.Surface, UiTokens.Accent, n);
            using var brush = new SolidBrush(col);
            g.FillRectangle(brush, 2 + c * cw, 2 + r * ch, Math.Max(1f, cw - 1f), Math.Max(1f, ch - 1f));
        }
        sw.Stop();
        _paintTracker.Record(sw.Elapsed.TotalMilliseconds);
    }

}

public sealed class PolylineControl : Control
{
    private List<List<PointF>> _series = new();
    private readonly PaintBudgetTracker _paintTracker = new();

    public PolylineControl()
    {
        DoubleBuffered = true;
        BackColor = UiTokens.Surface;
        Font = UiTokens.Body;
    }

    public double PaintP95 => _paintTracker.P95();

    public void SetPolylines(IEnumerable<JsonArray?> polylines)
    {
        var raw = new List<List<(double X, double Y)>>();
        foreach (var poly in polylines)
        {
            var pts = new List<(double, double)>();
            if (poly is not null)
                foreach (var item in poly)
                    if (item is JsonArray a && a.Count >= 2)
                        pts.Add((a[0]?.GetValue<double>() ?? 0, a[1]?.GetValue<double>() ?? 0));
            if (pts.Count >= 2) raw.Add(pts);
        }
        var all = raw.SelectMany(p => p).ToList();
        var series = new List<List<PointF>>();
        if (all.Count > 0)
        {
            double xmin = all.Min(p => p.Item1), xmax = all.Max(p => p.Item1);
            double ymin = all.Min(p => p.Item2), ymax = all.Max(p => p.Item2);
            double dx = Math.Max(xmax - xmin, 1e-9), dy = Math.Max(ymax - ymin, 1e-9);
            foreach (var line in raw)
                series.Add(line.Select(p => new PointF((float)((p.Item1 - xmin) / dx), (float)((p.Item2 - ymin) / dy))).ToList());
        }
        _series = series;
        Invalidate();
    }

    protected override void OnPaint(PaintEventArgs e)
    {
        var sw = Stopwatch.StartNew();
        base.OnPaint(e);
        var g = e.Graphics;
        g.SmoothingMode = SmoothingMode.AntiAlias;
        using var bg = new SolidBrush(UiTokens.Surface);
        g.FillRectangle(bg, ClientRectangle);
        using var gridPen = new Pen(UiTokens.Rule, 1f);
        for (int i = 1; i <= 3; i++)
        {
            float y = Height * i / 4f;
            g.DrawLine(gridPen, 6, y, Math.Max(8, Width - 8), y);
        }
        for (int i = 0; i < _series.Count; i++)
        {
            var col = UiTokens.SeriesPalette[i % UiTokens.SeriesPalette.Length];
            using var pen = new Pen(col, 2f);
            var scaled = _series[i].Select(p => new PointF(8 + p.X * Math.Max(10, Width - 16), Height - 8 - p.Y * Math.Max(10, Height - 16))).ToArray();
            if (scaled.Length >= 2) g.DrawLines(pen, scaled);
        }
        sw.Stop();
        _paintTracker.Record(sw.Elapsed.TotalMilliseconds);
    }
}

public static class PanelJson
{
    public static List<string[]> Rows(JsonNode? section)
    {
        var outRows = new List<string[]>();
        if (section?["rows"] is JsonArray arr)
            foreach (var item in arr)
                if (item is JsonArray r) outRows.Add(r.Select(x => x?.ToString() ?? "").ToArray());
        return outRows;
    }

    public static List<string[]> RootRows(JsonNode? root, string key)
    {
        var outRows = new List<string[]>();
        if (root?[key] is JsonArray arr)
            foreach (var item in arr)
                if (item is JsonArray r) outRows.Add(r.Select(x => x?.ToString() ?? "").ToArray());
        return outRows;
    }
}
