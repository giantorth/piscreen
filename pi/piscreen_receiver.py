#!/usr/bin/env python3
"""PiScreen receiver.

Shows a SimHub dashboard streamed by the PiScreen Windows driver:
  WebRTC (H.264) -> webrtcbin -> rtph264depay -> h264parse -> v4l2h264dec (HW) -> queue -> kmssink/fbdevsink
and sends the touchscreen back over the "control" data channel.

Signaling is WHIP-style HTTP:
  GET  /info   -> {"name","width","height","touch","version"}  (display size = render size SimHub uses)
  POST /offer  -> body: SDP offer (application/sdp); reply 201 with the SDP answer
  GET  /stats  -> session, frame and packet-loss counters (debugging)

Python only handles signaling and touch; all media work happens in GStreamer's C threads,
which keeps a single-core Pi Zero W usable.
"""
import argparse
import ctypes
import fcntl
import glob
import json
import logging
import os
import signal
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstSdp", "1.0")
gi.require_version("GstWebRTC", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import GLib, Gst, GstSdp, GstVideo, GstWebRTC  # noqa: E402

VERSION = "0.1.3"
# While the picture waits for a keyframe, ask the driver again this often. A requested keyframe
# normally arrives well within this time.
KEYFRAME_RETRY_S = 0.5
# Lost-packet reports are collected for this long and sent to the driver as one message.
NACK_BATCH_MS = 5
# How often the receiver logs packet-loss counters while video flows.
LOSS_LOG_S = 30
log = logging.getLogger("piscreen")


# --------------------------------------------------------------------------- display / backlight

def detect_display_size():
    """Preferred mode of the first connected DRM connector, else the framebuffer size."""
    candidates = []
    for status_path in sorted(glob.glob("/sys/class/drm/card*-*/status")):
        try:
            status = open(status_path).read().strip()
            modes = open(os.path.join(os.path.dirname(status_path), "modes")).read().split()
        except OSError:
            continue
        if modes and status in ("connected", "unknown"):  # SPI/DPI panels can report "unknown"
            candidates.append((status != "connected", status_path, modes[0]))
    if candidates:
        candidates.sort()
        _, path, mode = candidates[0]
        w, h = mode.split("x")
        log.info("Display %s mode %s", os.path.basename(os.path.dirname(path)), mode)
        return int(w), int(h.rstrip("ip"))
    for vs in sorted(glob.glob("/sys/class/graphics/fb*/virtual_size")):
        try:
            w, h = open(vs).read().strip().split(",")
            log.info("Framebuffer %s %sx%s", vs, w, h)
            return int(w), int(h)
        except (OSError, ValueError):
            continue
    log.warning("No display found, assuming 800x480")
    return 800, 480


# struct drm_mode_get_connector (drm_mode.h): 4 x u64 pointers, then 12 x u32. No padding, so the
# layout is the same on 32- and 64-bit ARM.
_DRM_GET_CONNECTOR = struct.Struct("=4Q12I")
_DRM_IOCTL_MODE_GETCONNECTOR = 0xC0000000 | (_DRM_GET_CONNECTOR.size << 16) | (ord("d") << 8) | 0xA7
_DRM_MODEINFO_SIZE = 68  # struct drm_mode_modeinfo


def drm_connector_mm(fd, connector_id):
    """Physical size in mm that the kernel reports for a DRM connector (what kmssink reads)."""
    # Room for one mode and a non-zero count: with count_modes == 0 the kernel re-probes the
    # connector when the caller is DRM master, which kmssink's fd is.
    modes = ctypes.create_string_buffer(_DRM_MODEINFO_SIZE)
    req = bytearray(_DRM_GET_CONNECTOR.pack(0, ctypes.addressof(modes), 0, 0, 1, 0, 0, 0,
                                            connector_id, 0, 0, 0, 0, 0, 0, 0))
    fcntl.ioctl(fd, _DRM_IOCTL_MODE_GETCONNECTOR, req)
    fields = _DRM_GET_CONNECTOR.unpack(req)
    return fields[12], fields[13]  # mm_width, mm_height


# kmssink's table of display pixel aspect ratios (gst_video_calculate_device_ratio, gstkmsutils.c).
_KMS_DEVICE_PARS = ((1, 1), (16, 15), (11, 10), (54, 59), (64, 45), (5, 3), (4, 3))


def kms_device_par(width, height, mm_width, mm_height):
    """The pixel aspect ratio kmssink assumes for a display: physical aspect over pixel aspect,
    snapped to the nearest table entry (either way up). 1/1 when the size is unknown."""
    if not (width and height and mm_width and mm_height):
        return 1, 1
    ratio = (mm_width * height) / (mm_height * width)
    candidates = [p for n, d in _KMS_DEVICE_PARS for p in ((n, d), (d, n))]
    return min(candidates, key=lambda p: abs(ratio - p[0] / p[1]))


class Backlight:
    def __init__(self, path):
        self.path = None
        if path == "none":
            return
        if path == "auto":
            found = sorted(glob.glob("/sys/class/backlight/*"))
            path = found[0] if found else None
        if path and os.path.exists(os.path.join(path, "brightness")):
            self.path = path
            self.max = int(open(os.path.join(path, "max_brightness")).read().strip() or 1)
            log.info("Backlight %s (max %d)", path, self.max)

    def set_percent(self, pct):
        if not self.path:
            return
        value = max(0, min(self.max, round(self.max * pct / 100.0)))
        try:
            with open(os.path.join(self.path, "brightness"), "w") as f:
                f.write(str(value))
        except OSError as e:
            log.warning("Backlight write failed: %s", e)


# --------------------------------------------------------------------------- touch

class Touch(threading.Thread):
    """Reads an evdev touchscreen and reports active contacts, normalized 0..1, to `send`."""

    def __init__(self, device, swap_xy, invert_x, invert_y, calibration, send):
        super().__init__(daemon=True, name="touch")
        self.send = send
        self.swap_xy, self.invert_x, self.invert_y = swap_xy, invert_x, invert_y
        self.calibration = calibration
        self.dev = None
        try:
            import evdev  # noqa: F401
        except ImportError:
            log.warning("python3-evdev not installed: touch disabled")
            return
        self.dev = self._open(device)

    @property
    def available(self):
        return self.dev is not None

    def _open(self, device):
        import evdev
        from evdev import ecodes as e
        if device == "none":
            return None
        paths = [device] if device != "auto" else evdev.list_devices()
        for p in paths:
            try:
                d = evdev.InputDevice(p)
            except OSError:
                continue
            caps = d.capabilities()
            abs_codes = [c[0] if isinstance(c, tuple) else c for c in caps.get(e.EV_ABS, [])]
            keys = caps.get(e.EV_KEY, [])
            if e.ABS_MT_POSITION_X in abs_codes or (e.ABS_X in abs_codes and e.BTN_TOUCH in keys):
                log.info("Touch device %s (%s)", d.path, d.name)
                return d
        log.info("No touchscreen found")
        return None

    def run(self):
        if not self.dev:
            return
        from evdev import ecodes as e
        d = self.dev
        mt = e.ABS_MT_POSITION_X in [c[0] if isinstance(c, tuple) else c for c in d.capabilities().get(e.EV_ABS, [])]
        ax = d.absinfo(e.ABS_MT_POSITION_X if mt else e.ABS_X)
        ay = d.absinfo(e.ABS_MT_POSITION_Y if mt else e.ABS_Y)
        xmin, xmax, ymin, ymax = self.calibration or (ax.min, ax.max, ay.min, ay.max)
        slots = {}           # slot -> [tracking_id, x, y]
        slot = 0
        single = [False, 0, 0]
        last_sent = None
        last_time = 0.0

        def norm(x, y):
            nx = (x - xmin) / float(max(1, xmax - xmin))
            ny = (y - ymin) / float(max(1, ymax - ymin))
            if self.swap_xy:
                nx, ny = ny, nx
            if self.invert_x:
                nx = 1.0 - nx
            if self.invert_y:
                ny = 1.0 - ny
            return {"x": round(min(1.0, max(0.0, nx)), 4), "y": round(min(1.0, max(0.0, ny)), 4)}

        for ev in d.read_loop():
            if ev.type == e.EV_ABS:
                if mt:
                    if ev.code == e.ABS_MT_SLOT:
                        slot = ev.value
                    elif ev.code == e.ABS_MT_TRACKING_ID:
                        if ev.value < 0:
                            slots.pop(slot, None)
                        else:
                            slots.setdefault(slot, [ev.value, 0, 0])[0] = ev.value
                    elif ev.code == e.ABS_MT_POSITION_X:
                        slots.setdefault(slot, [0, 0, 0])[1] = ev.value
                    elif ev.code == e.ABS_MT_POSITION_Y:
                        slots.setdefault(slot, [0, 0, 0])[2] = ev.value
                else:
                    if ev.code == e.ABS_X:
                        single[1] = ev.value
                    elif ev.code == e.ABS_Y:
                        single[2] = ev.value
            elif ev.type == e.EV_KEY and ev.code == e.BTN_TOUCH and not mt:
                single[0] = ev.value != 0
            elif ev.type == e.EV_SYN and ev.code == e.SYN_REPORT:
                if mt:
                    points = [norm(v[1], v[2]) for _, v in sorted(slots.items())][:4]
                else:
                    points = [norm(single[1], single[2])] if single[0] else []
                now = time.monotonic()
                # Releases and new contacts go out immediately; moves are capped at ~60/s.
                if points != last_sent and (len(points) != len(last_sent or []) or now - last_time >= 1 / 60):
                    self.send(json.dumps({"type": "touch", "points": points}))
                    last_sent, last_time = points, now


# --------------------------------------------------------------------------- media session

def has_element(name):
    return Gst.ElementFactory.find(name) is not None


def make(factory, **props):
    el = Gst.ElementFactory.make(factory, None)
    if el is None:
        raise RuntimeError("GStreamer element '%s' missing" % factory)
    for k, v in props.items():
        if el.find_property(k.replace("_", "-")) is not None:
            el.set_property(k.replace("_", "-"), v)
    return el


class Session:
    """One webrtcbin pipeline for one driver connection."""

    def __init__(self, opts, on_message, on_closed):
        self.opts = opts
        self.on_message = on_message
        self.on_closed = on_closed
        self.channel = None          # "control": ordered, reliable (touch, state)
        self.feedback = None         # "feedback": unordered (loss reports, keyframe requests)
        self.depay = None
        self.jitterbuffer = None
        # Lost packets the jitter buffer asked for, waiting to be sent to the driver in one message.
        self._nack_lock = threading.Lock()
        self._nack_pending = []
        self._nack_timer = None
        self.nacks_sent = 0
        self._reported = set()       # distinct packets reported lost since the last loss log line
        self._loss_last = None
        self._loss_timer = None
        self.frames = 0
        self.started = time.monotonic()
        self.closed = False
        # Waiting-for-keyframe state. Probes set and clear it from streaming threads; the retry
        # timer reads it on the main loop.
        self._kf_lock = threading.Lock()
        self._kf_waiting = False
        self._kf_since = 0.0
        self._kf_requests = 0
        self._kf_last_sent = 0.0
        self._kf_next_log = 0.0
        self._kf_timer = None

        self.pipe = Gst.Pipeline.new("piscreen")
        self.webrtc = make("webrtcbin", bundle_policy=GstWebRTC.WebRTCBundlePolicy.MAX_BUNDLE,
                           latency=opts.latency)
        self.pipe.add(self.webrtc)
        if opts.retransmit == "on":
            self._enable_retransmission()
        self.webrtc.connect("pad-added", self._on_pad_added)
        self.webrtc.connect("on-data-channel", self._on_data_channel)
        self.webrtc.connect("notify::connection-state", self._on_connection_state)
        bus = self.pipe.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", self._on_error)
        bus.connect("message::warning", lambda b, m: log.warning("GStreamer: %s", m.parse_warning()[0].message))
        self.pipe.set_state(Gst.State.PLAYING)

    # -- lost-packet recovery --
    def _enable_retransmission(self):
        """Let the jitter buffer ask for lost packets again, and pass its requests to the driver.

        The driver (0.1.3+) keeps its last ~2000 packets and resends the ones listed in a "nack"
        message. The requests go over the data channel rather than RTCP: SIPSorcery only reads the
        first entry of an RTCP NACK, and webrtcbin doesn't reliably send them without RTX."""
        self.webrtc.connect("on-new-transceiver", self._on_new_transceiver)
        rtpbin = self.webrtc.get_by_name("rtpbin")
        if rtpbin is None:
            log.warning("webrtcbin has no 'rtpbin' child: lost packets won't be asked for again")
            return
        rtpbin.connect("new-jitterbuffer", self._on_new_jitterbuffer)

    @staticmethod
    def _on_new_transceiver(webrtc, transceiver):
        if transceiver.find_property("do-nack") is not None:
            transceiver.set_property("do-nack", True)

    def _on_new_jitterbuffer(self, rtpbin, jitterbuffer, session, ssrc):
        # Runs after webrtcbin's own handler, so this setting wins.
        jitterbuffer.set_property("do-retransmission", True)
        # By default the jitter buffer also asks for the *next* packet when it's later than the frame
        # rate suggests. SimHub only renders when the dashboard changes, so the next packet is often
        # not late, just not sent yet: those requests are wasted traffic on a weak link.
        if jitterbuffer.find_property("rtx-next-seqnum") is not None:
            jitterbuffer.set_property("rtx-next-seqnum", False)
        self.jitterbuffer = jitterbuffer
        jitterbuffer.get_static_pad("sink").add_probe(Gst.PadProbeType.EVENT_UPSTREAM, self._on_retransmission_request)
        log.info("Jitter buffer for SSRC %08x: %d ms, asking for lost packets again", ssrc,
                 jitterbuffer.get_property("latency"))
        if self._loss_timer is None:
            self._loss_timer = GLib.timeout_add_seconds(LOSS_LOG_S, self._log_loss)

    def _on_retransmission_request(self, pad, info):
        ev = info.get_event()
        if ev is None or ev.type != Gst.EventType.CUSTOM_UPSTREAM or not ev.has_name("GstRTPRetransmissionRequest"):
            return Gst.PadProbeReturn.OK
        seq = ev.get_structure().get_value("seqnum")
        if seq is None:
            return Gst.PadProbeReturn.OK
        with self._nack_lock:
            self._nack_pending.append(int(seq) & 0xFFFF)
            if self._nack_timer is None:
                self._nack_timer = GLib.timeout_add(NACK_BATCH_MS, self._flush_nacks)
        return Gst.PadProbeReturn.OK

    def _flush_nacks(self):
        with self._nack_lock:
            seqs, self._nack_pending = self._nack_pending, []
            self._nack_timer = None
        # Only a 0.1.3+ driver opens "feedback" and resends packets; older ones would log each report
        # as an unknown message.
        if seqs and not self.closed and self.feedback is not None:
            self.nacks_sent += len(seqs)
            with self._nack_lock:
                self._reported.update(seqs)
            self.send_feedback(json.dumps({"type": "nack", "seqs": sorted(set(seqs))}))
        return False

    def loss_stats(self):
        """The jitter buffer's counters: packets received, lost for good, late, asked for again."""
        jb = self.jitterbuffer
        if jb is None:
            return None
        st = jb.get_property("stats")
        out = {}
        for key in ("num-pushed", "num-lost", "num-late", "num-duplicates", "rtx-count", "rtx-success-count"):
            ok, val = st.get_uint64(key)
            if ok:
                out[key.replace("-", "_")] = val
        ok, rtt = st.get_uint64("rtx-rtt")
        if ok:
            out["rtx_rtt_ms"] = round(rtt / 1e6, 1)
        out["nack_requests_sent"] = self.nacks_sent
        return out

    def _log_loss(self):
        if self.closed:
            self._loss_timer = None
            return False
        now = self.loss_stats()
        if now is None:
            return True
        last, self._loss_last = self._loss_last or {}, now
        d = {k: now.get(k, 0) - last.get(k, 0) for k in now if k != "rtx_rtt_ms"}
        with self._nack_lock:
            reported, self._reported = len(self._reported), set()
        lost = d.get("num_lost", 0)
        if d.get("num_pushed", 0) or lost:
            # Resent packets reuse their original numbers, so the jitter buffer counts one that arrives
            # in time as an ordinary packet. What was reported and not lost for good was recovered.
            log.info("Video %ds: %d packets, %d reported lost to the driver, ~%d recovered by resending, "
                     "%d lost for good, %d arrived too late (raise latency if this is high)",
                     LOSS_LOG_S, d.get("num_pushed", 0), reported, max(0, reported - lost), lost,
                     d.get("num_late", 0))
        return True

    # -- negotiation (called from an HTTP worker thread; webrtcbin promises are thread-safe) --
    def answer(self, offer_sdp, timeout=10.0):
        log.debug("Offer SDP:\n%s", offer_sdp)
        ok, msg = GstSdp.SDPMessage.new_from_text(offer_sdp)
        if ok != GstSdp.SDPResult.OK:
            raise ValueError("unparsable SDP offer")
        offer = GstWebRTC.WebRTCSessionDescription.new(GstWebRTC.WebRTCSDPType.OFFER, msg)
        p = Gst.Promise.new()
        self.webrtc.emit("set-remote-description", offer, p)
        p.wait()
        p = Gst.Promise.new()
        self.webrtc.emit("create-answer", None, p)
        p.wait()
        reply = p.get_reply()
        answer = reply.get_value("answer") if reply else None
        if answer is None:
            raise RuntimeError("webrtcbin produced no answer: %s" % (reply.to_string() if reply else "no reply"))
        p = Gst.Promise.new()
        self.webrtc.emit("set-local-description", answer, p)
        p.wait()
        # No trickle ICE: wait until host candidates are in the local description.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.webrtc.get_property("ice-gathering-state") == GstWebRTC.WebRTCICEGatheringState.COMPLETE:
                break
            time.sleep(0.02)
        else:
            log.warning("ICE gathering did not complete in %.0fs; answering with what we have", timeout)
        answer_sdp = self.webrtc.get_property("local-description").sdp.as_text()
        log.debug("Answer SDP:\n%s", answer_sdp)
        return answer_sdp

    # -- media --
    def _on_pad_added(self, webrtc, pad):
        if pad.get_direction() != Gst.PadDirection.SRC:
            return
        caps = pad.get_current_caps()
        s = caps.get_structure(0) if caps else None
        if not s or s.get_string("media") != "video":
            log.info("Ignoring pad %s", caps.to_string() if caps else "?")
            return
        log.info("Incoming %s", s.get_string("encoding-name"))
        # Nothing may drop packets in front of the depayloader: one lost RTP packet breaks the
        # whole frame, and a keyframe arrives as a burst of dozens of packets. While the decoder
        # is busy, webrtcbin's jitter buffer holds the packets.
        depay = make("rtph264depay", request_keyframe=True, wait_for_keyframe=True)
        decoder = self._decoder()
        # Keep the display from holding up the decoder. At most one decoded frame waits here, and
        # a newer frame replaces it. Dropping whole decoded frames is safe; dropping packets isn't.
        latest = make("queue", max_size_buffers=1, max_size_bytes=0, max_size_time=0, leaky=2)
        elements = [depay, make("h264parse"), decoder, latest] + self._sink_chain()
        for el in elements:
            self.pipe.add(el)
        for a, b in zip(elements, elements[1:]):
            if not a.link(b):
                log.error("Cannot link %s -> %s", a.get_name(), b.get_name())
        for el in elements:
            el.sync_state_with_parent()
        if isinstance(elements[-1], Gst.Bin):  # autovideosink: say which real sink it picked
            GLib.timeout_add(1000, self._log_bin_children, elements[-1])
        self.depay = depay
        # rtph264depay asks upstream for a keyframe when it sees loss; webrtcbin doesn't reliably
        # turn that into an RTCP PLI, so these requests go over the data channel too.
        depay.get_static_pad("sink").add_probe(Gst.PadProbeType.EVENT_UPSTREAM, self._on_upstream_event)
        depay.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self._on_depayloaded)
        decoder.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self._count_frame)
        pad.link(depay.get_static_pad("sink"))
        # The IDR that triggered pad-added usually arrives before this chain is linked and gets
        # dropped. The depayloader also starts out waiting for a keyframe, so ask until one arrives.
        self._wait_for_keyframe("start of stream")
        if self.sink_kind == "desktop":
            # Desktop testing: clicks/drags in the video window act as a single touch.
            self._mouse_down = False
            self._last_move = 0.0
            elements[-2].get_static_pad("src").add_probe(Gst.PadProbeType.EVENT_UPSTREAM, self._on_navigation)

    # -- keyframe recovery --
    def _wait_for_keyframe(self, why):
        """Ask the driver for a keyframe now, then every KEYFRAME_RETRY_S until one gets through
        the depayloader. rtph264depay asks only once per loss and drops every frame until a
        keyframe arrives. If that keyframe also loses a packet, the picture would otherwise stay
        frozen until the driver's next periodic keyframe."""
        now = time.monotonic()
        with self._kf_lock:
            if not self._kf_waiting:
                self._kf_waiting, self._kf_since, self._kf_requests = True, now, 0
                self._kf_next_log = 2.0
                log.info("Waiting for a keyframe (%s), asking the driver", why)
            if self._kf_timer is None:
                self._kf_timer = GLib.timeout_add(int(KEYFRAME_RETRY_S * 1000), self._retry_keyframe)
            send = now - self._kf_last_sent >= 0.1  # the depayloader often asks twice in a row
            if send:
                self._kf_last_sent = now
                self._kf_requests += 1
        if send:
            self.send_feedback(json.dumps({"type": "keyframe"}))

    def _retry_keyframe(self):
        """Main-loop timer: repeat the request while the picture still waits for a keyframe."""
        now = time.monotonic()
        with self._kf_lock:
            if self.closed or not self._kf_waiting:
                self._kf_timer = None
                return False
            if now - self._kf_last_sent < KEYFRAME_RETRY_S * 0.8:  # a fresh loss just asked
                return True
            self._kf_last_sent = now
            self._kf_requests += 1
            waited, requests = now - self._kf_since, self._kf_requests
            report = waited >= self._kf_next_log
            if report:
                self._kf_next_log *= 2  # 2, 4, 8 ... s: bounded log volume while SimHub is idle
        if report:
            log.warning("Still no keyframe after %.1f s (%d requests sent)", waited, requests)
        self.send_feedback(json.dumps({"type": "keyframe"}))
        return True

    def _on_depayloaded(self, pad, info):
        """A keyframe got through the depayloader in one piece: the picture can update again."""
        if self._kf_waiting:
            buf = info.get_buffer()
            if buf is not None and not buf.has_flags(Gst.BufferFlags.DELTA_UNIT):
                with self._kf_lock:
                    was_waiting, self._kf_waiting = self._kf_waiting, False
                    waited, requests = time.monotonic() - self._kf_since, self._kf_requests
                if was_waiting:
                    log.info("Keyframe arrived after %d ms (%d requests)", waited * 1000, requests)
        return Gst.PadProbeReturn.OK

    def keyframe_wait_s(self):
        """Seconds the picture has been waiting for a keyframe, or None."""
        with self._kf_lock:
            return time.monotonic() - self._kf_since if self._kf_waiting else None

    @staticmethod
    def _log_bin_children(bin_):
        names, it = [], bin_.iterate_recurse()
        while True:
            res, el = it.next()
            if res != Gst.IteratorResult.OK:
                break
            if el.get_factory():
                names.append(el.get_factory().get_name())
        log.info("Video sink: %s", ", ".join(names))
        return False

    def _on_navigation(self, pad, info):
        ev = info.get_event()
        if ev is None or ev.type != Gst.EventType.NAVIGATION:
            return Gst.PadProbeReturn.OK
        caps = pad.get_current_caps()
        if not caps:
            return Gst.PadProbeReturn.OK
        st = caps.get_structure(0)
        w, h = st.get_value("width"), st.get_value("height")
        kind = GstVideo.Navigation.event_get_type(ev)
        N = GstVideo.NavigationEventType
        if kind in (N.MOUSE_BUTTON_PRESS, N.MOUSE_BUTTON_RELEASE):
            ok, button, x, y = GstVideo.Navigation.event_parse_mouse_button_event(ev)
            if not ok or button != 1:
                return Gst.PadProbeReturn.OK
            self._mouse_down = kind == N.MOUSE_BUTTON_PRESS
        elif kind == N.MOUSE_MOVE and self._mouse_down:
            ok, x, y = GstVideo.Navigation.event_parse_mouse_move_event(ev)
            now = time.monotonic()
            if not ok or now - self._last_move < 1 / 60:
                return Gst.PadProbeReturn.OK
            self._last_move = now
        else:
            return Gst.PadProbeReturn.OK
        points = [{"x": round(min(1, max(0, x / w)), 4), "y": round(min(1, max(0, y / h)), 4)}] if self._mouse_down else []
        if kind != N.MOUSE_MOVE:
            log.info("Click %s at (%.1f, %.1f) on %dx%d video -> %s",
                     "press" if self._mouse_down else "release", x, y, w, h, points)
        self.send(json.dumps({"type": "touch", "points": points}))
        return Gst.PadProbeReturn.OK

    def _on_upstream_event(self, pad, info):
        ev = info.get_event()
        if ev is not None and GstVideo.video_event_is_force_key_unit(ev):
            # The depayloader saw missing packets or an incomplete frame (or /pli asked).
            self._wait_for_keyframe("video packets lost")
        return Gst.PadProbeReturn.OK

    def request_keyframe_rtcp(self):
        """Ask upstream for a keyframe the way packet loss does: rtpsession turns it into an RTCP PLI."""
        depay = getattr(self, "depay", None)
        if depay is None:
            return False
        ev = GstVideo.video_event_new_upstream_force_key_unit(Gst.CLOCK_TIME_NONE, True, 0)
        return depay.get_static_pad("sink").push_event(ev)

    def snapshot_png(self, timeout=3.0):
        """PNG of the next decoded frame. Copies one frame on request only: holding decoder
        buffers (dmabuf pool on the Pi) would stall the hardware decoder."""
        self._snap_event = threading.Event()
        self._snap_sample = None
        self._want_snapshot = True
        if not self._snap_event.wait(timeout):
            self._want_snapshot = False
            return None
        png = GstVideo.video_convert_sample(self._snap_sample, Gst.Caps.from_string("image/png"), Gst.SECOND)
        ok, info = png.get_buffer().map(Gst.MapFlags.READ)
        data = bytes(info.data)
        png.get_buffer().unmap(info)
        return data

    def _count_frame(self, pad, info):
        if getattr(self, "_want_snapshot", False):
            self._want_snapshot = False
            self._snap_sample = Gst.Sample.new(info.get_buffer().copy_deep(), pad.get_current_caps(), None, None)
            self._snap_event.set()
        self.frames += 1
        if self.frames == 1:
            log.info("First frame decoded (%s)", pad.get_current_caps().to_string() if pad.get_current_caps() else "?")
        return Gst.PadProbeReturn.OK

    def _decoder(self):
        choice = self.opts.decoder
        if choice == "auto":
            for name in ("v4l2h264dec", "avdec_h264", "openh264dec"):
                if has_element(name):
                    choice = name
                    break
        log.info("Decoder %s", choice)
        return make(choice)

    def _sink_chain(self):
        sink = self.opts.sink
        if sink == "auto":
            if os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"):
                sink = "desktop"
            elif glob.glob("/dev/dri/card*"):
                sink = "kms"
            else:
                sink = "fbdev"
        self.sink_kind = sink
        log.info("Sink %s", sink)
        if sink == "kms":
            # skip-vsync: vc4 is an atomic driver whose plane update already waits for vblank;
            # kmssink's own extra wait would make every frame wait twice.
            kms = make("kmssink", sync=False, skip_vsync=True)
            if self.opts.kms_driver:
                kms.set_property("driver-name", self.opts.kms_driver)
            if self.opts.kms_connector >= 0:
                kms.set_property("connector-id", self.opts.kms_connector)
            chain = [make("videoconvert")]
            par = self._kms_pixel_aspect(kms)
            if par != (1, 1):
                chain.append(make("capssetter", caps=Gst.Caps.from_string(
                    "video/x-raw,pixel-aspect-ratio=%d/%d" % par)))
            return chain + [kms]
        if sink == "fbdev":
            return [make("videoconvert"), make("videoscale"),
                    make("fbdevsink", device=self.opts.fbdev, sync=False)]
        if sink == "desktop":
            return [make("videoconvert"), make("autovideosink", sync=False)]
        if sink == "fake":
            return [make("fakesink", sync=False)]
        if sink.startswith("png:"):  # debugging: keep the last few decoded frames as PNGs
            return [make("videoconvert"), make("pngenc"),
                    make("multifilesink", location=sink[4:], max_files=5)]
        raise ValueError("unknown sink " + sink)

    @staticmethod
    def _kms_pixel_aspect(kms):
        """kmssink keeps the picture's shape based on the panel's physical size (mm). If that size
        doesn't match the panel's pixel ratio, it letterboxes the video. SimHub renders at the
        panel's exact pixel size, so return the pixel aspect ratio kmssink assumes for the panel.
        Tagging the video with it makes kmssink map the picture 1:1 onto the panel."""
        t0 = time.monotonic()
        try:
            if kms.set_state(Gst.State.READY) == Gst.StateChangeReturn.FAILURE:  # opens the device
                log.warning("kmssink can't open the display (wrong kms_driver / kms_connector, or "
                            "another program owns it?)")
                return 1, 1
            conn, fd = kms.get_property("connector-id"), kms.get_property("fd")
            w, h = kms.get_property("display-width"), kms.get_property("display-height")
            mm_w, mm_h = drm_connector_mm(fd, conn)
        except (OSError, TypeError, ValueError) as e:
            log.info("Can't read the panel's physical size (%s); assuming square pixels", e)
            return 1, 1
        par = kms_device_par(w, h, mm_w, mm_h)
        log.info("KMS connector %d: %dx%d, %dx%d mm, pixel aspect %d/%d%s (display opened in %d ms%s)", conn, w, h,
                 mm_w, mm_h, par[0], par[1], "" if par == (1, 1) else ": compensating so the picture fills the panel",
                 (time.monotonic() - t0) * 1000, "" if kms.get_property("driver-name") else
                 "; setting kms_driver in piscreen.conf may make this faster")
        return par

    # -- data channel --
    def _on_data_channel(self, webrtc, channel):
        label = channel.get_property("label")
        log.info("Data channel '%s'", label)
        if label == "feedback":
            self.feedback = channel
        else:
            self.channel = channel
        channel.connect("on-message-string", lambda ch, msg: self.on_message(msg))
        channel.connect("on-open", lambda ch: log.info("Data channel '%s' open", label))

    def send(self, text):
        """Control channel: touch and anything that must arrive, in order."""
        self._send_on(self.channel, text)

    def send_feedback(self, text):
        """Loss reports and keyframe requests: the unordered channel if the driver opened one, so a
        lost message can't hold up newer ones."""
        ch = self.feedback
        if ch is None or ch.get_property("ready-state") != GstWebRTC.WebRTCDataChannelState.OPEN:
            ch = self.channel
        self._send_on(ch, text)

    @staticmethod
    def _send_on(ch, text):
        if ch is None or ch.get_property("ready-state") != GstWebRTC.WebRTCDataChannelState.OPEN:
            return
        try:
            if hasattr(ch, "send_string_full"):
                ch.send_string_full(text)
            else:
                ch.emit("send-string", text)
        except GLib.Error as e:
            log.warning("Data channel send failed: %s", e)

    # -- lifecycle --
    def _on_connection_state(self, webrtc, _pspec):
        state = webrtc.get_property("connection-state")
        log.info("WebRTC %s", state.value_nick)
        if state in (GstWebRTC.WebRTCPeerConnectionState.FAILED, GstWebRTC.WebRTCPeerConnectionState.CLOSED):
            GLib.idle_add(self.on_closed, self)

    def _on_error(self, bus, msg):
        err, dbg = msg.parse_error()
        log.error("GStreamer error from %s: %s (%s)", msg.src.get_name(), err.message, dbg)
        GLib.idle_add(self.on_closed, self)

    def stop(self):
        if self.closed:
            return
        self.closed = True
        for t in (self._kf_timer, self._nack_timer, self._loss_timer):
            if t is not None:
                try:
                    GLib.source_remove(t)
                except Exception:  # already ran and removed itself
                    pass
        self._kf_timer = self._nack_timer = self._loss_timer = None
        self.pipe.get_bus().remove_signal_watch()
        self.pipe.set_state(Gst.State.NULL)


