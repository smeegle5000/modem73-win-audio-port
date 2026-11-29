#!/usr/bin/env python3
"""Test client for the modem73-audio-port audio port (stdlib only).

    port_client.py [--host H] [--port P] [test ...]

With no test names, runs them all. Run against a modem73 that is NOT on a
real radio: use run_tests.sh, which starts one on spare ports with
`--ptt none` and fake_audio.py as its sound card.
"""
import argparse
import array
import json
import os
import socket
import struct
import sys
import time

T_RX_AUDIO, T_TX_AUDIO, T_DATA_TX, T_DATA_RX, T_MSG = 1, 2, 3, 4, 5
F_BLANK, F_BUSY, F_GAP = 1, 2, 4


class Client:
    def __init__(self, host, port, rcvbuf=None):
        self.s = socket.socket()
        if rcvbuf:
            self.s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
        self.s.settimeout(10)
        self.s.connect((host, port))
        self.buf = b""
        self.msgs = []  # MSG objects read while waiting for something else

    def send(self, mtype, payload=b""):
        body = bytes([mtype]) + payload
        self.s.sendall(struct.pack(">I", len(body)) + body)

    def cmd(self, obj):
        self.send(T_MSG, json.dumps(obj).encode())

    def send_with_header(self, mtype, header, data):
        h = json.dumps(header).encode()
        self.send(mtype, struct.pack("<I", len(h)) + h + data)

    def _fill(self, n):
        while len(self.buf) < n:
            chunk = self.s.recv(1 << 20)
            if not chunk:
                raise ConnectionError("closed")
            self.buf += chunk

    def read(self):
        # consume nothing until the whole message is here, so a timeout
        # part-way leaves the buffer intact
        self._fill(4)
        (length,) = struct.unpack_from(">I", self.buf)
        self._fill(4 + length)
        body, self.buf = self.buf[4:4 + length], self.buf[4 + length:]
        return body[0], body[1:]

    def read_msg(self, pred, timeout=10):
        """Next MSG object matching pred (earlier MSGs are kept in self.msgs)."""
        for i, m in enumerate(self.msgs):
            if pred(m):
                return self.msgs.pop(i)
        end = time.time() + timeout
        saved = self.s.gettimeout()
        try:
            while time.time() < end:
                self.s.settimeout(max(0.01, end - time.time()))
                try:
                    t, p = self.read()
                except socket.timeout:
                    break
                if t == T_MSG:
                    m = json.loads(p)
                    if pred(m):
                        return m
                    self.msgs.append(m)
        finally:
            self.s.settimeout(saved)
        raise TimeoutError("no matching message")

    def reply(self, name, timeout=10):
        return self.read_msg(lambda m: m.get("reply") in (name, "error"), timeout)


def rx_audio(payload):
    flags = payload[0]
    (index,) = struct.unpack_from("<Q", payload, 4)
    samples = array.array("f")
    samples.frombytes(payload[12:])
    return flags, index, samples


def check(cond, what):
    if not cond:
        raise AssertionError(what)


# ---- tests ---------------------------------------------------------------

def test_hello(a):
    c = Client(*a)
    c.cmd({"cmd": "hello", "id": 7})
    r = c.reply("hello")
    check(r.get("ok") is True and r.get("id") == 7, f"hello reply {r}")
    check(r["sample_rate"] == 48000, "sample_rate")
    check("rx_audio" in r["features"], "features")
    return f"port_version {r['port_version']}, features {r['features']}"


def test_errors(a):
    c = Client(*a)
    c.send(T_MSG, b"{not json")
    r = c.reply("error")
    check(r["error"] == "bad json", f"bad json -> {r}")
    c.cmd({"cmd": "nope", "id": "x"})
    r = c.reply("error")
    check(r["error"] == "unknown command" and r["id"] == "x", f"unknown -> {r}")
    c.send(0x7F, b"whatever")  # unknown type: skipped, connection stays up
    c.cmd({"cmd": "hello"})
    c.reply("hello")
    return "bad json, unknown command, unknown type all handled"


