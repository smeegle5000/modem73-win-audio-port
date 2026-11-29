#!/usr/bin/env python3
"""Fake radio channel between two modem73s, for `-d tcp:HOST:PORT`.

Listens on two ports; one modem73 connects to each. What one modem73 plays
(its TX) goes into the other's capture in real time, with low noise, like
two radios on one frequency. Half duplex like a radio: while a station is
transmitting it hears nothing. A modem73 never hears itself.

    fake_channel.py PORT_A PORT_B [--noise N] [--drop P]

--drop P loses each transmission, whole, with probability P (a packet
that doesn't decode on the other side), to test retries.

Used to try examples/bench.py without radios.
"""
import argparse
import array
import random
import select
import socket
import sys
import time

RATE = 48000
CHUNK = 480       # 10 ms
LOUD = 300        # playback above this counts as TX
MAX_FIFO = 3 * RATE


class Side:
    def __init__(self, port):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", port))
        self.srv.listen(1)
        self.c = None
        self.fifo = array.array("h")  # this side's TX, on its way to the other side
        self.pending = b""
        self.last_loud = 0.0
        self.dropping = False

    def transmitting(self):
        return time.monotonic() - self.last_loud < 0.05


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("port_a", type=int)
    ap.add_argument("port_b", type=int)
    ap.add_argument("--noise", type=int, default=30, help="noise amplitude (s16)")
    ap.add_argument("--drop", type=float, default=0.0, help="chance a whole transmission is lost")
    a = ap.parse_args()
    sides = [Side(a.port_a), Side(a.port_b)]
    noise = array.array("h", (random.randint(-a.noise, a.noise) for _ in range(5 * RATE)))
    npos = 0
    t0 = time.monotonic()
    sent = [0, 0]
    while True:
        rl = [s.srv for s in sides if s.c is None] + [s.c for s in sides if s.c is not None]
        r, _, _ = select.select(rl, [], [], 0.005)
        for k, s in enumerate(sides):
            if s.c is None and s.srv in r:
                s.c, _ = s.srv.accept()
                sent[k] = int((time.monotonic() - t0) * RATE / CHUNK)
            elif s.c is not None and s.c in r:
                try:
                    data = s.c.recv(65536)
                except OSError:
                    data = b""
                if not data:
                    s.c.close()
                    s.c = None
                    s.fifo = array.array("h")
                    continue
                s.pending += data
                whole = len(s.pending) // 2 * 2
                x = array.array("h")
                x.frombytes(s.pending[:whole])
                s.pending = s.pending[whole:]
                if any(abs(v) > LOUD for v in x):
                    now = time.monotonic()
                    if now - s.last_loud > 0.3:  # a new transmission
                        s.dropping = random.random() < a.drop
                        if s.dropping:
                            print(f"fake_channel: losing a transmission from {'AB'[k]}", flush=True)
                    s.last_loud = now
                other = sides[1 - k]
                if other.c is not None and not s.dropping:
                    s.fifo.extend(x)
                    if len(s.fifo) > MAX_FIFO:
                        del s.fifo[:len(s.fifo) - MAX_FIFO]
        due = int((time.monotonic() - t0) * RATE / CHUNK)
        for k, s in enumerate(sides):
            if s.c is None:
                continue
            other = sides[1 - k]
            while sent[k] < due:
                chunk = noise[npos:npos + CHUNK]
                npos = (npos + CHUNK) % len(noise)
                n = min(CHUNK, len(other.fifo))
                if n and not s.transmitting():
                    for i in range(n):
                        chunk[i] = max(-32768, min(32767, chunk[i] + other.fifo[i]))
                del other.fifo[:n]
                try:
                    s.c.sendall(chunk.tobytes())
                except OSError:
                    break
                sent[k] += 1


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
