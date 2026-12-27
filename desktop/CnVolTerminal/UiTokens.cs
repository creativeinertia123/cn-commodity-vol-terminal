using System.Drawing;

namespace CnVolTerminal;

/// <summary>
/// Single design-token source for every colour and font on every screen.
/// Hallmark Floor: tokens only beyond this block; deslop: Calibri everywhere, warm eye-friendly paper,
/// one level-1 heading per screen and level-1 body text, no footnotes or sub-captions.
/// </summary>
public static class UiTokens
{
    public static readonly Color Canvas = Color.FromArgb(244, 241, 234);      // warm paper, low glare
    public static readonly Color Surface = Color.FromArgb(251, 250, 247);     // clean card/table surface
    public static readonly Color Toolbar = Color.FromArgb(234, 230, 222);     // secondary neutral
    public static readonly Color Rule = Color.FromArgb(212, 206, 194);        // 1px hairline
    public static readonly Color Ink = Color.FromArgb(31, 37, 43);            // primary text
    public static readonly Color Muted = Color.FromArgb(88, 96, 104);         // secondary text
    public static readonly Color Accent = Color.FromArgb(31, 92, 139);        // single action/series accent
    public static readonly Color AccentSoft = Color.FromArgb(222, 233, 242);  // focus wash
    public static readonly Color Selection = Color.FromArgb(206, 224, 238);   // row selection
    public static readonly Color White = Color.FromArgb(255, 255, 255);
    public static readonly Color OkText = Color.FromArgb(27, 122, 75);
    public static readonly Color RiskText = Color.FromArgb(179, 58, 58);
    public static readonly Color SurfaceAlt = Color.FromArgb(247, 244, 238);  // zebra row
    public static readonly Color RowHover = Color.FromArgb(240, 243, 246);    // hovered row wash
    public static readonly Color GridLine = Color.FromArgb(229, 224, 214);    // horizontal table rule
    public static readonly Color TabHover = Color.FromArgb(241, 238, 231);    // hovered tab wash

    public static readonly Font Heading = new Font("Calibri", 14f, FontStyle.Bold, GraphicsUnit.Point);
    public static readonly Font Body = new Font("Calibri", 11f, FontStyle.Regular, GraphicsUnit.Point);
    public static readonly Font TableHead = new Font("Calibri", 10.5f, FontStyle.Bold, GraphicsUnit.Point);
    public static readonly Font TableStrong = new Font("Calibri", 11f, FontStyle.Bold, GraphicsUnit.Point);
    public static readonly Font ButtonFont = new Font("Calibri", 10.5f, FontStyle.Regular, GraphicsUnit.Point);

    public static Color Blend(Color a, Color b, double t)
    {
        float u = (float)System.Math.Clamp(t, 0, 1);
        return Color.FromArgb((int)(a.R + (b.R - a.R) * u), (int)(a.G + (b.G - a.G) * u), (int)(a.B + (b.B - a.B) * u));
    }

    public static readonly Color[] SeriesPalette =
    {
        Color.FromArgb(31, 92, 139),
        Color.FromArgb(78, 128, 169),
        Color.FromArgb(124, 160, 192),
        Color.FromArgb(88, 108, 126),
        Color.FromArgb(146, 172, 194),
    };
}
