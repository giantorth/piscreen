using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Threading;

namespace PiScreen.Net
{
    /// <summary>
    /// Turns H.264 access units into RTP packets (RFC 6184: single NAL unit packets, FU-A for large
    /// NALs) and sends them from one thread. It keeps the most recent packets so it can resend the
    /// ones the Pi reports lost (NACK), sends keyframes a second time, and spreads large frames over a
    /// few milliseconds instead of one burst, which weak Wi-Fi drops more often.
    /// SIPSorcery's own SendVideo can do none of this: it keeps no copies and picks sequence numbers
    /// itself.
    /// </summary>
    public sealed class RtpH264Sender : IDisposable
    {
        /// <summary>Largest RTP payload, FU-A headers included. Same limit SIPSorcery uses.</summary>
        public const int MaxPayload = 1200;

        private const int HistorySize = 2048;            // packets kept for resending (power of two)
        private const int PaceBurst = 4;                 // packets sent back to back before a 1 ms pause
        private const int PaceAbove = 8;                 // frames with more packets than this get paced
        private const int MaxResendsPerPacket = 4;
        private static readonly long MinResendGapTicks = Stopwatch.Frequency / 100; // 10 ms
        private static readonly long MaxResendAgeTicks = Stopwatch.Frequency;        // 1 s: older is useless

        private sealed class Packet
        {
            public byte[] Payload;
            public uint Timestamp;
            public int Marker;
            public ushort Seq;
            public long LastSentTicks;
            public int Resends;
        }

        /// <summary>Sends one RTP packet: payload, timestamp, marker bit, sequence number.</summary>
        private readonly Action<byte[], uint, int, ushort> send;
        private readonly Packet[] history = new Packet[HistorySize];
        private readonly object gate = new object();
        private readonly Queue<Packet> media = new Queue<Packet>();
        private readonly Queue<Packet> resends = new Queue<Packet>();
        private readonly AutoResetEvent wake = new AutoResetEvent(false);
        private readonly Thread thread;
        private volatile bool running = true;

        private ushort nextSeq;
        private uint timestamp;
        private bool firstFrame = true;

        public bool Pace { get; set; } = true;
        public bool DuplicateKeyFrames { get; set; } = true;

        // Counters since the last TakeStats().
        private long statNacked, statResent, statTooOld, statNotSent, statDuplicated, statPackets;

        public RtpH264Sender(Action<byte[], uint, int, ushort> send)
        {
            this.send = send;
            var rnd = new Random();
            nextSeq = (ushort)rnd.Next(0, 65536);
            timestamp = (uint)rnd.Next();
            thread = new Thread(Run) { IsBackground = true, Name = "PiScreen RTP send", Priority = ThreadPriority.AboveNormal };
            thread.Start();
        }

        /// <summary>
        /// Queues one Annex-B access unit. <paramref name="duration90k"/> is the time since the previous
        /// frame in 90 kHz units; it advances the RTP clock before this frame.
        /// </summary>
        public void SendAccessUnit(byte[] data, int offset, int count, uint duration90k, bool keyFrame)
        {
            if (!firstFrame) timestamp += duration90k;
            firstFrame = false;

            var packets = new List<Packet>();
            int end = offset + count;
            int nal = NextNal(data, offset, end, out int nalEnd);
            while (nal >= 0)
            {
                int next = NextNal(data, nalEnd, end, out int nextEnd);
                bool lastNal = next < 0;
                Packetize(data, nal, nalEnd - nal, lastNal, packets);
                nal = next;
                nalEnd = nextEnd;
            }
            if (packets.Count == 0) return;

            long now = Stopwatch.GetTimestamp();
            lock (gate)
            {
                foreach (var p in packets)
                {
                    p.LastSentTicks = now;
                    history[p.Seq & (HistorySize - 1)] = p;
                    media.Enqueue(p);
                }
                if (keyFrame && DuplicateKeyFrames)
                {
                    // A keyframe is the one frame everything else depends on, and the biggest. A second
                    // copy right behind the first gets it through most short bursts of loss. The Pi's
                    // jitter buffer drops the duplicates it doesn't need.
                    foreach (var p in packets) media.Enqueue(p);
                    statDuplicated += packets.Count;
                }
            }
            wake.Set();
        }

        /// <summary>RTCP generic NACK: <paramref name="pid"/> plus each set bit of <paramref name="blp"/>.</summary>
        public void OnNack(ushort pid, ushort blp)
        {
            Resend(pid);
            for (int i = 0; i < 16; i++)
                if ((blp & (1 << i)) != 0) Resend((ushort)(pid + i + 1));
        }

