using System.Drawing;
using System.Reflection;

namespace CnVolTerminal;

public static class AppIcon
{
    public static Icon Load()
    {
        try
        {
            using var s = Assembly.GetExecutingAssembly().GetManifestResourceStream("CnVolTerminal.rb_icon.ico");
            if (s is not null) return new Icon(s);
        }
        catch { }
        try
        {
            var p = Path.Combine(AppContext.BaseDirectory, "rb_icon.ico");
            if (File.Exists(p)) return new Icon(p);
        }
        catch { }
        return Icon.ExtractAssociatedIcon(Application.ExecutablePath) ?? SystemIcons.Application;
    }
}
