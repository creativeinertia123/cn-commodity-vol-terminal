using System.Diagnostics;
using System.Globalization;
using System.Text.Json.Nodes;
using CnVolProtocol;

namespace CnVolTerminal;

public sealed class BufferedGrid : DataGridView
{
    private List<string[]> _rows = new();
    private string[] _headers = Array.Empty<string>();
    private readonly PaintBudgetTracker _paintTracker = new();
    private string _emptyTitle = "";
    private string _emptyDetail = "";
    private int _hoverRow = -1;
    private int _dragColumn = -1;
    private int _dragStartX;
    private bool _dragArmed;
    private bool _draggingColumn;
    private int _dropGuideX = -1;
    private bool _rowDragArmed;
    private bool _draggingRow;
    private int _rowDragFrom = -1;
    private int _rowDragStartY;
    private int _rowDropIndex = -1;
    private bool _suppressRowEvent;
    private int _paintCount;
    private readonly List<int> _view = new();
    private readonly Dictionary<int, string> _filters = new();
    private int _sortColumn = -1;
    private bool _sortAsc = true;
    public event Action? DataChanged;

    public BufferedGrid()
    {
        VirtualMode = true;
        DoubleBuffered = true;
        BackgroundColor = UiTokens.Surface;
        GridColor = UiTokens.GridLine;
        BorderStyle = BorderStyle.None;
        AllowUserToAddRows = false;
        AllowUserToDeleteRows = false;
        AllowUserToResizeRows = false;
        AllowUserToOrderColumns = false;
        ReadOnly = true;
        SelectionMode = DataGridViewSelectionMode.FullRowSelect;
        MultiSelect = false;
        RowHeadersVisible = true;
        RowHeadersWidth = 46;
        RowHeadersWidthSizeMode = DataGridViewRowHeadersWidthSizeMode.DisableResizing;
        ColumnHeadersHeightSizeMode = DataGridViewColumnHeadersHeightSizeMode.DisableResizing;
        ColumnHeadersHeight = 40;
        RowTemplate.Height = 32;
        EnableHeadersVisualStyles = false;
        ColumnHeadersBorderStyle = DataGridViewHeaderBorderStyle.None;
        CellBorderStyle = DataGridViewCellBorderStyle.SingleHorizontal;
        AutoSizeColumnsMode = DataGridViewAutoSizeColumnsMode.Fill;
        ScrollBars = ScrollBars.Vertical;
        ColumnHeadersDefaultCellStyle.BackColor = UiTokens.Toolbar;
        ColumnHeadersDefaultCellStyle.ForeColor = UiTokens.Ink;
        ColumnHeadersDefaultCellStyle.SelectionBackColor = UiTokens.Toolbar;
        ColumnHeadersDefaultCellStyle.SelectionForeColor = UiTokens.Ink;
        ColumnHeadersDefaultCellStyle.Font = UiTokens.TableHead;
        ColumnHeadersDefaultCellStyle.Padding = new Padding(10, 0, 10, 0);
        ColumnHeadersDefaultCellStyle.Alignment = DataGridViewContentAlignment.MiddleLeft;
        RowHeadersDefaultCellStyle.BackColor = UiTokens.Toolbar;
        RowHeadersDefaultCellStyle.ForeColor = UiTokens.Muted;
        RowHeadersDefaultCellStyle.SelectionBackColor = UiTokens.Toolbar;
        RowHeadersDefaultCellStyle.SelectionForeColor = UiTokens.Muted;
        RowHeadersDefaultCellStyle.Font = UiTokens.Body;
        DefaultCellStyle.BackColor = UiTokens.Surface;
        DefaultCellStyle.ForeColor = UiTokens.Ink;
        DefaultCellStyle.Font = UiTokens.Body;
        DefaultCellStyle.Padding = new Padding(10, 0, 10, 0);
        DefaultCellStyle.Alignment = DataGridViewContentAlignment.MiddleLeft;
        DefaultCellStyle.SelectionBackColor = UiTokens.Selection;
        DefaultCellStyle.SelectionForeColor = UiTokens.Ink;
        AlternatingRowsDefaultCellStyle.BackColor = UiTokens.SurfaceAlt;
        AlternatingRowsDefaultCellStyle.ForeColor = UiTokens.Ink;
        AlternatingRowsDefaultCellStyle.SelectionBackColor = UiTokens.Selection;
        AlternatingRowsDefaultCellStyle.SelectionForeColor = UiTokens.Ink;
        CellValueNeeded += OnCellValueNeeded;
        CellMouseEnter += OnCellMouseEnter;
        CellMouseLeave += OnCellMouseLeave;
        MouseDown += OnGridMouseDown;
        MouseMove += OnGridMouseMove;
        MouseUp += OnGridMouseUp;
        MouseLeave += (_, _) => { if (!_draggingColumn && !_draggingRow) Cursor = Cursors.Default; };
    }

