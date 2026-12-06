using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using SIPSorcery.Net;
using SIPSorceryMedia.Abstractions;

namespace PiScreen.Net
{
    /// <summary>
    /// One WebRTC session to the Pi: a send-only H.264 track, a reliable "control" data channel and an
    /// unordered "feedback" channel for loss reports and keyframe requests.
    /// The driver is always the offerer. Events fire on SIPSorcery threads.
    /// </summary>
    public sealed class WebRtcLink : IDisposable
    {
        // Constrained Baseline 3.1 is what OpenH264 emits up to 1280x720@30 / 800x480@60; the Pi's
        // decoder takes it as-is. packetization-mode=1 allows FU-A for large NALs.
        private const string H264Fmtp = "packetization-mode=1;profile-level-id=42e01f;level-asymmetry-allowed=1";
        private const int PayloadType = 96;
        public const string FeedbackLabel = "feedback";

        private readonly RTCPeerConnection pc;
        private readonly RtpH264Sender sender;
        private readonly bool retransmit;
        private RTCDataChannel control;
        private RTCDataChannel feedback;
        private int closed;
        private long disconnectedSince; // Stopwatch ticks, 0 = connected

        public event Action<string> MessageReceived;
        public event Action KeyFrameRequested;
        public event Action<string> Closed;
        /// <summary>The control channel is open: anything sent before this was dropped.</summary>
        public event Action ControlOpened;

        public bool MediaReady { get; private set; }
        public bool ControlOpen => control != null && control.readyState == RTCDataChannelState.open;
        public int Interruptions { get; private set; }

        /// <summary>How long the link has been interrupted (no ICE answers), or zero while connected.</summary>
        public TimeSpan DisconnectedFor
        {
            get
            {
                long since = Interlocked.Read(ref disconnectedSince);
                return since == 0 ? TimeSpan.Zero
                    : TimeSpan.FromSeconds((Stopwatch.GetTimestamp() - since) / (double)Stopwatch.Frequency);
            }
        }

        /// <summary>
        /// SIPSorcery checks the connection every 3 s. It reports "disconnected" after 8 s without an
        /// answer and gives up ("failed") after FAILED_TIMEOUT_PERIOD (16 s by default). On weak Wi-Fi a
        /// few lost checks in a row are normal, so wait longer before giving up. These are process-wide
        /// settings; call before creating links.
        /// </summary>
        public static void ConfigureTimeouts(int failedSeconds)
        {
            RtpIceChannel.FAILED_TIMEOUT_PERIOD = Math.Max(RtpIceChannel.DISCONNECTED_TIMEOUT_PERIOD + 4, failedSeconds);
        }

