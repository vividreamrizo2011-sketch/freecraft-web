using System;
using System.Net;
using System.Net.Sockets;
using System.Net.WebSockets;
using System.Threading;
using System.Threading.Tasks;

class Program
{
    private const int ListenPort = 25565;
    private static string wsUrl = "wss://freecraft-44q1.onrender.com/java";

    static void Main(string[] args)
    {
        Console.Title = "Freecraft Java 1.21.11 Bridge";
        if (args.Length > 0) wsUrl = args[0];

        Uri wsUri;
        if (!Uri.TryCreate(wsUrl, UriKind.Absolute, out wsUri) ||
            (wsUri.Scheme != "ws" && wsUri.Scheme != "wss"))
        {
            Console.WriteLine("Usage: FreecraftJavaBridge.exe [wss://host/java]");
            return;
        }

        try { ServicePointManager.SecurityProtocol = (SecurityProtocolType)3072; }
        catch { }

        Console.WriteLine("freecraft Java bridge");
        Console.WriteLine("Server: " + wsUrl);
        Console.WriteLine();

        TcpListener listener = new TcpListener(IPAddress.Loopback, ListenPort);
        try
        {
            listener.Start();
        }
        catch (Exception ex)
        {
            Console.WriteLine("Cannot listen on 127.0.0.1:" + ListenPort + " (" + RootMessage(ex) + ").");
            Console.WriteLine("Is another bridge or a local Minecraft server already using port 25565?");
            return;
        }

        Console.WriteLine("Waking freecraft (first wake can take about 2 minutes)...");
        WakeServer(wsUri);
        Console.WriteLine();
        Console.WriteLine("Ready! In Minecraft Java 1.21.11:");
        Console.WriteLine("  Multiplayer -> Direct Connect -> 127.0.0.1");
        Console.WriteLine("Keep this window open while playing. Press Ctrl+C to stop.");
        Console.WriteLine();

        Console.CancelKeyPress += delegate(object sender, ConsoleCancelEventArgs e)
        {
            try { listener.Stop(); } catch { }
            Environment.Exit(0);
        };

        while (true)
        {
            TcpClient client;
            try
            {
                client = listener.AcceptTcpClient();
            }
            catch
            {
                break;
            }
            try
            {
                HandleClient(client, wsUri).GetAwaiter().GetResult();
            }
            catch (Exception ex)
            {
                Console.WriteLine("Bridge error: " + RootMessage(ex));
            }
        }
    }

    static void WakeServer(Uri wsUri)
    {
        UriBuilder b = new UriBuilder(wsUri);
        b.Scheme = wsUri.Scheme == "wss" ? "https" : "http";
        if ((wsUri.Scheme == "wss" && wsUri.Port == 443) || (wsUri.Scheme == "ws" && wsUri.Port == 80))
            b.Port = -1;
        b.Path = "/";
        b.Query = "";
        try
        {
            HttpWebRequest req = (HttpWebRequest)WebRequest.Create(b.Uri);
            req.Method = "GET";
            req.Timeout = 240000;
            req.ReadWriteTimeout = 240000;
            req.KeepAlive = false;
            req.UserAgent = "FreecraftJavaBridge/1.0";
            using (HttpWebResponse resp = (HttpWebResponse)req.GetResponse())
            {
                Console.WriteLine("Server is awake (HTTP " + (int)resp.StatusCode + ").");
            }
        }
        catch (Exception ex)
        {
            Console.WriteLine("Wake check failed (" + RootMessage(ex) + "); trying anyway...");
        }
    }

    static async Task HandleClient(TcpClient client, Uri wsUri)
    {
        client.NoDelay = true;
        using (client)
        using (ClientWebSocket ws = new ClientWebSocket())
        {
            ws.Options.KeepAliveInterval = TimeSpan.FromSeconds(20);
            Console.WriteLine("Minecraft connected; opening tunnel...");
            using (CancellationTokenSource connectCts = new CancellationTokenSource(TimeSpan.FromSeconds(30)))
            {
                try
                {
                    await ws.ConnectAsync(wsUri, connectCts.Token).ConfigureAwait(false);
                }
                catch (Exception ex)
                {
                    Console.WriteLine("Tunnel connect failed: " + RootMessage(ex));
                    return;
                }
            }

            Console.WriteLine("Tunnel open. Join the world in Minecraft.");
            NetworkStream stream = client.GetStream();
            using (CancellationTokenSource cts = new CancellationTokenSource())
            {
                Task tcpToWs = PumpTcpToWs(stream, ws, cts.Token);
                Task wsToTcp = PumpWsToTcp(ws, stream, cts.Token);
                Task first = await Task.WhenAny(tcpToWs, wsToTcp).ConfigureAwait(false);
                bool minecraftClosed = (first == tcpToWs);
                cts.Cancel();
                if (!minecraftClosed)
                {
                    try { client.Close(); } catch { }
                }
                try
                {
                    if (ws.State == WebSocketState.Open)
                    {
                        using (CancellationTokenSource closeCts = new CancellationTokenSource(TimeSpan.FromSeconds(3)))
                        {
                            await ws.CloseOutputAsync(WebSocketCloseStatus.NormalClosure, "done", closeCts.Token).ConfigureAwait(false);
                        }
                    }
                }
                catch { }
                try
                {
                    await Task.WhenAny(Task.WhenAll(tcpToWs, wsToTcp), Task.Delay(1500)).ConfigureAwait(false);
                }
                catch { }
                try { ws.Abort(); } catch { }
                try { client.Close(); } catch { }
            }
            Console.WriteLine("Disconnected. Waiting for the next Minecraft connection...");
            Console.WriteLine();
        }
    }

    static async Task PumpTcpToWs(NetworkStream stream, ClientWebSocket ws, CancellationToken ct)
    {
        byte[] buf = new byte[32768];
        while (true)
        {
            int n = await stream.ReadAsync(buf, 0, buf.Length, ct).ConfigureAwait(false);
            if (n <= 0) return;
            await ws.SendAsync(new ArraySegment<byte>(buf, 0, n), WebSocketMessageType.Binary, true, ct).ConfigureAwait(false);
        }
    }

    static async Task PumpWsToTcp(ClientWebSocket ws, NetworkStream stream, CancellationToken ct)
    {
        byte[] buf = new byte[32768];
        while (true)
        {
            WebSocketReceiveResult r = await ws.ReceiveAsync(new ArraySegment<byte>(buf), ct).ConfigureAwait(false);
            if (r.MessageType == WebSocketMessageType.Close) return;
            if (r.Count > 0)
                await stream.WriteAsync(buf, 0, r.Count, ct).ConfigureAwait(false);
        }
    }

    static string RootMessage(Exception ex)
    {
        while (ex is AggregateException && ex.InnerException != null) ex = ex.InnerException;
        while (ex.InnerException != null) ex = ex.InnerException;
        return ex.Message;
    }
}