    public event Action<string>? RowActivated;

    public IReadOnlyList<string[]> DataRows => _rows;
    public string[] Headers => _headers;
    public double PaintP95 => _paintTracker.P95();

    public void SetData(string[] headers, IReadOnlyList<string[]> rows)
    {
        foreach (var h in headers)
            if (!LabelRules.IsValidLabel(h)) throw new ArgumentException($"Invalid label: {h}");
        bool structureChanged = _headers.Length != headers.Length || !_headers.SequenceEqual(headers);
        _headers = headers.ToArray();
        _rows = rows.Select(r => r.ToArray()).ToList();
        if (structureChanged) { _sortColumn = -1; _sortAsc = true; }
        if (Columns.Count != _headers.Length)
        {
            Columns.Clear();
            foreach (var h in _headers)
                Columns.Add(new DataGridViewTextBoxColumn
                {
                    HeaderText = h, MinimumWidth = 64, SortMode = DataGridViewColumnSortMode.NotSortable,
                    AutoSizeMode = DataGridViewAutoSizeColumnMode.Fill,
                });
        }
        else if (structureChanged)
        {
            for (int i = 0; i < _headers.Length; i++) Columns[i].HeaderText = _headers[i];
        }
        for (int col = 0; col < _headers.Length; col++)
        {
            int maxLen = _headers[col].Length;
            foreach (var r in _rows.Take(200))
                if (col < r.Length) maxLen = Math.Max(maxLen, r[col].Length);
            Columns[col].DefaultCellStyle.Alignment = DataGridViewContentAlignment.MiddleLeft;
            Columns[col].DefaultCellStyle.Font = col == 0 ? UiTokens.TableStrong : UiTokens.Body;
            Columns[col].FillWeight = Math.Clamp(maxLen * 7.5f + 36f, 70f, 320f);
        }
        ApplySortHeader();
        RebuildView(true);
        DataChanged?.Invoke();
    }

    private void ApplySortHeader()
    {
        for (int i = 0; i < _headers.Length && i < Columns.Count; i++)
            Columns[i].HeaderText = _sortColumn == i ? _headers[i] + (_sortAsc ? " \u25B2" : " \u25BC") : _headers[i];
    }

    private static int CompareCell(string a, string b)
    {
        if (double.TryParse(a.Replace("%", "").Replace(",", ""), NumberStyles.Any, CultureInfo.InvariantCulture, out var na) &&
            double.TryParse(b.Replace("%", "").Replace(",", ""), NumberStyles.Any, CultureInfo.InvariantCulture, out var nb))
            return na.CompareTo(nb);
        return string.Compare(a, b, StringComparison.OrdinalIgnoreCase);
    }

    private static bool MatchesFilter(string cell, string filter)
    {
        var f = filter.Trim();
        if (f.Length == 0) return true;
        string op = "";
        foreach (var cand in new[] { ">=", "<=", ">", "<", "=" })
            if (f.StartsWith(cand)) { op = cand; f = f[cand.Length..].Trim(); break; }
        if (op.Length > 0)
        {
            return double.TryParse(cell.Replace("%", "").Replace(",", ""), NumberStyles.Any, CultureInfo.InvariantCulture, out var cv) &&
                   double.TryParse(f.Replace("%", "").Replace(",", ""), NumberStyles.Any, CultureInfo.InvariantCulture, out var fv) &&
                   op switch { ">=" => cv >= fv, "<=" => cv <= fv, ">" => cv > fv, "<" => cv < fv, _ => Math.Abs(cv - fv) < 1e-9 };
        }
        return cell.Contains(f, StringComparison.OrdinalIgnoreCase);
    }

