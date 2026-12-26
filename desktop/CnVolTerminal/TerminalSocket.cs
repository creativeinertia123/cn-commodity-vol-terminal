using System.Collections.Concurrent;
using System.Net.WebSockets;
using System.Text;

namespace CnVolTerminal;

public sealed class TerminalSocket : IDisposable
{
    private readonly Uri _uri;
    private readonly CancellationTokenSource _cts = new();
    private readonly SemaphoreSlim _sendGate = new(1, 1);
    private readonly ConcurrentQueue<string> _outbox = new();
    private ClientWebSocket? _ws;
    private Task? _loop;

    public event Action<string>? MessageReceived;
    public event Action<bool>? ConnectionChanged;

    public TerminalSocket(string url) => _uri = new Uri(url);

    public void Start() => _loop = Task.Run(RunLoopAsync);

    public bool IsConnected => _ws?.State == WebSocketState.Open;

    public async Task SendAsync(string json)
    {
        _outbox.Enqueue(json);
        await FlushAsync().ConfigureAwait(false);
    }

    private async Task FlushAsync()
    {
        var ws = _ws;
        if (ws is null || ws.State != WebSocketState.Open) return;
        await _sendGate.WaitAsync().ConfigureAwait(false);
        try
        {
            while (_outbox.TryDequeue(out var msg))
            {
                if (ws.State != WebSocketState.Open)
                {
                    _outbox.Enqueue(msg);
                    break;
                }
                await ws.SendAsync(new ArraySegment<byte>(Encoding.UTF8.GetBytes(msg)), WebSocketMessageType.Text, true, _cts.Token).ConfigureAwait(false);
            }
        }
        catch { }
        finally { _sendGate.Release(); }
    }

    private async Task RunLoopAsync()
    {
        var delay = TimeSpan.FromMilliseconds(500);
        while (!_cts.IsCancellationRequested)
        {
            try
            {
                using var ws = new ClientWebSocket();
                ws.Options.KeepAliveInterval = TimeSpan.FromSeconds(15);
                _ws = ws;
                await ws.ConnectAsync(_uri, _cts.Token).ConfigureAwait(false);
                delay = TimeSpan.FromMilliseconds(500);
                ConnectionChanged?.Invoke(true);
                await FlushAsync().ConfigureAwait(false);
                var buffer = new byte[1024 * 256];
                while (ws.State == WebSocketState.Open && !_cts.IsCancellationRequested)
                {
                    using var ms = new MemoryStream();
                    WebSocketReceiveResult res;
                    do
                    {
                        res = await ws.ReceiveAsync(new ArraySegment<byte>(buffer), _cts.Token).ConfigureAwait(false);
                        if (res.MessageType == WebSocketMessageType.Close)
                        {
                            try { await ws.CloseAsync(WebSocketCloseStatus.NormalClosure, "", _cts.Token); } catch { }
                            break;
                        }
                        ms.Write(buffer, 0, res.Count);
                    } while (!res.EndOfMessage);
                    if (res.MessageType == WebSocketMessageType.Text && ms.Length > 0)
                        MessageReceived?.Invoke(Encoding.UTF8.GetString(ms.GetBuffer(), 0, (int)ms.Length));
                }
            }
            catch { }
            ConnectionChanged?.Invoke(false);
            try { await Task.Delay(delay, _cts.Token).ConfigureAwait(false); } catch { break; }
            delay = TimeSpan.FromSeconds(Math.Min(5.0, delay.TotalSeconds * 2.0));
        }
    }

    public void Dispose()
    {
        _cts.Cancel();
        try { _ws?.Abort(); } catch { }
        _ws?.Dispose();
        _sendGate.Dispose();
    }
}