def test_rx_continuity(a, seconds=2.0):
    c = Client(*a)
    last = None
    total = 0
    end = time.time() + seconds
    while time.time() < end:
        t, p = c.read()
        if t != T_RX_AUDIO:
            continue
        flags, index, s = rx_audio(p)
        check((len(p) - 12) % 4 == 0, "payload not whole float32s")
        if last is not None and not flags & F_GAP:
            check(index == last, f"sample_index jumped {last} -> {index} with no gap flag")
        last = index + len(s)
        total += len(s)
        check(all(-1.0 <= x <= 1.0 for x in s[:64]), "samples out of range")
    rate = total / seconds
    check(40000 < rate < 56000, f"rate {rate:.0f}/s")
    return f"{total} samples in {seconds}s (~{rate:.0f}/s), index continuous"


def test_subscribe(a):
    c = Client(*a)
    c.cmd({"cmd": "subscribe", "rx_audio": False})
    c.reply("subscribe")  # audio before the reply is fine; none may follow it
    c.s.settimeout(1.0)
    try:
        t, _ = c.read()
        check(t != T_RX_AUDIO, "RX audio after subscribe off")
    except socket.timeout:
        pass
    c.s.settimeout(10)
    c.cmd({"cmd": "subscribe", "rx_audio": True})
    while True:
        t, p = c.read()
        if t == T_RX_AUDIO:
            check(rx_audio(p)[0] & F_GAP, "first chunk after resubscribe should be flagged as a gap")
            break
    return "off stops audio, on restarts it with the gap flag"


def test_slow_client_gap(a):
    c = Client(*a, rcvbuf=4096)
    time.sleep(5)  # stop reading; the port must skip ahead, not block
    saw_gap = False
    end = time.time() + 3
    while time.time() < end and not saw_gap:
        t, p = c.read()
        if t == T_RX_AUDIO:
            saw_gap = bool(rx_audio(p)[0] & F_GAP)
    check(saw_gap, "no gap flag after falling behind")
    c2 = Client(*a)  # the port is still serving others
    c2.cmd({"cmd": "hello"})
    c2.reply("hello")
    return "slow client skipped ahead with gap flag; others unaffected"


def tone(seconds, freq=1000.0, amp=0.5, rate=48000):
    import math
    n = int(seconds * rate)
    return array.array("f", (amp * math.sin(2 * math.pi * freq * i / rate) for i in range(n))).tobytes()


def job_events(c, job, until=("tx_done", "tx_dropped"), timeout=30):
    """Events for one job, in order, until one of `until`."""
    seen = []
    while True:
        e = c.read_msg(lambda m: m.get("job") == job and "event" in m, timeout)
        seen.append(e)
        if e["event"] in until:
            return seen


def test_tx_audio(a):
    c = Client(*a)
    c.cmd({"cmd": "subscribe", "rx_audio": False})
    c.reply("subscribe")
    rec = os.environ.get("TX_RECORD")
    rec_before = os.path.getsize(rec) if rec else 0
    c.send_with_header(T_TX_AUDIO, {"ref": "clip1", "label": "test tone"}, tone(1.0))
    r = c.reply("tx")
    check(r["ok"] and r["ref"] == "clip1" and r["job"] > 0, f"reply {r}")
    ev = job_events(c, r["job"])
    names = [e["event"] for e in ev]
    check(names[0] == "tx_queued" and names[-1] == "tx_done", f"events {names}")
    check("tx_started" in names, f"no tx_started in {names}")
    q = ev[0]
    check(q["source"] == "audio" and q["kind"] == "audio" and q["ref"] == "clip1", f"queued {q}")
    check(abs(q["audio_ms"] - 1000) < 1, f"audio_ms {q['audio_ms']}")
    st = next(e for e in ev if e["event"] == "tx_started")
    done = ev[-1]
    check(done["sample_index"] > st["sample_index"], "sample_index did not advance during TX")
    check(1000 <= done["air_ms"] < 3000, f"air_ms {done['air_ms']}")
    out = ""
    if rec:
        time.sleep(0.3)
        played = array.array("h")
        with open(rec, "rb") as f:
            f.seek(rec_before)
            played.frombytes(f.read())
        loud = sum(1 for x in played if abs(x) > 8000)
        check(loud > 20000, f"only {loud} loud samples reached the sound card")
        out = f", {loud} loud samples played"
    return " -> ".join(names) + f", air_ms {done['air_ms']}" + out