        public WebRtcLink(bool retransmit, bool duplicateKeyFrames, bool pace)
        {
            this.retransmit = retransmit;
            var config = new RTCConfiguration
            {
                iceServers = new List<RTCIceServer>(), // LAN only: host candidates
                X_UseRtpFeedbackProfile = true,        // RTP/SAVPF so the Pi can send PLI/NACK feedback
            };
            pc = new RTCPeerConnection(config);

            var video = new MediaStreamTrack(new VideoFormat(VideoCodecsEnum.H264, PayloadType, 90000, H264Fmtp), MediaStreamStatusEnum.SendOnly);
            pc.addTrack(video);

            sender = new RtpH264Sender(SendRtp) { DuplicateKeyFrames = duplicateKeyFrames, Pace = pace };

            pc.onconnectionstatechange += state =>
            {
                if (state == RTCPeerConnectionState.connected)
                {
                    long since = Interlocked.Exchange(ref disconnectedSince, 0);
                    if (since != 0)
                        Log.Info($"WebRTC connection restored after {(Stopwatch.GetTimestamp() - since) / (double)Stopwatch.Frequency:F1} s");
                    else
                        Log.Info("WebRTC connection connected");
                    MediaReady = true;
                    KeyFrameRequested?.Invoke(); // first frame, or whatever the Pi missed during the gap
                }
                else if (state == RTCPeerConnectionState.disconnected)
                {
                    // Temporary: SIPSorcery keeps checking and switches back to "connected" when answers
                    // return. Keep the session (and the Pi's decoder) instead of starting over.
                    Interlocked.CompareExchange(ref disconnectedSince, Stopwatch.GetTimestamp(), 0);
                    Interruptions++;
                    Log.Info("WebRTC connection interrupted (no answers from the Pi); waiting for it to recover");
                }
                else if (state == RTCPeerConnectionState.failed || state == RTCPeerConnectionState.closed)
                {
                    Log.Info("WebRTC connection " + state);
                    RaiseClosed("connection " + state);
                }
                else
                {
                    Log.Info("WebRTC connection " + state);
                }
            };

            pc.OnReceiveReport += (ep, media, report) =>
            {
                var fb = report?.Feedback;
                if (fb == null || fb.Header == null) return;
                if (fb.Header.PacketType == RTCPReportTypesEnum.PSFB &&
                    (fb.Header.PayloadFeedbackMessageType == PSFBFeedbackTypesEnum.PLI ||
                     fb.Header.PayloadFeedbackMessageType == PSFBFeedbackTypesEnum.FIR))
                {
                    Log.Info("Keyframe requested by the Pi (" + fb.Header.PayloadFeedbackMessageType + ")");
                    KeyFrameRequested?.Invoke();
                }
                else if (this.retransmit && fb.Header.PacketType == RTCPReportTypesEnum.RTPFB &&
                         fb.Header.FeedbackMessageType == RTCPFeedbackTypesEnum.NACK)
                {
                    // SIPSorcery only parses the first entry of a NACK; the Pi also sends its full loss
                    // list over the feedback channel.
                    sender.OnNack(fb.PID, fb.BLP);
                }
            };
        }

        private void SendRtp(byte[] payload, uint timestamp, int marker, ushort seq)
        {
            if (closed != 0) return;
            pc.SendRtpRaw(SDPMediaTypesEnum.video, payload, timestamp, marker, PayloadType, seq);
        }

        /// <summary>Creates the offer, exchanges it with the Pi and waits for ICE/DTLS to finish.</summary>
        public async Task ConnectAsync(PiClient client, TimeSpan timeout, CancellationToken ct)
        {
            control = await pc.createDataChannel("control", new RTCDataChannelInit { ordered = true }).ConfigureAwait(false);
            control.onopen += () =>
            {
                Log.Info("Control channel open");
                ControlOpened?.Invoke();
            };
            control.onmessage += (dc, proto, data) => OnChannelMessage(data);

            // Unordered: a lost loss-report must not hold up the ones behind it. The Pi sends NACK lists
            // and keyframe requests here when it's open, and falls back to "control" otherwise.
            feedback = await pc.createDataChannel(FeedbackLabel, new RTCDataChannelInit { ordered = false, maxRetransmits = 0 }).ConfigureAwait(false);
            feedback.onmessage += (dc, proto, data) => OnChannelMessage(data);

            await WaitGatheringAsync(TimeSpan.FromSeconds(3), ct).ConfigureAwait(false);

            var offer = pc.createOffer();
            await pc.setLocalDescription(offer).ConfigureAwait(false);
            // localDescription has the gathered host candidates; offer.sdp may predate gathering.
            string offerSdp = AddFeedback(pc.localDescription?.sdp?.ToString() ?? offer.sdp, retransmit);

            var answerTimer = Stopwatch.StartNew();
            string answer = await client.PostOfferAsync(offerSdp, ct).ConfigureAwait(false);
            Log.Info($"Pi answered the offer in {answerTimer.Elapsed.TotalSeconds:F1} s");
            var result = pc.setRemoteDescription(new RTCSessionDescriptionInit { type = RTCSdpType.answer, sdp = answer });
            if (result != SetDescriptionResultEnum.OK)
                throw new InvalidOperationException("Pi answer rejected: " + result);

            var deadline = DateTime.UtcNow + timeout;
            while (pc.connectionState != RTCPeerConnectionState.connected)
            {
                ct.ThrowIfCancellationRequested();
                if (closed != 0 || DateTime.UtcNow > deadline)
                    throw new TimeoutException("WebRTC did not connect (state " + pc.connectionState + ")");
                await Task.Delay(50, ct).ConfigureAwait(false);
            }
        }