# --------------------------------------------------------------------------- service

class Receiver:
    def __init__(self, opts):
        self.opts = opts
        self.lock = threading.Lock()
        self.session = None
        if opts.width and opts.height:
            self.width, self.height = opts.width, opts.height
        else:
            self.width, self.height = detect_display_size()
        self.backlight = Backlight(opts.backlight)
        self.brightness = 100
        self.simhub = False
        calib = tuple(int(v) for v in opts.touch_calibration.split(",")) if opts.touch_calibration else None
        self.touch = Touch(opts.touch_device, opts.touch_swap_xy, opts.touch_invert_x, opts.touch_invert_y,
                           calib, self.send)
        self.touch.start()

    def info(self):
        return {"name": socket.gethostname(), "width": self.width, "height": self.height,
                "touch": self.touch.available, "version": VERSION}

    def stats(self):
        s = self.session
        return {"session": s is not None and not s.closed,
                "frames": s.frames if s else 0,
                "uptime_s": round(time.monotonic() - s.started, 1) if s else 0,
                "simhub": self.simhub, "brightness": self.brightness,
                "loss": s.loss_stats() if s else None}

    def no_picture_reason(self):
        """Why /snapshot got no decoded frame within its timeout."""
        s = self.session
        if s is None or s.closed:
            return "no video session: the driver isn't connected\n"
        if not self.simhub:
            return "SimHub isn't rendering to this screen, so no new frames arrive\n"
        waited = s.keyframe_wait_s()
        if waited is not None:
            return "picture frozen: waiting %.1f s for a keyframe after lost video packets\n" % waited
        return ("no frame decoded in 3 s while SimHub is rendering: the picture is frozen, "
                "or the dashboard isn't changing\n")

    def new_session(self, offer_sdp):
        with self.lock:
            if self.session:
                log.info("Replacing existing session")
                self.session.stop()
            self.session = Session(self.opts, self.on_message, self.on_session_closed)
            return self.session.answer(offer_sdp)

    def on_session_closed(self, session):
        with self.lock:
            if self.session is session:
                log.info("Session ended after %d frames", session.frames)
                session.stop()
                self.session = None
        return False  # one-shot idle callback

    def send(self, text):
        s = self.session
        if s:
            s.send(text)

    def on_message(self, text):
        try:
            msg = json.loads(text)
        except ValueError:
            log.warning("Bad control message: %r", text)
            return
        kind = msg.get("type")
        if kind == "brightness":
            self.brightness = int(msg.get("value", 100))
            if self.simhub or not self.opts.idle_backlight_off:
                self.backlight.set_percent(self.brightness)
        elif kind == "state":
            self.simhub = bool(msg.get("simhub"))
            log.info("SimHub %s", "rendering" if self.simhub else "idle")
            if self.opts.idle_backlight_off:
                self.backlight.set_percent(self.brightness if self.simhub else 0)
        else:
            log.info("Control message: %s", text)