def test_tx_audio_errors(a):
    c = Client(*a)
    c.send_with_header(T_TX_AUDIO, {"ref": "odd"}, b"\x00\x00\x00")
    r = c.reply("tx")
    check(not r["ok"] and r["ref"] == "odd", f"odd length -> {r}")
    c.send(T_TX_AUDIO, b"\xff\xff\x00\x00{}")
    r = c.reply("tx")
    check(not r["ok"], f"bad header_len -> {r}")
    c.send_with_header(T_TX_AUDIO, {}, b"")
    r = c.reply("tx")
    check(not r["ok"], f"empty clip -> {r}")
    return "odd length, bad header_len, empty clip rejected"


def test_answer(a):
    c = Client(*a)
    c.send_with_header(T_TX_AUDIO, {"answer": True}, tone(0.2))
    r = c.reply("tx")
    ev = job_events(c, r["job"])
    w = [e for e in ev if e["event"] == "tx_waiting"]
    check(w and w[0]["responder"] is True, f"waiting {w}")
    return f"responder access, quiet {w[0]['quiet_ms']} ms contention {w[0]['contention_ms']} ms"


def test_other_sources(a):
    """KISS and control-port packets are jobs too, with their source."""
    import base64
    c = Client(*a)
    c.cmd({"cmd": "subscribe", "rx_audio": False})
    c.reply("subscribe")
    k = socket.create_connection((a[0], 9701))
    k.sendall(b"\xc0\x00" + b"kiss test frame" + b"\xc0")
    q = c.read_msg(lambda m: m.get("event") == "tx_queued")
    check(q["source"] == "kiss" and q["kind"] == "data", f"kiss queued {q}")
    ev = job_events(c, q["job"])
    check(ev[-1]["event"] == "tx_done", f"kiss job {[e['event'] for e in ev]}")
    ctl = socket.create_connection((a[0], 9773))
    body = json.dumps({"cmd": "tx", "data": base64.b64encode(b"control test").decode()}).encode()
    ctl.sendall(struct.pack(">I", len(body)) + body)
    q = c.read_msg(lambda m: m.get("event") == "tx_queued")
    check(q["source"] == "control", f"control queued {q}")
    ev = job_events(c, q["job"])
    check(ev[-1]["event"] == "tx_done", f"control job {[e['event'] for e in ev]}")
    return "kiss and control packets reported with their source, both done"


def test_fragments(a):
    """Needs modem73 started with --frag (M73_ARGS=--frag run_tests.sh fragments)."""
    import base64
    c = Client(*a)
    c.cmd({"cmd": "subscribe", "rx_audio": False})
    c.reply("subscribe")
    ctl = socket.create_connection((a[0], 9773))
    body = json.dumps({"cmd": "tx", "data": base64.b64encode(os.urandom(3000)).decode()}).encode()
    ctl.sendall(struct.pack(">I", len(body)) + body)
    q = c.read_msg(lambda m: m.get("event") == "tx_queued")
    t0 = time.time()
    ev = job_events(c, q["job"], timeout=120)
    check(ev[-1]["event"] == "tx_done", f"events {[e['event'] for e in ev]}")
    check(not any(m.get("event") == "tx_queued" for m in c.msgs), "fragments became separate jobs")
    starts = sum(e["event"] == "tx_started" for e in ev)
    waits = sum(e["event"] == "tx_waiting" for e in ev)
    check(starts == 1, f"{starts} tx_started")
    return f"3000 bytes = 1 job, {waits} CSMA waits, air_ms {ev[-1]['air_ms']}, {time.time() - t0:.0f}s total"


