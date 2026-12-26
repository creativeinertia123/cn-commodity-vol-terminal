using System.Diagnostics;
using System.Net.Sockets;

namespace CnVolTerminal;

public sealed class EngineProcessManager : IDisposable
{
    private readonly AppSettings _settings;
    private readonly string _baseDir;
    private Process? _owned;

    public EngineProcessManager(AppSettings settings, string baseDir)
    {
        _settings = settings;
        _baseDir = baseDir;
    }

    public Task<bool> TryStartLocalEngineIfNeededAsync()
    {
        if (!_settings.AutoStartEngine || IsPortListening()) return Task.FromResult(false);
        var exe = Path.Combine(_baseDir, _settings.RuntimePythonRelative);
        var work = Path.Combine(_baseDir, _settings.EngineWorkingDirRelative);
        if (!File.Exists(exe) || !Directory.Exists(work)) return Task.FromResult(false);
        try
        {
            var psi = new ProcessStartInfo
            {
                FileName = exe,
                WorkingDirectory = work,
                Arguments = _settings.EngineArgs,
                UseShellExecute = false,
                CreateNoWindow = true
            };
            psi.Environment["PYTHONPATH"] = Path.Combine(work, "src");
            psi.Environment["PYTHONUTF8"] = "1";
            psi.Environment["PYTHONIOENCODING"] = "utf-8";
            _owned = Process.Start(psi);
            return Task.FromResult(_owned is not null);
        }
        catch
        {
            return Task.FromResult(false);
        }
    }

    private bool IsPortListening()
    {
        try
        {
            var uri = new Uri(_settings.EngineUrl);
            using var client = new TcpClient();
            var task = client.ConnectAsync(uri.Host, uri.Port);
            return task.Wait(TimeSpan.FromMilliseconds(250)) && client.Connected;
        }
        catch { return false; }
    }

    public void Dispose()
    {
        if (_settings.StopOwnedEngineOnExit && _owned is { HasExited: false })
        {
            try { _owned.Kill(entireProcessTree: true); } catch { }
        }
        _owned?.Dispose();
    }
}