    private void RebuildView(bool keepSilent = false)
    {
        var next = new List<int>(_rows.Count);
        for (int i = 0; i < _rows.Count; i++)
        {
            var r = _rows[i];
            bool ok = true;
            foreach (var kv in _filters)
            {
                string cell = kv.Key < r.Length ? r[kv.Key] : "";
                if (!MatchesFilter(cell, kv.Value)) { ok = false; break; }
            }
            if (ok) next.Add(i);
        }
        if (_sortColumn >= 0 && _sortColumn < _headers.Length)
        {
            int col = _sortColumn;
            bool asc = _sortAsc;
            next.Sort((x, y) =>
            {
                string a = col < _rows[x].Length ? _rows[x][col] : "";
                string b = col < _rows[y].Length ? _rows[y][col] : "";
                int c = CompareCell(a, b);
                return asc ? c : -c;
            });
        }
        string? keepKey = null;
        try { keepKey = CurrentRow is not null ? CurrentFirstCell() : null; } catch { }
        _view.Clear();
        _view.AddRange(next);
        _suppressRowEvent = true;
        try
        {
            RowCount = _view.Count;
            if (RowCount == 0) ClearSelection();
            else if (!string.IsNullOrEmpty(keepKey)) SelectFirstColumnValue(keepKey);
        }
        finally { _suppressRowEvent = false; }
        Invalidate();
    }

    public void SetColumnFilter(int column, string? text)
    {
        if (string.IsNullOrWhiteSpace(text)) _filters.Remove(column);
        else _filters[column] = text!;
        RebuildView(true);
    }

    public string? GetColumnFilter(int column) => _filters.TryGetValue(column, out var v) ? v : null;

    public void ToggleSort(int column)
    {
        if (column < 0 || column >= _headers.Length) return;
        if (_sortColumn != column) { _sortColumn = column; _sortAsc = true; }
        else if (_sortAsc) _sortAsc = false;
        else { _sortColumn = -1; _sortAsc = true; }
        ApplySortHeader();
        RebuildView(true);
    }

    public IReadOnlyList<string[]> ViewRows => _view.Select(i => _rows[i]).ToList();

    public void SetEmptyState(string title, string detail)
    {
        title ??= "";
        detail ??= "";
        if (_emptyTitle == title && _emptyDetail == detail) return;
        _emptyTitle = title;
        _emptyDetail = detail;
        AccessibleDescription = string.IsNullOrEmpty(title) ? "" : (string.IsNullOrEmpty(detail) ? title : title + ". " + detail);
        if (_rows.Count == 0) Invalidate();
    }

    public void SelectFirstColumnValue(string value)
    {
        if (_rows.Count == 0 || RowCount == 0) return;
        int pick = 0;
        if (!string.IsNullOrEmpty(value))
            for (int i = 0; i < _view.Count; i++)
                if (_rows[_view[i]].Length > 0 && _rows[_view[i]][0] == value) { pick = i; break; }
        _suppressRowEvent = true;
        try
        {
            ClearSelection();
            var row = Rows[Math.Min(pick, RowCount - 1)];
            row.Selected = true;
            CurrentCell = row.Cells[0];
        }
        finally { _suppressRowEvent = false; }
    }

    public string? CurrentFirstCell()
    {
        var row = CurrentRow;
        if (row is null) return null;
        int idx = row.Index;
        if (idx < 0 || idx >= _view.Count) return null;
        int srcIdx = _view[idx];
        if (srcIdx < 0 || srcIdx >= _rows.Count) return null;
        var src = _rows[srcIdx];
        return src.Length > 0 ? src[0] : null;
    }

    protected override void OnSelectionChanged(EventArgs e)
    {
        base.OnSelectionChanged(e);
        if (_suppressRowEvent) return;
        var key = CurrentFirstCell();
        if (!string.IsNullOrEmpty(key)) RowActivated?.Invoke(key);
    }

    private void OnCellValueNeeded(object? sender, DataGridViewCellValueEventArgs e)
    {
        if (e.RowIndex < 0 || e.RowIndex >= _view.Count) return;
        if (e.ColumnIndex < 0) { e.Value = (e.RowIndex + 1).ToString(); return; }
        var row = _rows[_view[e.RowIndex]];
        e.Value = e.ColumnIndex < row.Length ? row[e.ColumnIndex] : "";
    }