def data_rx(payload):
    (hl,) = struct.unpack_from("<I", payload, 0)
    return json.loads(payload[4:4 + hl]), payload[4 + hl:]


def test_data_roundtrip(a):
    """DATA_TX out; the fake sound card echoes it back; DATA_RX has it with its info."""
    c = Client(*a)
    c.cmd({"cmd": "subscribe", "rx_audio": False})
    c.reply("subscribe")
    pkt = b"DATA_TX roundtrip " + os.urandom(8).hex().encode()
    c.send_with_header(T_DATA_TX, {"ref": "d1"}, pkt)
    r = c.reply("tx")
    check(r["ok"] and r["ref"] == "d1", f"reply {r}")
    ev = job_events(c, r["job"])
    check(ev[0]["kind"] == "data" and ev[-1]["event"] == "tx_done", f"events {ev}")
    end = time.time() + 20
    while time.time() < end:
        t, p = c.read()
        if t == T_DATA_RX:
            info, data = data_rx(p)
            if data == pkt:
                for k in ("seq", "snr", "mode", "modem", "callsign", "sample_index"):
                    check(k in info, f"DATA_RX info has no {k}: {info}")
                check(info["sample_index"] > ev[-1]["sample_index"], "decoded before it was sent?")
                return f"decoded back: {info['modem']} {info['mode']} SNR {info['snr']:.1f} callsign {info['callsign']!r}"
    raise AssertionError("no DATA_RX with the packet")


def test_data_tx_errors(a):
    c = Client(*a)
    c.send_with_header(T_DATA_TX, {"ref": "e"}, b"")
    r = c.reply("tx")
    check(not r["ok"] and r["ref"] == "e", f"empty -> {r}")
    return "empty packet rejected"


def test_busy_lease(a):
    """TX waits while a client keeps renewing a lease, and goes soon after it stops."""
    c = Client(*a)
    c.cmd({"cmd": "subscribe", "rx_audio": False})
    c.reply("subscribe")
    c.cmd({"cmd": "channel_busy", "ms": 3600000, "ref": "clamp"})
    r = c.reply("channel_busy")
    check(r["ok"] and r["ms"] == 2000 and r["ref"] == "clamp", f"clamp -> {r}")
    time.sleep(2.2)  # let that one run out
    hold = 4.0
    t0 = time.time()
    c.cmd({"cmd": "channel_busy", "ms": 1000})
    c.reply("channel_busy")
    c.send_with_header(T_TX_AUDIO, {"ref": "leased"}, tone(0.2))
    job = c.reply("tx")["job"]
    while time.time() - t0 < hold:
        time.sleep(0.3)
        c.cmd({"cmd": "channel_busy", "ms": 1000})
        c.reply("channel_busy")
        check(not any(m.get("event") == "tx_started" and m.get("job") == job for m in c.msgs),
              f"TX started {time.time() - t0:.1f}s into a held lease")
    last = time.time()
    st = c.read_msg(lambda m: m.get("event") == "tx_started" and m.get("job") == job, 20)
    after = time.time() - last
    check(after >= 0.9, f"TX started {after:.2f}s after the last renewal (lease was 1 s)")
    check(after < 8, f"TX took {after:.1f}s to start after the lease ended")
    job_events(c, job)
    return f"held {hold:.0f}s by renewals; TX started {after:.1f}s after the last renewal"


def control(a, obj):
    """One control-port command (port 9773 in run_tests.sh)."""
    k = socket.create_connection((a[0], 9773), timeout=5)
    body = json.dumps(obj).encode()
    k.sendall(struct.pack(">I", len(body)) + body)
    buf = b""
    while len(buf) < 4 or len(buf) < 4 + struct.unpack(">I", buf[:4])[0]:
        buf += k.recv(65536)
    k.close()
    return json.loads(buf[4:4 + struct.unpack(">I", buf[:4])[0]])


