#!/usr/bin/env python3
"""On-air bench test for modem73's audio port, run on two stations at once.

    bench.py -r [--port HOST:PORT] [--kiss HOST:PORT]     # start this one first
    bench.py -s [--port HOST:PORT] [--kiss HOST:PORT] [options]

-s leads the run, -r follows it. The two scripts talk over the radio with
modem73 data packets (DATA_TX / DATA_RX, in the stations' current mode) and
go through the tests in order. Each station measures with its own RX audio
and sample_index, and sends what it measured back over the air, so the two
clocks never need to agree. When a test needs someone to watch a radio or
a screen, it stops, waits for Enter, then asks what was seen.

Tests (each in both directions unless --one-way):
  timing  2 s tone: length heard vs the clip, CSMA wait, PTT overhead,
          the TX flag; then a look at each station's TUI
  data    5 DATA_TX packets -> DATA_RX with SNR/BER/mode; a 3000-byte
          packet as one job (needs --frag, otherwise reported as skipped)
  answer  reply to a heard tone with and without "answer": time to key up
  lease   Bell 103 while the other station's receiver holds busy leases,
          then without leases: does its queued TX wait for the Bell?
  stop    tx_stop 4 s into a 10 s tone, then a 1 s tone; tx_cancel
  kiss    a KISS frame is a job (source "kiss") and reaches the other side
  soak    both stations listen for --soak minutes with some traffic:
          no false Bell locks, no gaps in sample_index

Everything here keys the radio, repeatedly, for about 25 minutes. Run it
only on a frequency you may transmit on, with nothing else (modem73_chat,
other KISS clients) using the two modem73s. Both modem73s need the same
mode. Results also go to bench-<s|r>-<time>.jsonl.
"""
import argparse
import difflib
import json
import math
import platform
import queue
import random
import socket
import struct
import sys
import threading
import time
import zlib

import bell103
from port import Port, RX_AUDIO, TX_AUDIO, DATA_TX, DATA_RX, MSG, FLAG_TX, FLAG_BUSY, FLAG_GAP, \
    rx_audio, parse_target
from send_test_tone import tone

TONE_HZ = 843.75   # a bin centre at 12 kHz / 256; clear of Bell and of modem73's 1500 Hz lead tone
MAGIC_C = b"M73C"  # control messages between the two scripts
MAGIC_D = b"M73D"  # test data packets
POST_ACTIONS = {"tone", "bell", "data_send", "big", "answer", "lease", "stop", "cancel", "kiss", "soak"}
BUSY_POLL_S = 60   # while the other side says "busy", ask again this often
TESTS = ["timing", "data", "answer", "lease", "stop", "kiss", "soak"]
OTHER = {"S": "R", "R": "S"}


class Skip(Exception):
    pass


class Quit(Exception):
    pass


def bell_text(chars):
    base = "THE QUICK BROWN FOX JUMPS OVER THE LAZY DOG 0123456789 "
    out, i = "", 0
    while len(out) < chars:
        out += f"{i:03d} " + base
        i += 1
    return out[:chars]


# ---- test tone detector ------------------------------------------------------

