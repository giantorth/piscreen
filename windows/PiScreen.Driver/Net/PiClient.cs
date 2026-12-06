using System;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Sockets;
using System.Net.Http;
using System.Runtime.Serialization;
using System.Runtime.Serialization.Json;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace PiScreen.Net
{
    [DataContract]
    public sealed class PiInfo
    {
        [DataMember(Name = "name")] public string Name { get; set; }
        [DataMember(Name = "width")] public int Width { get; set; }
        [DataMember(Name = "height")] public int Height { get; set; }
        [DataMember(Name = "touch")] public bool Touch { get; set; }
        [DataMember(Name = "version")] public string Version { get; set; }
    }

    /// <summary>
    /// Signaling against the Pi receiver: GET /info (display size) and a WHIP-style POST /offer
    /// (body application/sdp, 201 + answer SDP). No trickle ICE: both sides send complete SDP.
    /// </summary>
    public sealed class PiClient : IDisposable
    {
        private static readonly TimeSpan InfoTimeout = TimeSpan.FromSeconds(5);
        // To answer an offer, the Pi builds a whole WebRTC session and finishes ICE gathering
        // first. A Pi Zero W took 3.8 s to answer in a user's log, so 5 s was too tight.
        private static readonly TimeSpan OfferTimeout = TimeSpan.FromSeconds(20);

        private static readonly TimeSpan ResolveTimeout = TimeSpan.FromSeconds(3);

        private readonly HttpClient http;
        private readonly string host;
        private readonly int port;
        private IPAddress lastGood;     // last address the host name resolved to
        private bool usingFallback;

        public string BaseUrl { get; }

        public PiClient(string host, int port)
        {
            this.host = host.Trim('[', ']');
            this.port = port;
            BaseUrl = "http://" + (host.Contains(":") && !host.StartsWith("[") ? "[" + host + "]" : host) + ":" + port;
            http = new HttpClient { Timeout = Timeout.InfiniteTimeSpan }; // per-request timeouts below
        }

        /// <summary>
        /// The Pi's URL by address. A name like piscreen.local is looked up each time, but if the lookup
        /// fails or hangs (mDNS on a weak link can stay broken for minutes), the last address that
        /// worked is used instead.
        /// </summary>
        private async Task<string> ResolveAsync(CancellationToken ct)
        {
            if (IPAddress.TryParse(host, out var literal)) return Url(literal);
            try
            {
                var lookup = Dns.GetHostAddressesAsync(host);
                _ = lookup.ContinueWith(t => _ = t.Exception, TaskContinuationOptions.OnlyOnFaulted); // observe late failures
                var done = await Task.WhenAny(lookup, Task.Delay(ResolveTimeout, ct)).ConfigureAwait(false);
                if (done == lookup && lookup.Status == TaskStatus.RanToCompletion)
                {
                    var a = lookup.Result.FirstOrDefault(x => x.AddressFamily == AddressFamily.InterNetwork) ??
                            lookup.Result.FirstOrDefault(x => x.AddressFamily == AddressFamily.InterNetworkV6 && !x.IsIPv6LinkLocal);
                    if (a != null)
                    {
                        if (usingFallback || lastGood == null || !a.Equals(lastGood))
                            Log.Info($"{host} is {a}");
                        lastGood = a;
                        usingFallback = false;
                        return Url(a);
                    }
                }
            }
            catch (Exception) when (!ct.IsCancellationRequested) { }
            ct.ThrowIfCancellationRequested();

            if (lastGood != null)
            {
                if (!usingFallback) Log.Warn($"Can't look up {host} right now; using its last address {lastGood}");
                usingFallback = true;
                return Url(lastGood);
            }
            throw new IOException($"The remote name could not be resolved: '{host}'");
        }

        private string Url(IPAddress a) =>
            "http://" + (a.AddressFamily == AddressFamily.InterNetworkV6 ? "[" + a + "]" : a.ToString()) + ":" + port;

        public Task<PiInfo> GetInfoAsync(CancellationToken ct) =>
            WithTimeout("GET /info", InfoTimeout, ct, async t =>
            {
                string url = await ResolveAsync(t).ConfigureAwait(false);
                using (var resp = await http.GetAsync(url + "/info", t).ConfigureAwait(false))
                {
                    resp.EnsureSuccessStatusCode();
                    var bytes = await resp.Content.ReadAsByteArrayAsync().ConfigureAwait(false);
                    return Json.Read<PiInfo>(bytes);
                }
            });

        public Task<string> PostOfferAsync(string offerSdp, CancellationToken ct) =>
            WithTimeout("POST /offer", OfferTimeout, ct, async t =>
            {
                var content = new StringContent(offerSdp, Encoding.UTF8);
                content.Headers.ContentType = new System.Net.Http.Headers.MediaTypeHeaderValue("application/sdp");
                string url = await ResolveAsync(t).ConfigureAwait(false);
                using (var resp = await http.PostAsync(url + "/offer", content, t).ConfigureAwait(false))
                {
                    string body = await resp.Content.ReadAsStringAsync().ConfigureAwait(false);
                    if (!resp.IsSuccessStatusCode)
                        throw new HttpRequestException($"POST /offer: {(int)resp.StatusCode} {body.Trim()}");
                    return body;
                }
            });

        /// <summary>
        /// Runs one request with its own deadline. HttpClient reports a timeout as a cancelled task,
        /// which used to reach the log as "unknown error"; this turns it into a TimeoutException.
        /// </summary>
        private static async Task<T> WithTimeout<T>(string what, TimeSpan timeout, CancellationToken ct,
                                                    Func<CancellationToken, Task<T>> request)
        {
            using (var cts = CancellationTokenSource.CreateLinkedTokenSource(ct))
            {
                cts.CancelAfter(timeout);
                try
                {
                    return await request(cts.Token).ConfigureAwait(false);
                }
                catch (OperationCanceledException) when (!ct.IsCancellationRequested)
                {
                    throw new TimeoutException($"{what}: the Pi didn't answer within {timeout.TotalSeconds:0} s");
                }
            }
        }

        public void Dispose() => http.Dispose();
    }

    public static class Json
    {
        public static T Read<T>(byte[] utf8)
        {
            using (var ms = new MemoryStream(utf8))
                return (T)new DataContractJsonSerializer(typeof(T)).ReadObject(ms);
        }

        public static T Read<T>(string s) => Read<T>(Encoding.UTF8.GetBytes(s));

        public static string Write<T>(T value)
        {
            using (var ms = new MemoryStream())
            {
                new DataContractJsonSerializer(typeof(T)).WriteObject(ms, value);
                return Encoding.UTF8.GetString(ms.ToArray());
            }
        }
    }
}