        /// <summary>Queues a lost packet to be sent again, if it's still kept and wasn't just resent.</summary>
        public void Resend(ushort seq)
        {
            long now = Stopwatch.GetTimestamp();
            bool queued = false;
            lock (gate)
            {
                statNacked++;
                var p = history[seq & (HistorySize - 1)];
                if (p == null || p.Seq != seq)
                {
                    // At or ahead of the next number to send: asked for before it existed.
                    if ((short)(seq - nextSeq) >= 0) statNotSent++;
                    else statTooOld++;
                    return;
                }
                if (now - p.LastSentTicks > MaxResendAgeTicks)
                {
                    statTooOld++;
                    return;
                }
                if (p.Resends >= MaxResendsPerPacket || now - p.LastSentTicks < MinResendGapTicks) return;
                p.Resends++;
                p.LastSentTicks = now;
                resends.Enqueue(p);
                statResent++;
                queued = true;
            }
            if (queued) wake.Set();
        }

        /// <summary>One log line's worth of counters since the last call, or null if nothing happened.</summary>
        public string TakeStats()
        {
            lock (gate)
            {
                if (statNacked == 0 && statDuplicated == 0) { statPackets = 0; return null; }
                string s = $"RTP {statPackets} packets sent, {statNacked} reported lost, {statResent} resent" +
                           (statTooOld > 0 ? $", {statTooOld} too old to resend" : "") +
                           (statNotSent > 0 ? $", {statNotSent} not sent yet" : "") +
                           (statDuplicated > 0 ? $", {statDuplicated} keyframe packets sent twice" : "");
                statNacked = statResent = statTooOld = statNotSent = statDuplicated = statPackets = 0;
                return s;
            }
        }

        private void Run()
        {
            while (running)
            {
                wake.WaitOne(100);
                int sentInBurst = 0;
                while (running)
                {
                    Packet p;
                    bool pace;
                    lock (gate)
                    {
                        // Lost packets first: the Pi is waiting for them right now.
                        if (resends.Count > 0) p = resends.Dequeue();
                        else if (media.Count > 0) p = media.Dequeue();
                        else break;
                        pace = Pace && media.Count + resends.Count >= PaceAbove;
                        statPackets++;
                    }
                    try { send(p.Payload, p.Timestamp, p.Marker, p.Seq); }
                    catch (Exception ex) { Log.Warn("RTP send: " + ex.Message); }

                    if (pace && ++sentInBurst >= PaceBurst)
                    {
                        sentInBurst = 0;
                        Thread.Sleep(1); // ~1 ms with timeBeginPeriod(1)
                    }
                }
            }
        }

        private void Packetize(byte[] data, int nal, int length, bool lastNal, List<Packet> output)
        {
            if (length <= 0) return;
            if (length <= MaxPayload)
            {
                var payload = new byte[length];
                Buffer.BlockCopy(data, nal, payload, 0, length);
                output.Add(NewPacket(payload, lastNal));
                return;
            }

            // FU-A: the NAL header byte is replaced by an FU indicator + FU header on every fragment.
            byte header = data[nal];
            byte indicator = (byte)((header & 0xE0) | 28);
            byte type = (byte)(header & 0x1F);
            int pos = nal + 1, remaining = length - 1;
            bool first = true;
            while (remaining > 0)
            {
                int chunk = Math.Min(remaining, MaxPayload - 2);
                bool last = chunk == remaining;
                var payload = new byte[chunk + 2];
                payload[0] = indicator;
                payload[1] = (byte)((first ? 0x80 : 0) | (last ? 0x40 : 0) | type);
                Buffer.BlockCopy(data, pos, payload, 2, chunk);
                output.Add(NewPacket(payload, lastNal && last));
                pos += chunk;
                remaining -= chunk;
                first = false;
            }
        }

        private Packet NewPacket(byte[] payload, bool marker) =>
            new Packet { Payload = payload, Timestamp = timestamp, Marker = marker ? 1 : 0, Seq = nextSeq++ };

        /// <summary>
        /// Finds the next NAL unit after an Annex-B start code (00 00 01 or 00 00 00 01) at or after
        /// <paramref name="from"/>. Returns its first byte's index, or -1; <paramref name="nalEnd"/> is
        /// where it ends (the next start code, or <paramref name="end"/>).
        /// </summary>
        internal static int NextNal(byte[] d, int from, int end, out int nalEnd)
        {
            nalEnd = end;
            int start = -1;
            for (int i = from; i + 2 < end; i++)
            {
                if (d[i] == 0 && d[i + 1] == 0 && d[i + 2] == 1)
                {
                    start = i + 3;
                    break;
                }
            }
            if (start < 0 || start >= end) return -1;
            for (int i = start; i + 2 < end; i++)
            {
                if (d[i] == 0 && d[i + 1] == 0 && (d[i + 2] == 1 || (d[i + 2] == 0 && i + 3 < end && d[i + 3] == 1)))
                {
                    nalEnd = i;
                    break;
                }
            }
            return start;
        }

        public void Dispose()
        {
            running = false;
            wake.Set();
            thread.Join(500);
            wake.Dispose();
        }
    }
}