def loud_seconds_since(rec, offset):
    played = array.array("h")
    with open(rec, "rb") as f:
        f.seek(offset)
        played.frombytes(f.read())
    return sum(1 for x in played if abs(x) > 8000) / 48000.0


def test_tx_stop(a):
    """tx_stop cuts a clip on air, drops what's queued, and TX works again after."""
    c = Client(*a)
    c.cmd({"cmd": "subscribe", "rx_audio": False})
    c.reply("subscribe")
    rec = os.environ.get("TX_RECORD")
    time.sleep(1.5)  # let any echo from earlier tests finish
    off = os.path.getsize(rec) if rec else 0
    c.send_with_header(T_TX_AUDIO, {"ref": "long"}, tone(6.0))
    j1 = c.reply("tx")["job"]
    c.send_with_header(T_TX_AUDIO, {"ref": "next"}, tone(1.0))
    j2 = c.reply("tx")["job"]
    c.read_msg(lambda m: m.get("event") == "tx_started" and m.get("job") == j1, 20)
    time.sleep(1.0)
    c.cmd({"cmd": "tx_stop"})
    r = c.reply("tx_stop")
    t_stop = time.time()
    check(r["ok"] and r["cut"] is True and j1 in r["dropped"] and j2 in r["dropped"], f"reply {r}")
    for j in (j1, j2):
        e = c.read_msg(lambda m: m.get("event") == "tx_dropped" and m.get("job") == j)
        check(e["reason"] == "stopped", f"dropped {e}")
    ptt_off_s = None
    while time.time() - t_stop < 3:
        st = control(a, {"cmd": "get_status"})
        if not st.get("ptt_on") and st.get("channel_state") != "tx":
            ptt_off_s = time.time() - t_stop
            break
        time.sleep(0.05)
    check(ptt_off_s is not None, "modem73 still transmitting 3s after tx_stop")
    time.sleep(1.0)
    check(not any(m.get("event") == "tx_started" and m.get("job") == j2 for m in c.msgs), "queued job started")
    out = ""
    if rec:
        loud = loud_seconds_since(rec, off)
        check(loud < 3.0, f"{loud:.1f}s of the 6s clip still played")
        out = f", {loud:.1f}s of a 6s clip went out"
    c.send_with_header(T_TX_AUDIO, {"ref": "after"}, tone(0.3))
    j3 = c.reply("tx")["job"]
    ev = job_events(c, j3)
    check(ev[-1]["event"] == "tx_done", f"after stop: {[e['event'] for e in ev]}")
    return f"cut on air (TX off {ptt_off_s:.2f}s after the reply), queue emptied, TX fine afterwards" + out


def test_tx_stop_in_csma(a):
    """A job waiting in CSMA (held by a lease) is dropped by tx_stop and never keys up."""
    c = Client(*a)
    c.cmd({"cmd": "subscribe", "rx_audio": False})
    c.reply("subscribe")
    c.cmd({"cmd": "channel_busy", "ms": 2000})
    c.reply("channel_busy")
    c.send_with_header(T_TX_AUDIO, {}, tone(0.5))
    j = c.reply("tx")["job"]
    time.sleep(0.5)
    c.cmd({"cmd": "tx_stop"})
    r = c.reply("tx_stop")
    check(j in r["dropped"] and r["cut"] is False, f"reply {r}")
    time.sleep(6)
    check(not any(m.get("event") == "tx_started" and m.get("job") == j for m in c.msgs), "started after stop")
    return "dropped while waiting, never started"


