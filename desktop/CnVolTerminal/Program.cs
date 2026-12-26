using System.Diagnostics;

namespace CnVolTerminal;

internal static class Program
{
    public static Stopwatch ColdStopwatch = new();

    [STAThread]
    private static void Main()
    {
        ColdStopwatch.Start();
        ApplicationConfiguration.Initialize();
        Application.ThreadException += (_, e) => LogError(e.Exception);
        AppDomain.CurrentDomain.UnhandledException += (_, e) => LogError(e.ExceptionObject as Exception);
        var baseDir = AppContext.BaseDirectory;
        var settings = AppSettings.Load(baseDir);
        var engine = new EngineProcessManager(settings, baseDir);
        Application.Run(new MainForm(settings, engine, ColdStopwatch.ElapsedMilliseconds));
    }

    private static void LogError(Exception? ex)
    {
        try
        {
            var dir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "CnVolTerminal");
            Directory.CreateDirectory(dir);
            File.AppendAllText(Path.Combine(dir, "client_errors.log"), $"{DateTime.UtcNow:O} {ex}\n");
        }
        catch { }
    }
}