    private void SetHoverRow(int rowIndex)
    {
        if (rowIndex < 0 || rowIndex >= RowCount) rowIndex = -1;
        if (rowIndex == _hoverRow) return;
        int old = _hoverRow;
        _hoverRow = rowIndex;
        if (old >= 0 && old < RowCount) Rows[old].DefaultCellStyle.BackColor = Color.Empty;
        if (_hoverRow >= 0) Rows[_hoverRow].DefaultCellStyle.BackColor = UiTokens.RowHover;
    }

    private void OnCellMouseEnter(object? sender, DataGridViewCellEventArgs e) => SetHoverRow(e.RowIndex);

    private void OnCellMouseLeave(object? sender, DataGridViewCellEventArgs e) => SetHoverRow(-1);

    private List<(DataGridViewColumn Column, int Left, int Width)> DisplayOrder()
    {
        var cols = Columns.Cast<DataGridViewColumn>().Where(c => c.Visible).OrderBy(c => c.DisplayIndex).ToList();
        var list = new List<(DataGridViewColumn, int, int)>();
        int x = 0;
        foreach (var c in cols) { list.Add((c, x, c.Width)); x += c.Width; }
        return list;
    }

    private bool ColumnEdge(int columnIndex, int x)
    {
        foreach (var (col, left, width) in DisplayOrder())
            if (col.Index == columnIndex) return x <= left + 3 || x >= left + width - 3;
        return false;
    }

    private void OnGridMouseDown(object? sender, MouseEventArgs e)
    {
        ResetDrag();
        ResetRowDrag();
        if (e.Button != MouseButtons.Left) return;
        var hit = HitTest(e.X, e.Y);
        if (hit.Type == DataGridViewHitTestType.ColumnHeader && hit.ColumnIndex >= 0)
        {
            if (ColumnEdge(hit.ColumnIndex, e.X)) return;
            _dragArmed = true;
            _dragColumn = hit.ColumnIndex;
            _dragStartX = e.X;
            return;
        }
        if (hit.Type == DataGridViewHitTestType.Cell && hit.RowIndex >= 0)
        {
            _rowDragArmed = true;
            _rowDragFrom = hit.RowIndex;
            _rowDragStartY = e.Y;
        }
    }

    private void OnGridMouseMove(object? sender, MouseEventArgs e)
    {
        if (_dragArmed && _dragColumn >= 0 && e.Button == MouseButtons.Left)
        {
            if (!_draggingColumn && Math.Abs(e.X - _dragStartX) > 6) _draggingColumn = true;
            if (_draggingColumn)
            {
                _dropGuideX = DropGuideX(e.X);
                Cursor = Cursors.SizeWE;
                Invalidate();
            }
            return;
        }
        if (_rowDragArmed && _rowDragFrom >= 0 && e.Button == MouseButtons.Left)
        {
            if (!_draggingRow && Math.Abs(e.Y - _rowDragStartY) > 6) _draggingRow = true;
            if (_draggingRow)
            {
                _rowDropIndex = RowInsertAt(e.Y);
                Cursor = Cursors.SizeNS;
                Invalidate();
            }
            return;
        }
        if ((_dragArmed || _rowDragArmed) && e.Button != MouseButtons.Left)
        {
            ResetDrag();
            ResetRowDrag();
            return;
        }
        var hit = HitTest(e.X, e.Y);
        Cursor = hit.Type == DataGridViewHitTestType.ColumnHeader && !ColumnEdge(hit.ColumnIndex, e.X) ? Cursors.Hand : Cursors.Default;
    }

    private int DropGuideX(int x)
    {
        var order = DisplayOrder();
        foreach (var (_, left, width) in order)
            if (x < left + width / 2) return left;
        return order.Count > 0 ? order[^1].Left + order[^1].Width : 0;
    }

    private int RowInsertAt(int y)
    {
        if (RowCount == 0) return 0;
        for (int i = 0; i < RowCount; i++)
        {
            var rect = GetRowDisplayRectangle(i, true);
            if (rect.Height <= 0) continue;
            if (y < rect.Top + rect.Height / 2) return i;
        }
        return RowCount;
    }