def make_handler(rx):
    class Handler(BaseHTTPRequestHandler):
        server_version = "piscreen/" + VERSION

        def log_message(self, fmt, *args):
            log.debug("%s %s", self.address_string(), fmt % args)

        def _reply(self, code, body, ctype):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/info":
                self._reply(200, json.dumps(rx.info()), "application/json")
            elif self.path == "/snapshot":  # next decoded frame as PNG (waits for SimHub to render one)
                s = rx.session
                png = s.snapshot_png() if s else None
                if png:
                    self._reply(200, png, "image/png")
                else:
                    self._reply(409, rx.no_picture_reason(), "text/plain")
            elif self.path == "/stats":
                self._reply(200, json.dumps(rx.stats()), "application/json")
            else:
                self._reply(404, "not found\n", "text/plain")

        def do_POST(self):
            if self.path == "/touch":  # testing without a touchscreen: body = {"points":[{"x":0.5,"y":0.5}]}
                length = int(self.headers.get("Content-Length") or 0)
                points = json.loads(self.rfile.read(length) or b"{}").get("points", [])
                rx.send(json.dumps({"type": "touch", "points": points}))
                self._reply(204, b"", "text/plain")
                return
            if self.path == "/pli":  # testing: request a keyframe the way the depayloader does on packet loss
                s = rx.session
                ok = bool(s and s.request_keyframe_rtcp())
                self._reply(200 if ok else 409, ("sent\n" if ok else "no video session\n"), "text/plain")
                return
            if self.path != "/offer":
                self._reply(404, "not found\n", "text/plain")
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 64 * 1024:
                self._reply(400, "missing or oversized SDP\n", "text/plain")
                return
            offer = self.rfile.read(length).decode("utf-8", "replace")
            log.info("Offer from %s", self.client_address[0])
            try:
                answer = rx.new_session(offer)
            except Exception as e:  # report negotiation failures to the driver
                log.exception("Negotiation failed")
                self._reply(500, "negotiation failed: %s\n" % e, "text/plain")
                return
            self._reply(201, answer, "application/sdp")

    return Handler


