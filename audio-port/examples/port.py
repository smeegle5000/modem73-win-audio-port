"""Minimal client for modem73's audio port (stdlib only), shared by the
examples here. Wire format: ../AUDIO_PORT.md.

    from port import Port
    p = Port("127.0.0.1:8074")
    job = p.tx_audio(samples, ref="x")        # samples: array('f') / list of floats
    for event in p.job_events(job): ...       # tx_queued ... tx_done / tx_dropped
"""
import array
import json
import socket
import struct
import time

RX_AUDIO, TX_AUDIO, DATA_TX, DATA_RX, MSG = 1, 2, 3, 4, 5
FLAG_TX, FLAG_BUSY, FLAG_GAP = 1, 2, 4


def parse_target(text, default_port=8074):
    """'host:port', 'host' or ':port'."""
    host, _, port = text.partition(":")
    return host or "127.0.0.1", int(port) if port else default_port


class Port:
    def __init__(self, target="127.0.0.1:8074", rx_audio=True):
        self.s = socket.create_connection(parse_target(target), timeout=10)
        self.buf = b""
        self.pending = []  # MSGs read while waiting for something else
        hello = self.command({"cmd": "hello"})
        self.sample_rate = hello["sample_rate"]
        self.features = hello["features"]
        if not rx_audio:
            self.command({"cmd": "subscribe", "rx_audio": False})

    def close(self):
        self.s.close()

    # ---- sending ----
    def send(self, mtype, payload=b""):
        body = bytes([mtype]) + payload
        self.s.sendall(struct.pack(">I", len(body)) + body)

    def send_with_header(self, mtype, header, data):
        h = json.dumps(header).encode()
        self.send(mtype, struct.pack("<I", len(h)) + h + data)

    # ---- receiving ----
    def read(self, timeout=None):
        """Next message as (type, payload), or None on timeout."""
        end = None if timeout is None else time.time() + timeout
        while True:
            if len(self.buf) >= 4:
                (n,) = struct.unpack_from(">I", self.buf)
                if len(self.buf) >= 4 + n:
                    body, self.buf = self.buf[4:4 + n], self.buf[4 + n:]
                    return body[0], body[1:]
            left = None if end is None else end - time.time()
            if left is not None and left <= 0:
                return None
            self.s.settimeout(left)
            try:
                chunk = self.s.recv(1 << 20)
            except socket.timeout:
                return None
            if not chunk:
                raise ConnectionError("audio port closed the connection")
            self.buf += chunk

    def read_msg(self, pred, timeout=30, on_audio=None):
        """Next MSG matching pred. RX audio met on the way goes to on_audio."""
        for i, m in enumerate(self.pending):
            if pred(m):
                return self.pending.pop(i)
        end = time.time() + timeout
        while True:
            r = self.read(end - time.time())
            if r is None:
                raise TimeoutError("no matching message from the audio port")
            t, p = r
            if t == MSG:
                m = json.loads(p)
                if pred(m):
                    return m
                self.pending.append(m)
            elif t == RX_AUDIO and on_audio:
                on_audio(*rx_audio(p))

    def command(self, obj, timeout=10):
        self.send(MSG, json.dumps(obj).encode())
        name = obj["cmd"]
        r = self.read_msg(lambda m: m.get("reply") in (name, "error"), timeout)
        if not r.get("ok"):
            raise RuntimeError(f"{name}: {r.get('error')}")
        return r

    # ---- TX ----
    def tx_audio(self, samples, **header):
        """Queue a float32 clip. Returns the job id."""
        pcm = samples if isinstance(samples, array.array) else array.array("f", samples)
        self.send_with_header(TX_AUDIO, header, pcm.tobytes())
        r = self.read_msg(lambda m: m.get("reply") in ("tx", "error"))
        if not r.get("ok"):
            raise RuntimeError(f"tx refused: {r.get('error')}")
        return r["job"]

    def job_events(self, job, timeout=120, on_audio=None):
        """Yields the job's events until tx_done or tx_dropped."""
        while True:
            e = self.read_msg(lambda m: m.get("job") == job and "event" in m, timeout, on_audio)
            yield e
            if e["event"] in ("tx_done", "tx_dropped"):
                return


def rx_audio(payload):
    """RX_AUDIO payload -> (flags, sample_index, samples)."""
    flags = payload[0]
    (index,) = struct.unpack_from("<Q", payload, 4)
    samples = array.array("f")
    samples.frombytes(payload[12:])
    return flags, index, samples