    private void MoveDraggedColumn(int x)
    {
        if (_dragColumn < 0 || _dragColumn >= Columns.Count) return;
        var order = DisplayOrder();
        var dragged = Columns[_dragColumn];
        int insert = 0;
        foreach (var (_, left, width) in order)
            if (x >= left + width / 2) insert++;
        var cols = order.Select(t => t.Column).ToList();
        int from = cols.IndexOf(dragged);
        if (from < 0) return;
        cols.RemoveAt(from);
        if (insert > from) insert--;
        insert = Math.Clamp(insert, 0, cols.Count);
        cols.Insert(insert, dragged);
        for (int i = 0; i < cols.Count; i++) cols[i].DisplayIndex = i;
    }

    private void MoveDraggedRow(int insert)
    {
        if (_rowDragFrom < 0 || _rowDragFrom >= _view.Count) return;
        int from = _rowDragFrom;
        int target = insert > from ? insert - 1 : insert;
        target = Math.Clamp(target, 0, _view.Count - 1);
        if (target == from) return;
        int fromSrc = _view[from], targetSrc = _view[target];
        var row = _rows[fromSrc];
        _rows.RemoveAt(fromSrc);
        _rows.Insert(targetSrc, row);
        RebuildView(true);
    }

    private void ResetDrag()
    {
        _dragArmed = false;
        _draggingColumn = false;
        _dragColumn = -1;
        _dropGuideX = -1;
        Cursor = Cursors.Default;
    }

    private void ResetRowDrag()
    {
        _rowDragArmed = false;
        _draggingRow = false;
        _rowDragFrom = -1;
        _rowDropIndex = -1;
        Cursor = Cursors.Default;
    }

    private void OnGridMouseUp(object? sender, MouseEventArgs e)
    {
        int clickCol = _dragColumn;
        bool wasHeaderClick = _dragArmed && !_draggingColumn && clickCol >= 0;
        if (_draggingColumn && _dragColumn >= 0 && _dragColumn < Columns.Count)
            MoveDraggedColumn(e.X);
        else if (_draggingRow && _rowDropIndex >= 0)
            MoveDraggedRow(_rowDropIndex);
        ResetDrag();
        ResetRowDrag();
        if (wasHeaderClick) ToggleSort(clickCol);
        Invalidate();
    }

    protected override void OnRowPostPaint(DataGridViewRowPostPaintEventArgs e)
    {
        base.OnRowPostPaint(e);
        var bounds = new Rectangle(e.RowBounds.Left, e.RowBounds.Top, RowHeadersWidth, e.RowBounds.Height);
        TextRenderer.DrawText(e.Graphics, (e.RowIndex + 1).ToString(), UiTokens.Body, bounds, UiTokens.Muted,
            TextFormatFlags.VerticalCenter | TextFormatFlags.HorizontalCenter | TextFormatFlags.NoPrefix);
    }

    protected override void OnPaint(PaintEventArgs e)
    {
        var sw = Stopwatch.StartNew();
        base.OnPaint(e);
        if (ColumnHeadersVisible)
        {
            int y = ColumnHeadersHeight - 1;
            using var rule = new Pen(UiTokens.Rule, 1f);
            using var accent = new Pen(UiTokens.Accent, 2f);
            e.Graphics.DrawLine(rule, 0, y, Width, y);
            if (Columns.Count > 0)
            {
                int firstWidth = Columns.Cast<DataGridViewColumn>().Where(c => c.Visible).OrderBy(c => c.DisplayIndex).Select(c => c.Width).DefaultIfEmpty(0).First();
                e.Graphics.DrawLine(accent, 0, y, Math.Min(Width, firstWidth), y);
            }
            TextRenderer.DrawText(e.Graphics, "#", UiTokens.Body, new Rectangle(0, 0, RowHeadersWidth, ColumnHeadersHeight),
                UiTokens.Muted, TextFormatFlags.VerticalCenter | TextFormatFlags.HorizontalCenter | TextFormatFlags.NoPrefix);
        }
        if (_rows.Count == 0 && !string.IsNullOrEmpty(_emptyTitle))
        {
            var area = new Rectangle(12, ColumnHeadersHeight + 4, Math.Max(20, Width - 24), Math.Max(20, Height - ColumnHeadersHeight - 8));
            int midY = area.Top + Math.Max(0, area.Height / 2 - 44);
            TextRenderer.DrawText(e.Graphics, _emptyTitle, UiTokens.TableStrong, new Rectangle(area.Left, midY, area.Width, 28),
                UiTokens.Ink, TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter | TextFormatFlags.WordBreak | TextFormatFlags.NoPrefix);
            if (!string.IsNullOrEmpty(_emptyDetail))
                TextRenderer.DrawText(e.Graphics, _emptyDetail, UiTokens.Body, new Rectangle(area.Left + 40, midY + 30, Math.Max(40, area.Width - 80), 72),
                    UiTokens.Muted, TextFormatFlags.HorizontalCenter | TextFormatFlags.Top | TextFormatFlags.WordBreak | TextFormatFlags.NoPrefix);
        }
        if (_draggingColumn && _dropGuideX >= 0)
        {
            using var guide = new Pen(UiTokens.Accent, 3f);
            e.Graphics.DrawLine(guide, _dropGuideX, 2, _dropGuideX, ColumnHeadersHeight - 2);
        }
        if (_draggingRow && _rowDropIndex >= 0 && RowCount > 0)
        {
            float y;
            if (_rowDropIndex >= RowCount)
            {
                var last = GetRowDisplayRectangle(RowCount - 1, true);
                y = last.Bottom;
            }
            else
            {
                var rect = GetRowDisplayRectangle(_rowDropIndex, true);
                y = rect.Top;
            }
            using var guide = new Pen(UiTokens.Accent, 3f);
            e.Graphics.DrawLine(guide, 2, y, Width - 2, y);
        }
        sw.Stop();
        // First paints include JIT and GDI warm-up; record steady-state repaint time only.
        if (++_paintCount > 2) _paintTracker.Record(sw.Elapsed.TotalMilliseconds);
    }
}