def parse_args():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--config", default="/etc/piscreen.conf",
                   help="key=value file; keys are the long option names without dashes")
    p.add_argument("--bind", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8090)
    p.add_argument("--width", type=int, default=0, help="override detected display width")
    p.add_argument("--height", type=int, default=0, help="override detected display height")
    p.add_argument("--decoder", default="auto", help="auto | v4l2h264dec | avdec_h264 | openh264dec")
    p.add_argument("--sink", default="auto", help="auto | kms | fbdev | desktop | fake | png:/path/frame-%%05d.png")
    p.add_argument("--kms-driver", default="", help="kmssink driver-name, e.g. vc4 (default: kmssink picks)")
    p.add_argument("--kms-connector", type=int, default=-1, help="kmssink connector-id")
    p.add_argument("--fbdev", default="/dev/fb0")
    p.add_argument("--latency", type=int, default=200,
                   help="jitter buffer, ms: how long a late or resent packet can still be used")
    p.add_argument("--retransmit", default="on", choices=("on", "off"),
                   help="ask the driver to resend lost video packets (needs driver 0.1.3+)")
    p.add_argument("--touch-device", default="auto", help="auto | none | /dev/input/eventN")
    p.add_argument("--touch-swap-xy", action="store_true")
    p.add_argument("--touch-invert-x", action="store_true")
    p.add_argument("--touch-invert-y", action="store_true")
    p.add_argument("--touch-calibration", default="", help="xmin,xmax,ymin,ymax raw touch range")
    p.add_argument("--backlight", default="auto", help="auto | none | /sys/class/backlight/<name>")
    p.add_argument("--idle-backlight-off", action="store_true", help="turn the backlight off while SimHub is idle")
    p.add_argument("-v", "--verbose", action="store_true")

    # Config file values become defaults; command-line flags still win.
    pre, _ = p.parse_known_args()
    if os.path.exists(pre.config):
        defaults = {}
        for line in open(pre.config):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = (x.strip() for x in line.split("=", 1))
            v = v.split(" #", 1)[0].strip()  # allow "key = value  # comment"
            k = k.replace("-", "_")
            action = next((a for a in p._actions if a.dest == k), None)
            if action is None:
                continue
            if action.const is True:  # store_true flags
                defaults[k] = v.lower() in ("1", "true", "yes", "on")
            elif action.type is int:
                defaults[k] = int(v)
            else:
                defaults[k] = v
        p.set_defaults(**defaults)
    return p.parse_args()


