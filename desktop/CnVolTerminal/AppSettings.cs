using System.Text.Json;
using CnVolProtocol;

namespace CnVolTerminal;

public sealed class AppSettings
{
    public string EngineUrl { get; set; } = "ws://127.0.0.1:8765";
    public string ColourConvention { get; set; } = "Bloomberg";
    public bool AutoStartEngine { get; set; } = true;
    public string RuntimePythonRelative { get; set; } = "runtime/python.exe";
    public string EngineWorkingDirRelative { get; set; } = "app";
    public string EngineArgs { get; set; } = "-m cnvol.cli serve --host 127.0.0.1 --port 8765";
    public bool StopOwnedEngineOnExit { get; set; } = true;

    public static AppSettings Load(string baseDir)
    {
        var path = Path.Combine(baseDir, "appsettings.json");
        AppSettings s = File.Exists(path)
            ? JsonSerializer.Deserialize<AppSettings>(File.ReadAllText(path), new JsonSerializerOptions { PropertyNameCaseInsensitive = true }) ?? new AppSettings()
            : new AppSettings();
        // Validate single colour flag immediately so two conventions can never mix silently.
        _ = ColourRules.DirectionColour(s.ColourConvention, 1);
        return s;
    }
}
