using System.Drawing;

namespace CnVolTerminal;

/// <summary>TabControl that reorders its tab pages by dragging a tab (or via an external grip handle).</summary>
public sealed class DraggableTabControl : TabControl
{
    private int _dragFrom = -1;
    private int _dropIndex = -1;
    private int _hoverIndex = -1;
    private Point _dragStart;

    public event Action? TabOrderChanged;

    public DraggableTabControl()
    {
        DoubleBuffered = true;
        AllowDrop = true;
    }

    public int DragFrom => _dragFrom;
    public int DropIndex => _dropIndex;
    public int HoverIndex => _hoverIndex;

    private int IndexAt(Point p)
    {
        for (int i = 0; i < TabCount; i++)
            if (GetTabRect(i).Contains(p)) return i;
        return -1;
    }

    private int InsertionAt(Point p)
    {
        for (int i = 0; i < TabCount; i++)
        {
            var r = GetTabRect(i);
            if (p.X < r.Left + r.Width / 2) return i;
        }
        return TabCount;
    }

    protected override void OnMouseDown(MouseEventArgs e)
    {
        base.OnMouseDown(e);
        if (e.Button != MouseButtons.Left) return;
        int hit = IndexAt(e.Location);
        if (hit >= 0)
        {
            _dragFrom = hit;
            _dropIndex = hit;
            _dragStart = e.Location;
        }
    }

    protected override void OnMouseMove(MouseEventArgs e)
    {
        base.OnMouseMove(e);
        if (_dragFrom >= 0 && e.Button == MouseButtons.Left)
        {
            if (Math.Abs(e.X - _dragStart.X) > 6 || Math.Abs(e.Y - _dragStart.Y) > 6)
            {
                _dropIndex = InsertionAt(e.Location);
                Cursor = Cursors.Hand;
                Invalidate();
            }
            return;
        }
        int hover = IndexAt(e.Location);
        if (hover != _hoverIndex) { _hoverIndex = hover; Invalidate(); }
        Cursor = hover >= 0 ? Cursors.Hand : Cursors.Default;
    }

    protected override void OnMouseUp(MouseEventArgs e)
    {
        base.OnMouseUp(e);
        if (_dragFrom < 0) return;
        int from = _dragFrom;
        int insert = _dropIndex;
        bool moved = Math.Abs(e.X - _dragStart.X) > 6 || Math.Abs(e.Y - _dragStart.Y) > 6;
        _dragFrom = -1;
        _dropIndex = -1;
        Cursor = Cursors.Default;
        if (moved)
        {
            MoveTab(from, insert);
            TabOrderChanged?.Invoke();
        }
        Invalidate();
    }

    protected override void OnMouseLeave(EventArgs e)
    {
        base.OnMouseLeave(e);
        if (_hoverIndex >= 0) { _hoverIndex = -1; Invalidate(); }
    }

    public void MoveTab(int from, int insert)
    {
        if (from < 0 || from >= TabCount) return;
        int target = insert > from ? insert - 1 : insert;
        target = Math.Clamp(target, 0, Math.Max(0, TabCount - 1));
        if (target == from) return;
        var page = TabPages[from];
        TabPages.RemoveAt(from);
        TabPages.Insert(target, page);
        SelectedTab = page;
    }

    public void SetHandleDrag(int fromTab, Point screenPoint)
    {
        if (fromTab < 0 || fromTab >= TabCount) return;
        _dragFrom = fromTab;
        _hoverIndex = -1;
        _dropIndex = InsertionAt(PointToClient(screenPoint));
        Invalidate();
    }

    public void CommitHandleDrag(bool commit)
    {
        if (_dragFrom < 0) return;
        int from = _dragFrom;
        int insert = _dropIndex;
        _dragFrom = -1;
        _dropIndex = -1;
        if (commit)
        {
            MoveTab(from, insert);
            TabOrderChanged?.Invoke();
        }
        Invalidate();
    }
}

/// <summary>Small grab handle shown beside a panel heading; drag it onto a tab to reorder tabs.</summary>
public sealed class DragGrip : Control
{
    public DragGrip()
    {
        DoubleBuffered = true;
        Size = new Size(20, 30);
        Cursor = Cursors.SizeAll;
        TabStop = false;
        BackColor = UiTokens.Canvas;
        AccessibleName = "Reorder tab";
    }

    protected override void OnPaint(PaintEventArgs e)
    {
        base.OnPaint(e);
        using var bg = new SolidBrush(BackColor);
        e.Graphics.FillRectangle(bg, ClientRectangle);
        using var dot = new SolidBrush(UiTokens.Muted);
        int cx = Width / 2, cy = Height / 2;
        for (int row = -1; row <= 1; row++)
            for (int col = 0; col <= 1; col++)
                e.Graphics.FillEllipse(dot, cx - 5 + col * 7, cy + row * 6 - 2, 3, 3);
    }
}