public sealed class GridHost : Panel
{
    public BufferedGrid Grid { get; }
    private readonly Panel _bar;
    private readonly List<TextBox> _boxes = new();
    private bool _layingOut;

    public GridHost(BufferedGrid grid)
    {
        Grid = grid;
        Dock = DockStyle.Fill;
        BackColor = UiTokens.Canvas;
        Margin = new Padding(0);
        _bar = new Panel { Dock = DockStyle.Top, Height = 30, BackColor = UiTokens.Canvas };
        Grid.Dock = DockStyle.Fill;
        Controls.Add(Grid);
        Controls.Add(_bar);
        Grid.DataChanged += RebuildBoxes;
        Grid.Layout += (_, _) => LayoutBoxes();
        Grid.ColumnWidthChanged += (_, _) => LayoutBoxes();
        Grid.ColumnDisplayIndexChanged += (_, _) => LayoutBoxes();
        _bar.Resize += (_, _) => LayoutBoxes();
        RebuildBoxes();
    }

    private void RebuildBoxes()
    {
        if (_layingOut) return;
        _layingOut = true;
        try
        {
            int n = Grid.Columns.Count;
            if (_boxes.Count != n)
            {
                _bar.Controls.Clear();
                _boxes.Clear();
                for (int i = 0; i < n; i++)
                {
                    var box = new TextBox
                    {
                        BorderStyle = BorderStyle.FixedSingle, BackColor = UiTokens.Surface, ForeColor = UiTokens.Ink,
                        Font = UiTokens.Body, Height = 24, PlaceholderText = "Filter",
                        AccessibleName = "Filter " + (i < Grid.Headers.Length ? Grid.Headers[i] : ""),
                    };
                    int col = i;
                    box.TextChanged += (_, _) => Grid.SetColumnFilter(col, box.Text);
                    var existing = Grid.GetColumnFilter(i);
                    if (!string.IsNullOrEmpty(existing)) box.Text = existing;
                    _boxes.Add(box);
                    _bar.Controls.Add(box);
                }
            }
            LayoutBoxes();
        }
        finally { _layingOut = false; }
    }

    private void LayoutBoxes()
    {
        if (_layingOut) return;
        _layingOut = true;
        try
        {
            for (int i = 0; i < _boxes.Count && i < Grid.Columns.Count; i++)
            {
                var rect = Grid.GetColumnDisplayRectangle(i, false);
                var box = _boxes[i];
                box.Visible = Grid.Columns[i].Visible && rect.Width > 0;
                box.Left = Math.Max(0, rect.Left);
                box.Top = 3;
                box.Width = Math.Max(24, rect.Width - 2);
            }
        }
        finally { _layingOut = false; }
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