def main():
    opts = parse_args()
    logging.basicConfig(level=logging.DEBUG if opts.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    Gst.init(None)
    log.info("PiScreen receiver %s, GStreamer %s", VERSION, Gst.version_string())
    for el in ("webrtcbin", "rtph264depay", "h264parse", "nicesrc", "sctpenc"):
        if not has_element(el):
            log.error("Missing GStreamer element %s (see pi/install.sh)", el)

    rx = Receiver(opts)
    log.info("Display %dx%d, touch %s", rx.width, rx.height, "yes" if rx.touch.available else "no")
    server = ThreadingHTTPServer((opts.bind, opts.port), make_handler(rx))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True, name="http").start()
    log.info("Listening on http://%s:%d", opts.bind, opts.port)

    loop = GLib.MainLoop()
    # New GLib/PyGObject: GLibUnix.signal_add (GLib.unix_signal_add is deprecated there). Older
    # setups have no GLibUnix (Bookworm), or a GLibUnix without signal_add (seen on a Pi in the
    # field, where it raised AttributeError). Both still have GLib.unix_signal_add.
    try:
        gi.require_version("GLibUnix", "2.0")
        from gi.repository import GLibUnix
        add_signal = GLibUnix.signal_add
    except (ImportError, ValueError, AttributeError):
        add_signal = GLib.unix_signal_add
    for sig in (signal.SIGINT, signal.SIGTERM):
        add_signal(GLib.PRIORITY_DEFAULT, sig, lambda *a: (loop.quit(), False)[1])
    try:
        loop.run()
    finally:
        server.shutdown()
        if rx.session:
            rx.session.stop()


if __name__ == "__main__":
    main()