        private void OnChannelMessage(byte[] data)
        {
            if (data == null) return;
            string json = Encoding.UTF8.GetString(data);
            // Loss reports are handled right here, on SIPSorcery's thread: the Pi is waiting for them.
            if (json.IndexOf("\"nack\"", StringComparison.Ordinal) >= 0)
            {
                if (!retransmit) return;
                try
                {
                    var m = Json.Read<NackMessage>(json);
                    if (m.Seqs != null)
                        foreach (int s in m.Seqs) sender.Resend((ushort)s);
                }
                catch (Exception ex) { Log.Warn("Bad NACK message: " + ex.Message); }
                return;
            }
            MessageReceived?.Invoke(json);
        }

        /// <summary>
        /// SIPSorcery only advertises transport-cc. Without "nack pli"/"ccm fir" the receiver never asks
        /// for a keyframe after loss. Plain "nack" tells the Pi that lost packets can be asked for again;
        /// it's only added when this driver resends them, or the Pi's jitter buffer would wait for
        /// packets that never come.
        /// </summary>
        private static string AddFeedback(string sdp, bool nack)
        {
            const string rtpmap = "a=rtpmap:96 H264/90000";
            int i = sdp.IndexOf(rtpmap, StringComparison.Ordinal);
            if (i < 0 || sdp.IndexOf("a=rtcp-fb:96 nack pli", StringComparison.Ordinal) >= 0) return sdp;
            int eol = sdp.IndexOf('\n', i);
            if (eol < 0) return sdp;
            string nl = sdp[eol - 1] == '\r' ? "\r\n" : "\n";
            string lines = (nack ? "a=rtcp-fb:96 nack" + nl : "") +
                           "a=rtcp-fb:96 nack pli" + nl + "a=rtcp-fb:96 ccm fir" + nl;
            return sdp.Insert(eol + 1, lines);
        }

        private async Task WaitGatheringAsync(TimeSpan timeout, CancellationToken ct)
        {
            var deadline = DateTime.UtcNow + timeout;
            while (pc.iceGatheringState != RTCIceGatheringState.complete && DateTime.UtcNow < deadline)
                await Task.Delay(20, ct).ConfigureAwait(false);
        }

        /// <summary>Queues one Annex-B access unit. <paramref name="duration90k"/> advances the RTP clock.</summary>
        public void SendFrame(ArraySegment<byte> accessUnit, uint duration90k, bool keyFrame)
        {
            if (!MediaReady || closed != 0) return;
            sender.SendAccessUnit(accessUnit.Array, accessUnit.Offset, accessUnit.Count, duration90k, keyFrame);
        }

        /// <summary>Loss and resend counters since the last call, or null.</summary>
        public string TakeStats() => sender.TakeStats();

        public void SendMessage(string json)
        {
            var c = control;
            if (c != null && c.readyState == RTCDataChannelState.open && closed == 0)
            {
                try { c.send(json); }
                catch (Exception ex) { Log.Warn("Control send: " + ex.Message); }
            }
        }

        private void RaiseClosed(string why)
        {
            if (Interlocked.Exchange(ref closed, 1) == 0)
            {
                MediaReady = false;
                Closed?.Invoke(why);
            }
        }

        public void Dispose()
        {
            RaiseClosed("disposed");
            sender.Dispose();
            try { pc.close(); } catch (Exception ex) { Log.Warn("WebRTC close: " + ex.Message); }
        }
    }
}