def test_cancel_and_queue(a):
    c = Client(*a)
    c.cmd({"cmd": "subscribe", "rx_audio": False})
    c.reply("subscribe")
    c.send_with_header(T_TX_AUDIO, {"ref": "A"}, tone(3.0))
    ja = c.reply("tx")["job"]
    c.send_with_header(T_TX_AUDIO, {"ref": "B"}, tone(1.0))
    jb = c.reply("tx")["job"]
    c.read_msg(lambda m: m.get("event") == "tx_started" and m.get("job") == ja, 20)
    c.cmd({"cmd": "queue"})
    q = c.reply("queue")
    check([x["job"] for x in q["jobs"]] == [jb] and q["jobs"][0]["ref"] == "B", f"queue {q}")
    c.cmd({"cmd": "tx_cancel", "job": ja})
    r = c.reply("tx_cancel")
    check(not r["ok"] and "started" in r["error"], f"cancel started job -> {r}")
    c.cmd({"cmd": "tx_cancel", "job": jb})
    r = c.reply("tx_cancel")
    check(r["ok"], f"cancel B -> {r}")
    e = c.read_msg(lambda m: m.get("event") == "tx_dropped" and m.get("job") == jb)
    check(e["reason"] == "cancelled", f"{e}")
    ev = job_events(c, ja)
    check(ev[-1]["event"] == "tx_done", "A should finish")
    time.sleep(2)
    check(not any(m.get("event") == "tx_started" and m.get("job") == jb for m in c.msgs), "B started")
    c.cmd({"cmd": "tx_cancel", "job": 999999})
    check(not c.reply("tx_cancel")["ok"], "unknown job")
    c.cmd({"cmd": "queue"})
    check(c.reply("queue")["jobs"] == [], "queue not empty at the end")
    return "queue lists waiting jobs; cancel drops a waiting one, refuses a started one"


EXAMPLES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "examples")


def run_example(script, *args, timeout=120):
    import subprocess
    r = subprocess.run([sys.executable, os.path.join(EXAMPLES, script), *args],
                       capture_output=True, text=True, timeout=timeout, cwd=EXAMPLES)
    return r.returncode, r.stdout + r.stderr


def test_example_tone(a):
    code, out = run_example("send_test_tone.py", f"{a[0]}:{a[1]}", "--seconds", "0.5")
    check(code == 0 and "on air" in out and "done" in out, f"exit {code}:\n{out}")
    return out.strip().splitlines()[-1].strip()


def test_example_record(a):
    import tempfile
    import wave
    with tempfile.TemporaryDirectory() as d:
        out_wav = os.path.join(d, "rx.wav")
        code, out = run_example("record_audio_port.py", f"{a[0]}:{a[1]}", "--seconds", "1.5", "--out", out_wav)
        check(code == 0, f"exit {code}:\n{out}")
        with wave.open(out_wav) as w:
            secs = w.getnframes() / w.getframerate()
            check(w.getframerate() == 48000 and w.getsampwidth() == 2, "WAV format")
        check(abs(secs - 1.5) < 0.01, f"WAV is {secs:.3f}s")
        check("fell behind" not in out, out)
    return f"1.5 s WAV written, sample_index continuous"


def bell():
    sys.path.insert(0, EXAMPLES)
    import bell103
    import port
    return bell103, port


def test_bell103_loopback(a):
    """Bell 103 out as TX_AUDIO, echoed back by the fake sound card, decoded from RX_AUDIO."""
    bell103, port = bell()
    out = []
    for mode, text in (("originate", "CQ CQ DE VK6SME BELL 103"), ("answer", "answer tones 2225/2025")):
        p = port.Port(f"{a[0]}:{a[1]}")
        got = bell103.loopback(p, text, mode, quiet=True)
        p.close()
        check(got == text.encode(), f"{mode}: decoded {got!r}")
        out.append(mode)
    return "decoded back exactly: " + ", ".join(out)