class ToneTrack:
    """Finds TONE_HZ in RX audio: 256-sample Hann blocks at 12 kHz, power in
    the tone's 3 bins against the whole block. A pure tone gives ~1, noise
    and OFDM give little. Keeps segments [start_idx, end_idx|None, peak]."""
    N = 256

    def __init__(self, rate, freq):
        self.dec = max(1, int(rate // 12000))
        fs = rate / self.dec
        k = round(freq * self.N / fs)
        self.coeffs = [2 * math.cos(2 * math.pi * kk / self.N) for kk in (k - 1, k, k + 1)]
        self.win = [0.5 - 0.5 * math.cos(2 * math.pi * i / self.N) for i in range(self.N)]
        self.segs = []
        self.reset(0)

    def reset(self, index):
        self.buf, self.carry, self.carry_idx = [], [], 0
        self.hits = self.miss = 0
        self.on = False
        if self.segs and self.segs[-1][1] is None:
            self.segs[-1][1] = index

    def feed(self, index, s):
        d = self.dec
        if self.carry:
            s = self.carry + list(s)
            index = self.carry_idx
        n = len(s) - len(s) % d
        self.carry, self.carry_idx = list(s[n:]), index + n
        dec = list(s[:n]) if d == 1 else [sum(s[i:i + d]) / d for i in range(0, n, d)]
        pos = 0
        while pos < len(dec):
            if not self.buf:
                self.buf_idx = index + pos * d
            take = min(self.N - len(self.buf), len(dec) - pos)
            self.buf.extend(dec[pos:pos + take])
            pos += take
            if len(self.buf) == self.N:
                self._block(self.buf_idx)
                self.buf = []

    def _block(self, idx):
        x = [a * w for a, w in zip(self.buf, self.win)]
        e = sum(v * v for v in x)
        p = 0.0
        for c in self.coeffs:
            s1 = s2 = 0.0
            for v in x:
                s1, s2 = v + c * s1 - s2, s1
            p += s1 * s1 + s2 * s2 - c * s1 * s2
        ratio = 2 * p / (self.N * e) if e > 1e-9 else 0.0
        if ratio > (0.3 if self.on else 0.5):
            self.miss = 0
            self.hits += 1
            if self.hits == 1:
                self.first_hit = idx
            if not self.on and self.hits >= 2:
                self.on = True
                self.segs.append([self.first_hit, None, 0.0])
        else:
            self.hits = 0
            self.miss += 1
            if self.miss == 1:
                self.first_miss = idx
            if self.on and self.miss >= 2:
                self.on = False
                self.segs[-1][1] = self.first_miss
        if self.on:
            self.segs[-1][2] = max(self.segs[-1][2], max(map(abs, self.buf)))


# ---- one station: its audio port, what it hears, its actions ----------------

class Station:
    def __init__(self, a, role):
        self.role = role
        self.chunk_max = self.chunk = a.chunk
        self.control_target = a.control
        self.level = a.level
        self.kiss_target = a.kiss
        self.auto = a.auto
        self.auto_delay = a.auto_delay
        self.p = Port(a.port)
        orig = self.p.send

        def send(mtype, payload=b""):  # read() leaves short timeouts on the socket
            self.p.s.settimeout(10)
            orig(mtype, payload)
        self.p.send = send
        self.rate = self.p.sample_rate
        self.idx = 0
        self.next_idx = None
        self.gaps = self.breaks = 0
        self.tx_spans, self._tx_on = [], None
        self.peak = 0.0
        self.tone = ToneTrack(self.rate, TONE_HZ)
        self.bell = bell103.Receiver(self.p, "originate", lease=False, quiet=True)
        self.bell_on = False
        self.bell_segs = []     # [lock_idx, end_idx|None, text, cut]
        self.data = []          # (idx, info, payload) for MAGIC_D packets
        self.events = {}
        self.kiss_jobs = []
        self.replies = []
        self.ctrl = []
        self.parts = {}
        self.ctl_jobs = set()
        self.link = {}
        self.post_result = None
        self.on_ctrl = None     # follower: sees each control message as it arrives
        self.after_pump = None  # follower: sends its urgent answers from here
        self._nest = 0          # >0 while waiting for an audio-port reply
        self.keys = queue.Queue()
        threading.Thread(target=self._keys, daemon=True).start()
        for m in self.p.pending:
            self._msg(m)
        self.p.pending = []
        self.hello = self.command({"cmd": "hello"})
        self.fit_chunk()
        self.log_f = open(f"bench-{role.lower()}-{time.strftime('%Y%m%d-%H%M%S')}.jsonl", "w")

    def log(self, obj):
        obj = dict(obj, t=round(time.time(), 3))
        self.log_f.write(json.dumps(obj) + "\n")
        self.log_f.flush()

    def ms(self, n):
        return round(n * 1000 / self.rate)

    # ---- reading ----
    def _keys(self):
        for line in sys.stdin:
            self.keys.put(line.rstrip("\r\n"))
        self.keys.put(None)

    def pump(self, timeout=0.2):
        r = self.p.read(timeout=max(0.001, timeout))
        if r is None:
            if self.after_pump and not self._nest:
                self.after_pump()
            return
        t, pl = r
        if t == RX_AUDIO:
            self._audio(*rx_audio(pl))
        elif t == DATA_RX:
            (hl,) = struct.unpack_from("<I", pl)
            self._data(json.loads(pl[4:4 + hl]), pl[4 + hl:])
        elif t == MSG:
            self._msg(json.loads(pl))
        if self.after_pump and not self._nest:
            self.after_pump()

    def wait(self, cond, timeout):
        end = time.time() + timeout
        while not cond():
            left = end - time.time()
            if left <= 0:
                return False
            self.pump(min(0.2, left))
        return True

    def settle(self, seconds):
        self.wait(lambda: False, seconds)

    def _audio(self, flags, index, s):
        if self.next_idx is not None and index != self.next_idx:
            self.breaks += 1
        self.next_idx = self.idx = index + len(s)
        tx, gap = bool(flags & FLAG_TX), bool(flags & FLAG_GAP)
        self.gaps += gap
        if tx and self._tx_on is None:
            self._tx_on = index
        elif not tx and self._tx_on is not None:
            self.tx_spans.append((self._tx_on, index))
            self._tx_on = None
        if tx or gap:
            self.tone.reset(index)
        if not tx and len(s):
            self.peak = max(self.peak, max(map(abs, s)))
            self.tone.feed(index, s)
        if not self.bell_on:
            return
        b = self.bell
        if (tx or gap) and b.heard:  # our own TX or a gap ends what we were hearing
            b.heard = False
            self._bell_end(index, cut=tx)
            b.demod.reset()
        was = b.heard
        b.audio(flags, index, s)
        if b.heard and not was:
            self.bell_segs.append([index, None, "", False, len(b.messages)])
        elif was and not b.heard:
            self._bell_end(index, cut=False)

    def _bell_end(self, index, cut):
        b = self.bell
        if b.text:  # cut short: the Receiver didn't see the carrier go
            b.messages.append(bytes(b.text))
            b.text = bytearray()
        if self.bell_segs and self.bell_segs[-1][1] is None:
            seg = self.bell_segs[-1]
            text = b.messages[-1] if len(b.messages) > seg[4] else b""
            seg[1:4] = [index, text.decode("latin-1"), cut]

    def _data(self, info, data):
        if data.startswith(MAGIC_C) and len(data) >= 15:
            role = data[4:5].decode()
            sess = data[5:9].decode()
            n, i, cnt = struct.unpack_from(">IBB", data, 9)
            if role == self.role:
                return
            self.link = {"snr": info.get("snr"), "mode": info.get("mode")}
            key = (role, sess, n, cnt)  # a re-send in smaller pieces has another cnt
            parts = self.parts.setdefault(key, {})
            parts[i] = data[15:]
            if len(parts) == cnt:
                del self.parts[key]
                try:
                    m = json.loads(zlib.decompress(b"".join(parts[k] for k in range(cnt))))
                except (ValueError, zlib.error, KeyError):
                    return
                if not (self.on_ctrl and self.on_ctrl(m)):
                    self.ctrl.append(m)
        elif data.startswith(MAGIC_D):
            self.data.append((self.idx, info, data))

    def _msg(self, m):
        if "event" in m:
            m["rt"] = time.time()
            self.events.setdefault(m.get("job"), []).append(m)
            if m["event"] == "tx_queued" and m.get("source") == "kiss":
                self.kiss_jobs.append(m["job"])
        elif m.get("reply") != "channel_busy":
            self.replies.append(m)

    def wait_reply(self, name, timeout=10):
        got = []

        def find():
            for i, m in enumerate(self.replies):
                if m.get("reply") in (name, "error"):
                    got.append(self.replies.pop(i))
                    return True
            return False
        self._nest += 1  # nothing else may send (and take this reply) meanwhile
        try:
            if not self.wait(find, timeout):
                raise RuntimeError(f"no reply to {name} from the audio port")
        finally:
            self._nest -= 1
        return got[0]

    # ---- talking to modem73 ----
    def command(self, obj, timeout=10):
        self.p.send(MSG, json.dumps(obj).encode())
        return self.wait_reply(obj["cmd"], timeout)

    def tx_audio(self, samples, **hdr):
        self.p.send_with_header(TX_AUDIO, hdr, samples.tobytes())
        r = self.wait_reply("tx")
        if not r.get("ok"):
            raise RuntimeError(f"TX_AUDIO refused: {r.get('error')}")
        return r["job"]

    def data_tx(self, payload, **hdr):
        self.p.send_with_header(DATA_TX, hdr, payload)
        return self.wait_reply("tx")

    def finished(self, job):
        return any(e["event"] in ("tx_done", "tx_dropped") for e in self.events.get(job, []))

    def wait_job(self, job, timeout=120):
        self.wait(lambda: self.finished(job), timeout)
        self.settle(0.3)  # let the TX flag span close
        return self.summary(job)

    def summary(self, job):
        s = {"job": job, "waits": []}
        for e in self.events.get(job, []):
            ev = e["event"]
            if ev == "tx_queued":
                s["src"] = e.get("source")
            elif ev == "tx_waiting":
                s["waits"].append([e["quiet_ms"], e["contention_ms"], e["responder"]])
            elif ev == "tx_started":
                s["start"], s["start_t"] = e["sample_index"], e["rt"]
            elif ev == "tx_done":
                s["done"], s["air"] = e["sample_index"], e["air_ms"]
            elif ev == "tx_dropped":
                s["drop"] = e["reason"]
                s["drop_t"] = e["rt"]
        if "start" in s:
            s["flag"] = self.tx_flag_ms(s["start"])
        return s

    def tx_flag_ms(self, start):
        spans = self.tx_spans + ([(self._tx_on, self.idx)] if self._tx_on is not None else [])
        for a, b in spans:
            if b > start - self.rate // 2:
                return self.ms(b - a)
        return None

    def tones_since(self, since):
        out = []
        for a, b, pk in self.tone.segs:
            if a >= since:
                out.append([self.ms(a - since), self.ms((b if b is not None else self.idx) - a),
                            round(pk, 3), b is None])
        return out

    def heard_count(self, since):
        return sum(1 for a, b, _ in self.tone.segs if a >= since and b is not None)

    def data_since(self, since, tag):
        return [(i, info, d) for i, info, d in self.data if i >= since and d[4:4 + len(tag)] == tag.encode()]

    # ---- the keyboard ----
    def ask(self, question):
        while not self.keys.empty():
            self.keys.get_nowait()
        print(f"\n>>> {question}")
        print(">>> ", end="", flush=True)
        if self.auto:
            self.settle(self.auto_delay)
            print("y (--auto)")
            return "y"
        got = []

        def line():
            try:
                got.append(self.keys.get_nowait())
                return True
            except queue.Empty:
                return False
        self.wait(line, 1e9)
        if got[0] is None:
            raise Quit("stdin closed")
        return got[0].strip()

    # ---- control messages over the air ----
    def mode_capacity(self):
        """Largest packet modem73 can send in its current mode (payload_size
        less the 2-byte length prefix), or None if the control port can't be
        reached."""
        cfg = self.get_config()
        return int(cfg["payload_size"]) - 2 if cfg and "payload_size" in cfg else None

    def get_config(self):
        """The control port's get_config, or None if it can't be reached."""
        try:
            c = socket.create_connection(parse_target(self.control_target, 8073), timeout=3)
        except OSError:
            return None
        try:
            req = json.dumps({"cmd": "get_config"}).encode()
            c.sendall(struct.pack(">I", len(req)) + req)
            buf, end = b"", time.time() + 3
            while time.time() < end:
                c.settimeout(max(0.1, end - time.time()))
                chunk = c.recv(65536)
                if not chunk:
                    break
                buf += chunk
                while len(buf) >= 4 and len(buf) >= 4 + struct.unpack_from(">I", buf)[0]:
                    (ln,) = struct.unpack_from(">I", buf)
                    m, buf = json.loads(buf[4:4 + ln]), buf[4 + ln:]
                    if isinstance(m, dict) and "payload_size" in m:
                        return m
        except (OSError, ValueError):
            pass
        finally:
            c.close()
        return None

    def fit_chunk(self):
        cfg = self.get_config()
        self.frag = cfg.get("fragmentation_enabled") if cfg else None  # None = don't know
        cap = int(cfg["payload_size"]) - 2 if cfg and "payload_size" in cfg else None
        if cap:
            self.chunk = max(24, min(self.chunk_max, cap))
            print(f"control packets up to {self.chunk} bytes (mode carries {cap})")
        else:
            print(f"control port {self.control_target} not reachable: control packets up to "
                  f"{self.chunk} bytes, smaller if modem73 drops them")
        return cap

    def send_ctrl(self, msg, sess, n, wait=True):
        """Send one message, in pieces that fit the mode. With wait, returns
        once they're on air, and if modem73 drops a piece as too big for the
        mode, sends the whole message again in smaller pieces."""
        self._nest += 1
        try:
            return self._send_ctrl(msg, sess, n, wait)
        finally:
            self._nest -= 1

    def _send_ctrl(self, msg, sess, n, wait):
        body = zlib.compress(json.dumps(msg, separators=(",", ":")).encode())
        for attempt in range(5):
            size = max(8, self.chunk - 15)
            parts = [body[i:i + size] for i in range(0, len(body), size)] or [b""]
            jobs, sizes = [], {}
            for i, part in enumerate(parts):
                head = MAGIC_C + self.role.encode() + sess.encode() + struct.pack(">IBB", n, i, len(parts))
                r = self.data_tx(head + part, ref="bench-ctl")
                if r.get("ok"):
                    self.ctl_jobs.add(r["job"])
                    jobs.append(r["job"])
                    sizes[r["job"]] = len(head) + len(part)
                else:
                    print(f"(!) control packet refused: {r.get('error')}")
            if not wait:
                return jobs
            self.wait(lambda: all(self.finished(j) for j in jobs), 180)
            too_big = [sizes[j] for j in jobs if self.summary(j).get("drop") == "error"]
            if not too_big:
                return jobs
            old = self.chunk
            cap = self.mode_capacity()
            self.chunk = max(24, min(cap, max(too_big) - 1) if cap else int(max(too_big) * 0.75))
            print(f"(!) modem73 dropped a {max(too_big)}-byte control packet (too big for the mode?): "
                  f"sending it again in pieces of up to {self.chunk} bytes")
            if self.chunk >= old and attempt:
                break
        return jobs

    # ---- actions: each returns (result, post); post runs after the result is sent ----
    def act(self, name, x):
        try:
            return getattr(self, "a_" + name)(**x)
        except (Skip, Quit, KeyboardInterrupt):
            raise
        except Exception as e:  # report it to the other side instead of dying
            return {"err": f"{type(e).__name__}: {e}"}, None

    def a_hello(self, **_):
        return {"rate": self.rate, "v": self.hello.get("port_version"), "frag": self.frag,
                "os": platform.system(), "idx": self.idx}, None

    def a_bye(self, **_):
        return {}, None

    def a_ask(self, q):
        return {"a": self.ask(q)}, None

    def a_mark(self):
        self.peak = 0.0
        return {"idx": self.idx}, None

    def a_tones(self, since):
        return {"segs": self.tones_since(since)}, None

    def a_collect(self):
        return {"r": self.post_result}, None

    def _tone_tx(self, sec, ref, answer=False):
        clip = tone(self.rate, TONE_HZ, sec, self.level)
        return self.tx_audio(clip, ref=ref, label=f"bench {ref}", answer=answer)

    def a_tone(self, sec, ref="tone"):
        def post():
            s = self.wait_job(self._tone_tx(sec, ref), sec + 120)
            s["clip"] = round(sec * 1000)
            print(f"  [{self.role}] sent {sec:g} s tone: on air {s.get('air')} ms")
            return s
        return {}, post

    def a_bell(self, chars):
        def post():
            clip = bell103.modulate(bell_text(chars).encode(), self.rate, "originate", self.level)
            job = self.tx_audio(clip, ref="bell", label="bench Bell 103")
            print(f"  [{self.role}] sending {len(clip) / self.rate:.1f} s of Bell 103")
            s = self.wait_job(job, 180)
            s["clip"] = self.ms(len(clip))
            return s
        return {}, post

    def a_data_send(self, count, size, tag):
        def post():
            jobs = []
            for i in range(count):
                body = MAGIC_D + f"{tag} {i} ".encode()
                body += b"." * max(0, size - len(body))
                r = self.data_tx(body, ref="bench-data")
                if r.get("ok"):
                    jobs.append(r["job"])
            self.wait(lambda: all(self.finished(j) for j in jobs), 60 * count)
            out = [self.summary(j) for j in jobs]
            print(f"  [{self.role}] sent {len(jobs)} data packets")
            return {"n": len(jobs), "air": [s.get("air") for s in out],
                    "drop": [s.get("drop") for s in out if s.get("drop")]}
        return {}, post

    def a_big(self, size, tag):
        def post():
            body = MAGIC_D + f"{tag} big ".encode()
            body += bytes((i * 7) & 0xFF for i in range(size - len(body)))
            r = self.data_tx(body, ref="bench-big")
            if not r.get("ok"):
                return {"err": r.get("error")}
            print(f"  [{self.role}] sending a {size}-byte packet")
            s = self.wait_job(r["job"], 600)
            s["crc"] = zlib.crc32(body)
            return s
        return {}, post

    def a_data_rx(self, since, tag):
        out = []
        for i, info, d in self.data_since(since, tag):
            out.append([info.get("snr"), info.get("ber_pct"), info.get("mode"), len(d),
                        bool(info.get("reassembled")), zlib.crc32(d)])
        return {"pk": out}, None

    def a_answer(self, answer, timeout):
        since = self.idx  # listening starts now, even if post() runs a little later

        def post():
            if not self.wait(lambda: self.heard_count(since) > 0, timeout):
                return {"err": "no prompt tone heard"}
            end = next(b for a, b, _ in self.tone.segs if a >= since and b is not None)
            s = self.wait_job(self._tone_tx(0.5, "reply", answer=answer), 120)
            s["prompt_end"] = end
            print(f"  [{self.role}] heard the prompt, replied (answer={answer})")
            return s
        return {}, post

    def a_lease(self, lease, chars, after, timeout):
        since = self.idx  # listening starts now, even if post() runs a little later
        self.bell_on, self.bell.lease = True, lease
        leases0 = self.bell.leases

        def post():
            try:
                if not self.wait(lambda: any(sg[0] >= since for sg in self.bell_segs), timeout):
                    return {"err": "no Bell heard"}
                seg = next(sg for sg in self.bell_segs if sg[0] >= since)
                print(f"  [{self.role}] Bell heard, leases {'on' if lease else 'off'}; "
                      f"queueing a tone in {after:g} s")
                self.settle(after)
                s = self.wait_job(self._tone_tx(1.0, "lease"), 120)
                self.wait(lambda: seg[1] is not None, 30)
                got = seg[2]
                want = bell_text(chars)
                s.update(lock=seg[0], end=seg[1], cut=seg[3], leases=self.bell.leases - leases0,
                         chars=len(got), match=round(difflib.SequenceMatcher(None, want, got).ratio(), 3))
                return s
            finally:
                self.bell_on, self.bell.lease = False, False
        return {}, post

    def a_stop(self, sec, after):
        def post():
            job = self._tone_tx(sec, "stop")
            if not self.wait(lambda: any(e["event"] == "tx_started" for e in self.events.get(job, [])), 120):
                return {"err": "the tone never started"}
            t0 = next(e["rt"] for e in self.events[job] if e["event"] == "tx_started")
            self.wait(lambda: time.time() >= t0 + after, after + 1)
            t_stop, stop_idx = time.time(), self.idx
            r = self.command({"cmd": "tx_stop"})
            print(f"  [{self.role}] tx_stop sent {time.time() - t0:.1f} s after PTT on")
            s = self.wait_job(job, 10)
            spans = [sp for sp in self.tx_spans if sp[1] > s.get("start", 0)]
            s.update(cut=r.get("cut"), dropped=r.get("dropped"), after=round((t_stop - t0) * 1000),
                     ev_ms=round((s["drop_t"] - t_stop) * 1000) if "drop_t" in s else None,
                     flag_off=self.ms(spans[0][1] - stop_idx) if spans else None)
            s2 = self.wait_job(self._tone_tx(1.0, "after-stop"), 120)
            s["next"] = {"air": s2.get("air"), "drop": s2.get("drop")}
            return s
        return {}, post

    def a_cancel(self):
        def post():
            # its reply is dropped like the Bell receiver's (see _msg), so don't wait for one
            self.p.send(MSG, b'{"cmd": "channel_busy", "ms": 2000, "ref": "bench"}')
            job = self._tone_tx(1.0, "cancel")
            self.settle(0.5)
            r = self.command({"cmd": "tx_cancel", "job": job})
            s = self.wait_job(job, 10)
            return {"ok": r.get("ok"), "err": r.get("error"), "drop": s.get("drop"),
                    "started": "start" in s}
        return {}, post

    def a_kiss(self, tag):
        def post():
            try:
                k = socket.create_connection(parse_target(self.kiss_target, 8001), timeout=3)
            except OSError as e:
                return {"err": f"no KISS port at {self.kiss_target}: {e}"}
            n0 = len(self.kiss_jobs)
            body = MAGIC_D + f"{tag} kiss".encode()
            esc = body.replace(b"\xdb", b"\xdb\xdd").replace(b"\xc0", b"\xdb\xdc")
            k.sendall(b"\xc0\x00" + esc + b"\xc0")
            try:
                if not self.wait(lambda: len(self.kiss_jobs) > n0, 10):
                    return {"err": "no job appeared for the KISS frame"}
                s = self.wait_job(self.kiss_jobs[n0], 120)
                print(f"  [{self.role}] KISS frame sent as job {s['job']}")
                return s
            finally:
                k.close()
        return {}, post

    def a_soak(self, minutes, tag):
        def post():
            since, g0, b0, l0 = self.idx, self.gaps, self.breaks, self.bell.leases
            n0 = len(self.bell_segs)
            self.bell_on, self.bell.lease = True, True
            self.peak = 0.0
            end = time.time() + minutes * 60
            nxt = time.time() + random.uniform(5, 25)
            jobs, sent = [], 0
            print(f"  [{self.role}] soak: listening {minutes:g} min, sending some traffic")
            try:
                while time.time() < end:
                    self.pump(0.2)
                    if time.time() >= nxt and time.time() < end - 20:
                        if sent % 2:
                            jobs.append(self._tone_tx(1.0, "soak"))
                        else:
                            r = self.data_tx(MAGIC_D + f"{tag} soak {sent}".encode(), ref="bench-soak")
                            if r.get("ok"):
                                jobs.append(r["job"])
                        sent += 1
                        nxt = time.time() + random.uniform(20, 40)
                self.wait(lambda: all(self.finished(j) for j in jobs), 60)
            finally:
                self.bell_on, self.bell.lease = False, False
            segs = self.bell_segs[n0:]
            return {"bell": len(segs), "bell_ms": [self.ms((sg[1] or self.idx) - sg[0]) for sg in segs],
                    "leases": self.bell.leases - l0, "gaps": self.gaps - g0, "breaks": self.breaks - b0,
                    "sent": sent, "tones": self.heard_count(since),
                    "data": len(self.data_since(since, tag)), "peak": round(self.peak, 3)}
        return {}, post


# ---- -r: do what the other station asks --------------------------------------

class Follower:
    """Does what S asks. A message can be lost either way, so S sends again
    when it hears nothing. Here, a repeat of something already answered gets
    the same answer again, and a repeat of something still in hand (the
    operator hasn't answered yet, or a test is still running) gets "busy",
    so S knows to keep waiting. Both go out at once, from inside pump(),
    whatever this station is in the middle of."""

    def __init__(self, st):
        self.st = st
        self.sess, self.done_n, self.done = None, -1, None
        self.queue, self.working, self.urgent = [], None, []
        for m in st.ctrl:  # anything heard before the operator said go
            self.hook(m)
        st.ctrl.clear()
        st.on_ctrl, st.after_pump = self.hook, self.flush

    def hook(self, m):
        if m.get("t") != "do":
            return True
        if m.get("a") == "hello" and m.get("s") != self.sess:
            self.sess, self.done_n, self.done, self.queue = m["s"], -1, None, []
            print(f"run {self.sess} started by the other station")
        if m.get("s") != self.sess:
            return True
        n = m["n"]
        if n == self.done_n:
            self.urgent.append(self.done)  # it missed our answer
        elif n < self.done_n:
            pass
        elif (self.working and self.working["n"] == n) or any(q["n"] == n for q in self.queue):
            self.urgent.append({"t": "busy", "s": self.sess, "n": n})
        else:
            self.queue.append(m)
        return True

    def flush(self):
        while self.urgent:
            msg = self.urgent.pop(0)
            if msg["t"] == "busy":
                print(f"  (the other station asked again; telling it we're still on it)")
            self.st.send_ctrl(msg, self.sess, msg["n"], wait=False)

    def run(self):
        st = self.st
        print("waiting for the other station's bench.py -s ... (Ctrl-C to quit)")
        while True:
            st.pump()
            while self.queue:
                m = self.queue.pop(0)
                self.working = m
                try:
                    self.handle(m)
                finally:
                    self.working = None
                if m["a"] == "bye":
                    st.settle(5)  # let the answer go out
                    print("the other station finished the run")
                    return

    def handle(self, m):
        st, n = self.st, m["n"]
        if m["a"] != "collect":
            st.post_result = None  # never hand back an older test's result
        x = dict(m.get("x", {}))
        notify = x.pop("_notify", True)
        res, post = st.act(m["a"], x)
        st.log({"do": m["a"], "x": m.get("x"), "res": res})
        self.done_n, self.done = n, {"t": "res", "s": self.sess, "n": n, "d": res}
        jobs = st.send_ctrl(self.done, self.sess, n)
        if post:
            # the test's own TX mustn't ride in the same burst as our answer
            st.wait(lambda: all(st.finished(j) for j in jobs), 120)
            try:
                st.post_result = post()
            except (Skip, Quit, KeyboardInterrupt):
                raise
            except Exception as e:
                st.post_result = {"err": f"{type(e).__name__}: {e}"}
            st.log({"post": m["a"], "r": st.post_result})
            # tell S straight away, so it needn't wait to see the end or ask
            # ("collect" still works if this is lost)
            if notify:
                st.send_ctrl({"t": "done", "s": self.sess, "n": n, "d": st.post_result}, self.sess, n)


# ---- -s: run the tests --------------------------------------------------------

class Leader:
    def __init__(self, st, a):
        self.st, self.a = st, a
        self.sess = "%04x" % random.getrandbits(16)
        self.n = 0
        self.post = None
        self.results = []
        self.tui_checked = set()
        self.tag_n = 0
        self.remote_n, self.remote_notify = None, True

    def tag(self, name):
        self.tag_n += 1
        return f"{self.sess}{name[:2]}{self.tag_n}"

    def await_reply(self, n, timeout):
        """The other station's answer ('res') or 'busy' for message n, or None."""
        st, got = self.st, []

        def find():
            for i, m in enumerate(st.ctrl):
                if m.get("s") == self.sess and m.get("n") == n and m.get("t") in ("res", "busy"):
                    got.append(st.ctrl.pop(i))
                    return True
            return False
        return got[0] if st.wait(find, timeout) else None

    def call(self, action, x, timeout=30, tries=4):
        """Send a request and wait for its answer, sending it again after
        `timeout` s of silence. 'busy' from the other side (it has the
        request and is still on it) means keep waiting, asking again every
        BUSY_POLL_S. After `tries` silences in a row, ask the operator."""
        st = self.st
        self.n += 1
        n = self.n
        msg = {"t": "do", "s": self.sess, "n": n, "a": action, "x": x}
        misses, told = 0, False
        while True:
            st.send_ctrl(msg, self.sess, n)  # returns once it's on air
            r = self.await_reply(n, timeout)
            while r is not None and r["t"] == "busy":
                if not told:
                    print(f"  the other station has '{action}' and is still on it; waiting")
                    told = True
                misses = 0
                r = self.await_reply(n, BUSY_POLL_S)
            if r is not None:
                return r["d"]
            misses += 1
            if misses < tries:
                print(f"  no answer over the air to '{action}' ({misses}/{tries}), sending again")
                continue
            ans = st.ask(f"No answer from the other station to '{action}'. [r]etry, [s]kip this test, [q]uit?")
            if ans.lower().startswith("s"):
                raise Skip(f"no answer to {action}")
            if ans.lower().startswith("q"):
                raise Quit()
            misses = 0

    def on(self, who, action, notify=True, **x):
        """Run an action at S (here) or R (over the air). Its post part, if
        any, runs at R straight away and at S on finish("S"). notify=False:
        R mustn't send "done" when it finishes (S is measuring something
        that a packet from R would get in the way of); S asks instead."""
        if who == "S":
            res, post = self.st.act(action, x)
            if post:
                self.post = post
        else:
            res = self.call(action, dict(x, _notify=notify) if action in POST_ACTIONS else x)
            if action in POST_ACTIONS:
                self.remote_n = self.n  # its "done" message will carry this n
                self.remote_notify = notify
        if "err" in res:
            raise RuntimeError(f"'{action}' at {who}: {res['err']}")
        return res

    def done_msg(self):
        for m in self.st.ctrl:
            if m.get("t") == "done" and m.get("s") == self.sess and m.get("n") == self.remote_n:
                return m
        return None

    def wait_remote(self, cond, timeout):
        """Wait until we see the other station's part happen (cond), or it
        says it's done, or timeout."""
        self.st.wait(lambda: cond() or self.done_msg() is not None, timeout)

    def finish(self, who, timeout=60):
        if who == "S":
            post, self.post = self.post, None
            return post() if post else {}
        if self.done_msg() is None and self.remote_notify:
            self.st.wait(lambda: self.done_msg() is not None, 15)  # it usually follows straight on
        m = self.done_msg()
        if m is not None:
            self.st.ctrl.remove(m)
            return m.get("d") or {}
        return self.call("collect", {}, timeout).get("r") or {}

    def ask_at(self, who, q):
        if who == "S":
            return self.st.ask(q)
        print(f"  (waiting for the operator at the other station: {q.splitlines()[0]})")
        return self.call("ask", {"q": q})["a"]  # "busy" keeps it waiting for the operator

    def record(self, test, d, verdict, text, data=None):
        print(f"{verdict:4}  {test} {d}: {text}")
        self.results.append({"test": test, "dir": d, "verdict": verdict, "text": text})
        self.st.log({"test": test, "dir": d, "verdict": verdict, "text": text, "data": data})

    def ms_at(self, who, n):
        return round(n * 1000 / (self.st.rate if who == "S" else self.r_rate))

    # ---- the tests ----
    def t_timing(self, X, Y, d):
        m = self.on(Y, "mark")
        self.on(X, "tone", sec=2.0, ref="timing")
        if X == "R":
            self.wait_remote(lambda: self.st.heard_count(m["idx"]) > 0, 120)
        sx = self.finish(X, timeout=120)
        self.st.settle(2)
        segs = self.on(Y, "tones", since=m["idx"])["segs"]
        if "err" in sx or "air" not in sx:
            return self.record("timing", d, "FAIL", f"the tone didn't go out: {sx}", sx)
        q, c = (sx["waits"][0][:2] if sx["waits"] else (0, 0))
        line = (f"on air {sx['air']} ms for a {sx['clip']} ms clip ({sx['air'] - sx['clip']} ms of lead tone, "
                f"PTT lead/tail), CSMA drew {q}+{c} ms, TX flag {sx.get('flag')} ms")
        if not segs:
            return self.record("timing", d, "FAIL", "the other side heard no tone; " + line, [sx, segs])
        heard = max(segs, key=lambda s: s[1])
        diff = heard[1] - sx["clip"]
        v = "PASS" if abs(diff) <= 120 and heard[2] < 0.99 else "FAIL"
        lvl = " CLIPPING" if heard[2] >= 0.99 else (" (very low)" if heard[2] < 0.02 else "")
        self.record("timing", d, v, f"heard {heard[1]} ms ({diff:+d} ms), peak {heard[2]}{lvl}; " + line,
                    [sx, segs])
        if X not in self.tui_checked:
            self.tui_checked.add(X)
            ans = self.ask_at(X, "TUI check on THIS station (skip with 's' if no TUI):\n"
                                 "    RECENT shows 'TX  2.0s' for the test tone, and CONFIG > NETWORK\n"
                                 "    shows AUDIO PORT on with its port? [y/n/s, or a note]")
            v = "PASS" if ans.lower().startswith("y") else "INFO" if ans.lower().startswith("s") else "FAIL"
            self.record("tui", "at " + ("S" if X == "S" else "R"), v, f"operator: {ans!r}")

    def t_data(self, X, Y, d):
        tag = self.tag("data")
        m = self.on(Y, "mark")
        self.on(X, "data_send", count=5, size=48, tag=tag)
        if X == "R":
            self.wait_remote(lambda: len(self.st.data_since(m["idx"], tag)) >= 5, 300)
        sx = self.finish(X, timeout=300)
        self.st.settle(3)
        pk = self.on(Y, "data_rx", since=m["idx"], tag=tag)["pk"]
        info = ", ".join(f"{round(p[0] or 0, 1)} dB/{p[1]}%" for p in pk)
        mode = pk[0][2] if pk else "?"
        v = "PASS" if len(pk) >= 5 else "FAIL"
        self.record("data", d, v, f"{len(pk)}/5 received in {mode}: SNR/BER {info}; "
                                  f"on air {sx.get('air')} ms; dropped {sx.get('drop')}", [sx, pk])
        frag = {"S": self.st.frag, "R": self.r_frag}
        off = [w for w in ("S", "R") if frag[w] is False]
        if off:  # both ends need it: skip without sending 3000 bytes for nothing
            return self.record("frag", d, "INFO", "skipped: fragmentation is off at "
                                                  + " and ".join(off) + " (modem73 --frag on both)")
        tag = self.tag("big")
        m = self.on(Y, "mark")
        self.on(X, "big", size=3000, tag=tag)
        if X == "R":
            self.wait_remote(lambda: len(self.st.data_since(m["idx"], tag)) >= 1, 600)
        bx = self.finish(X, timeout=600)
        if bx.get("err") or bx.get("drop") == "error":
            return self.record("frag", d, "INFO", f"skipped: the sender refused 3000 bytes "
                                                  f"({bx.get('err') or 'error'}) - fragmentation off?", bx)
        self.st.settle(3)
        pk = self.on(Y, "data_rx", since=m["idx"], tag=tag)["pk"]
        whole = [p for p in pk if p[3] == 3000 and p[5] == bx.get("crc")]
        v = "PASS" if whole and not bx.get("drop") else "FAIL"
        self.record("frag", d, v, f"3000 bytes as job {bx.get('job')}: {len(bx.get('waits', []))} CSMA waits, "
                                  f"air {bx.get('air')} ms; received whole: {bool(whole)} "
                                  f"({len(pk)} piece(s) seen)", [bx, pk])

    def t_answer(self, X, Y, d):
        gaps = {}
        for flag in (True, False):
            self.on(Y, "answer", answer=flag, timeout=90)
            m = self.st.idx
            self.on(X, "tone", notify=(Y != "S"), sec=1.0, ref="prompt")  # S replies to it
            if Y == "S":
                ry = self.finish("S")
                self.finish("R", timeout=60)
            else:
                self.finish("S")
                self.wait_remote(lambda: self.st.heard_count(m) >= 1, 120)
                ry = self.finish("R", timeout=90)
            if ry.get("err") or "start" not in ry:
                self.record("answer", d, "FAIL", f"answer={flag}: {ry.get('err') or ry}", ry)
                continue
            gap = self.ms_at(Y, ry["start"] - ry["prompt_end"])
            gaps[flag] = gap
            w = ry["waits"][0] if ry["waits"] else [None, None, None]
            v = "INFO" if not flag else ("PASS" if w[2] else "FAIL")
            self.record("answer", d, v, f"answer={flag}: keyed up {gap} ms after the prompt ended "
                                        f"(quiet {w[0]} + random {w[1]} ms, responder {w[2]})", ry)
        if len(gaps) == 2:
            faster = gaps[False] - gaps[True]
            self.record("answer", d, "INFO",
                        f"answer=true was {abs(faster)} ms {'faster' if faster > 0 else 'slower'} "
                        f"(one random draw each, so this varies; the quiet times are what differ)")

    def t_lease(self, X, Y, d):
        chars = 360
        for lease in (True, False):
            self.on(Y, "lease", lease=lease, chars=chars, after=2.0, timeout=120)
            m = self.st.idx
            self.on(X, "bell", notify=(Y != "S"), chars=chars)  # S keys up after it
            if Y == "S":
                ry = self.finish("S")
                bx = self.finish("R", timeout=120)
            else:
                bx = self.finish("S")
                self.wait_remote(lambda: self.st.heard_count(m) >= 1, 25)
                ry = self.finish("R", timeout=120)
            if ry.get("err") or "start" not in ry or "clip" not in bx:
                self.record("lease", d, "FAIL", f"leases {'on' if lease else 'off'}: {ry.get('err') or ry}",
                            [ry, bx])
                continue
            rate = self.st.rate if Y == "S" else self.r_rate
            # Bell end on Y's clock: where it heard the carrier stop, or (if Y keyed
            # over it) from the lock plus the rest of the clip (lock is ~50 ms in)
            end = ry["end"] if not ry.get("cut") else ry["lock"] + (bx["clip"] - 50) * rate // 1000
            margin = round((ry["start"] - end) * 1000 / rate)
            how = (f"tone keyed up {margin} ms after the Bell ended" if margin >= 0
                   else f"tone keyed up {-margin} ms BEFORE the Bell ended (over it)")
            text = f"{ry['leases']} leases, decoded {ry['match'] * 100:.0f}% of the text; {how}"
            if lease:
                self.record("lease", d, "PASS" if margin >= -100 else "FAIL", "leases on: " + text, [ry, bx])
            else:
                self.record("lease", d, "INFO", "leases off: " + text +
                            (" - modem73's own CSMA held it off" if margin >= -100 else ""), [ry, bx])

    def t_stop(self, X, Y, d):
        self.ask_at(X, "Watch THIS station's radio (TX light / PTT). Press Enter to start:\n"
                       "    a 10 s tone gets stopped about 4 s after PTT on, then a 1 s tone follows.")
        m = self.on(Y, "mark")
        self.on(X, "stop", sec=10.0, after=4.0)
        if X == "R":
            self.wait_remote(lambda: self.st.heard_count(m["idx"]) >= 2, 120)
        sx = self.finish(X, timeout=120)
        self.st.settle(3)
        segs = self.on(Y, "tones", since=m["idx"])["segs"]
        obs = self.ask_at(X, "Did the radio unkey straight away when stopped (about 4 s in),\n"
                             "    then key again for a short tone? [y/n, or a note]")
        if sx.get("err"):
            return self.record("stop", d, "FAIL", sx["err"], sx)
        first = segs[0][1] if segs else None
        nxt = segs[1][1] if len(segs) > 1 else None
        ok = (sx.get("cut") and sx.get("drop") == "stopped" and first is not None and first < 6000
              and nxt is not None and abs(nxt - 1000) < 150 and obs.lower().startswith("y"))
        self.record("stop", d, "PASS" if ok else "FAIL",
                    f"stopped {sx.get('after')} ms after PTT on; tone heard {first} ms; tx_dropped "
                    f"'{sx.get('drop')}' {sx.get('ev_ms')} ms after the stop; TX flag off "
                    f"{sx.get('flag_off')} ms after it; next tone heard {nxt} ms; operator: {obs!r}",
                    [sx, segs])
        m = self.on(Y, "mark")
        self.on(X, "cancel")
        cx = self.finish(X, timeout=60)
        self.st.settle(5)
        segs = self.on(Y, "tones", since=m["idx"])["segs"]
        ok = cx.get("ok") and cx.get("drop") == "cancelled" and not cx.get("started") and not segs
        self.record("cancel", d, "PASS" if ok else "FAIL",
                    f"tx_cancel during a lease: {cx.get('drop') or cx.get('err')}, "
                    f"{'started anyway' if cx.get('started') else 'never keyed'}, "
                    f"other side heard {len(segs)} tone(s)", [cx, segs])

    def t_kiss(self, X, Y, d):
        tag = self.tag("kiss")
        m = self.on(Y, "mark")
        self.on(X, "kiss", tag=tag)
        if X == "R":
            self.wait_remote(lambda: len(self.st.data_since(m["idx"], tag)) >= 1, 120)
        kx = self.finish(X, timeout=120)
        if kx.get("err"):
            return self.record("kiss", d, "INFO", f"skipped: {kx['err']}", kx)
        self.st.settle(3)
        pk = self.on(Y, "data_rx", since=m["idx"], tag=tag)["pk"]
        ok = kx.get("src") == "kiss" and "air" in kx and pk
        self.record("kiss", d, "PASS" if ok else "FAIL",
                    f"job {kx.get('job')} source '{kx.get('src')}', on air {kx.get('air')} ms; "
                    f"received: {bool(pk)}", [kx, pk])

    def t_soak(self, _X, _Y, d):
        tag = self.tag("soak")
        self.on("R", "soak", minutes=self.a.soak, tag=tag)
        self.on("S", "soak", minutes=self.a.soak, tag=tag)
        res = {"S": self.finish("S")}
        res["R"] = self.finish("R", timeout=120)
        for who in ("S", "R"):
            r = res[who]
            if r.get("err"):
                self.record("soak", f"at {who}", "FAIL", r["err"], r)
                continue
            ok = r["bell"] == 0 and r["breaks"] == 0 and r["gaps"] == 0
            self.record("soak", f"at {who}", "PASS" if ok else "FAIL",
                        f"{r['bell']} false Bell lock(s) {r['bell_ms']}, {r['leases']} leases, "
                        f"{r['gaps']} gap flag(s), {r['breaks']} sample_index break(s); sent {r['sent']}, "
                        f"heard {r['tones']} tone(s) and {r['data']} packet(s) from the other side; "
                        f"peak {r['peak']}", r)

    def run(self):
        st, a = self.st, self.a
        print(f"run {self.sess}: calling the other station (bench.py -r) ...")
        info = None
        while info is None:
            try:
                info = self.call("hello", {}, timeout=20, tries=1000)
            except Skip:
                continue
        self.r_rate = info.get("rate") or 48000
        self.r_frag = info.get("frag")
        print(f"the other station answered: {info.get('os')}, audio port v{info.get('v')}, "
              f"{info.get('rate')} Hz; link {round(st.link.get('snr') or 0, 1)} dB in {st.link.get('mode')}")
        dirs = [("S", "R"), ("R", "S")][:1 if a.one_way else 2]
        for test in a.tests:
            for X, Y in (dirs if test != "soak" else [("S", "R")]):
                d = "" if test == "soak" else f"{'S->R' if X == 'S' else 'R->S'}"
                print(f"\n== {test} {d} ==")
                try:
                    getattr(self, "t_" + test)(X, Y, d)
                except Skip as e:
                    self.record(test, d, "SKIP", str(e))
                except (Quit, KeyboardInterrupt, ConnectionError):
                    raise
                except Exception as e:  # one broken test doesn't end the run
                    self.post = None
                    self.record(test, d, "FAIL", f"{type(e).__name__}: {e}")
        try:
            self.call("bye", {}, timeout=20, tries=2)
        except Skip:
            pass
        print("\n==== summary ====")
        for r in self.results:
            print(f"{r['verdict']:4}  {r['test']:7} {r['dir']:6} {r['text']}")
        bad = [r for r in self.results if r["verdict"] == "FAIL"]
        print(f"\n{len(self.results)} results, {len(bad)} FAIL. Log: {st.log_f.name}")
        return 1 if bad else 0


def main():
    ap = argparse.ArgumentParser(description="On-air bench test for modem73's audio port")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("-s", action="store_true", help="lead the run (start -r on the other station first)")
    g.add_argument("-r", action="store_true", help="follow the other station's run")
    ap.add_argument("--port", default="127.0.0.1:8074", help="this station's audio port")
    ap.add_argument("--kiss", default="127.0.0.1:8001", help="this station's KISS port (kiss test)")
    ap.add_argument("--control", default="127.0.0.1:8073",
                    help="this station's control port (to size control packets for the mode)")
    ap.add_argument("--level", type=float, default=0.5, help="test tone and Bell level, 0..1")
    ap.add_argument("--soak", type=float, default=3.0, help="soak test length, minutes")
    ap.add_argument("--chunk", type=int, default=200, help="largest control packet, bytes (fitted to the mode)")
    ap.add_argument("--only", help=f"comma-separated tests to run: {','.join(TESTS)}")
    ap.add_argument("--one-way", action="store_true", help="only S->R, not R->S as well")
    ap.add_argument("--auto", action="store_true", help="answer every prompt 'y' (testing without radios)")
    ap.add_argument("--auto-delay", type=float, default=1.0, help="with --auto: seconds before each answer")
    a = ap.parse_args()
    a.tests = [t for t in TESTS if not a.only or t in a.only.split(",")]
    role = "S" if a.s else "R"
    try:
        st = Station(a, role)
    except OSError as e:
        print(f"can't reach the audio port at {a.port}: {e}")
        return 1
    print(f"bench.py -{role.lower()}: audio port {a.port}, {st.rate} Hz, log {st.log_f.name}")
    try:
        st.ask("This keys the radio, repeatedly. Is it on a frequency you may transmit on,\n"
               "    with nothing else using this modem73? Press Enter to go on (Ctrl-C to quit).")
        if role == "R":
            Follower(st).run()
            return 0
        return Leader(st, a).run()
    except ConnectionError as e:
        print(f"\n{e}")
        return 1
    except (KeyboardInterrupt, Quit):
        print("\nstopping: tx_stop sent so nothing is left keyed")
        try:
            st.command({"cmd": "tx_stop"}, timeout=3)
        except Exception:
            pass
        return 130


if __name__ == "__main__":
    sys.exit(main())