def bell_vs_other_tx(a, lease):
    """A Bell transmission is echoed back; when the Bell receiver decodes its
    first byte, another client queues a tone. Returns (first byte, Bell
    carrier off, other TX started) times, the decoded text and leases sent."""
    import math
    bell103, port = bell()
    target = f"{a[0]}:{a[1]}"
    sender = port.Port(target, rx_audio=False)
    rx_port = port.Port(target)
    other = port.Port(target, rx_audio=False)
    rx = bell103.Receiver(rx_port, "originate", lease=lease, quiet=True, hear_own=True)
    times = {}
    orig_byte, orig_carrier = rx._byte, rx._carrier
    tone_clip = array.array("f", (0.3 * math.sin(2 * math.pi * 800 * i / 48000) for i in range(12000)))

    def on_byte(b):
        orig_byte(b)
        if "job" not in times:  # hearing Bell now - someone else wants to transmit
            times["first_byte"] = time.time()
            times["job"] = other.tx_audio(tone_clip)

    def on_carrier(on):
        orig_carrier(on)
        if not on and "job" in times and "off" not in times:
            times["off"] = time.time()

    rx.demod.on_byte = on_byte
    rx.demod.on_carrier = on_carrier
    text = "busy lease test " * 30  # 16 s: longer than any lockout + CSMA wait
    job = sender.tx_audio(bell103.modulate(text.encode(), sender.sample_rate))
    list(sender.job_events(job))  # the Bell clip is out; its echo follows
    times["bell_tx_done"] = time.time()
    end = time.time() + 30
    while time.time() < end and "off" not in times:
        r = rx_port.read(timeout=0.5)
        if r and r[0] == port.RX_AUDIO:
            rx.audio(*port.rx_audio(r[1]))
    check("job" in times and "off" in times, f"no Bell carrier decoded: {times}")
    st = other.read_msg(lambda m: m.get("event") == "tx_started" and m.get("job") == times["job"], 60)
    times["started"] = st["t"]  # modem73's clock: same machine
    list(other.job_events(times["job"]))
    decoded = b"".join(rx.messages)
    # when the Bell would have ended: its data bits after the first byte, plus the tail
    times["bell_end"] = times["first_byte"] + (len(text) * 10 + 30) / bell103.BAUD
    if os.environ.get("DEBUG_TIMES"):
        print({k: round(v - times["bell_tx_done"], 2) for k, v in times.items() if k != "job"},
              "decoded", len(decoded))
    for p in (sender, rx_port, other):
        p.close()
    time.sleep(4)  # let the echoes of this run play out
    return times, decoded, rx.leases


def test_bell103_lease(a):
    """In sync-only CSMA modem73 can't hear Bell. Without a busy lease
    another client's TX goes out over a Bell transmission being received;
    with the Bell receiver holding leases it waits until the Bell ends."""
    control(a, {"cmd": "set_config", "csma_sync_only": True})
    try:
        t, decoded, _ = bell_vs_other_tx(a, lease=False)
        collided = t["bell_end"] - t["started"]
        check(collided > 0.5, "without leases the other TX should have keyed over the Bell "
              f"(started {-collided:+.1f}s from its end)")
        t, decoded, leases = bell_vs_other_tx(a, lease=True)
        check(b"busy lease test " * 30 in decoded, f"decoded {decoded!r}")
        check(t["started"] > t["off"], f"with leases the other TX still started "
              f"{t['off'] - t['started']:.2f}s before the Bell ended")
    finally:
        control(a, {"cmd": "set_config", "csma_sync_only": False})
    return (f"sync-only CSMA: no lease -> other TX keyed {collided:.1f}s before the Bell ended; "
            f"{leases} leases -> it waited until {t['started'] - t['off']:.1f}s after")


TESTS = {name[5:]: f for name, f in globals().items() if name.startswith("test_")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9774)
    ap.add_argument("tests", nargs="*")
    a = ap.parse_args()
    names = a.tests or [n for n in TESTS if n != "fragments"]
    failed = 0
    for n in names:
        try:
            print(f"PASS {n}: {TESTS[n]((a.host, a.port))}")
        except Exception as e:  # noqa: BLE001 - report every test
            failed += 1
            print(f"FAIL {n}: {type(e).__name__}: {e}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
