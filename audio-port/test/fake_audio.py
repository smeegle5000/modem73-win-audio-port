#!/usr/bin/env python3
"""Fake sound card for modem73's `-d tcp:HOST:PORT`.

Listens on PORT; modem73 connects out to it. Sends modem73 low noise as
capture audio in real time (s16le mono 48 kHz) and records everything
modem73 plays back (its TX) to a raw s16le file, so a test can check what
went on air and when.

With --echo, each transmission is played back into modem73's capture once
it has ended (after ECHO_GAP_S of quiet), as if another station had sent
the same thing - so modem73 decodes its own frames.

    fake_audio.py PORT [--record FILE] [--echo]
"""
import argparse
import array
import random
import select
import socket
import sys
import time

RATE = 48000
CHUNK = 480  # 10 ms
LOUD = 300   # playback above this counts as TX
ECHO_GAP_S = 0.6


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("port", type=int)
    ap.add_argument("--record", help="write modem73's playback (s16le) here")
    ap.add_argument("--echo", action="store_true", help="play each TX back into the capture")
    a = ap.parse_args()

    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", a.port))
    srv.listen(1)
    out = open(a.record, "wb") if a.record else None
    # 5 s of noise, cycled: not periodic at 10 ms like a single chunk would be
    noise = array.array("h", (random.randint(-30, 30) for _ in range(5 * RATE)))
    npos = 0
    while True:
        c, _ = srv.accept()
        t0 = time.monotonic()
        sent = 0
        segment = array.array("h")   # the TX being recorded for echo
        last_loud = 0.0
        replay = array.array("h")    # echo waiting to be played into capture
        pending = b""
        try:
            while True:
                due = int((time.monotonic() - t0) * RATE / CHUNK)
                while sent < due:
                    chunk = noise[npos:npos + CHUNK]
                    npos = (npos + CHUNK) % len(noise)
                    if replay:
                        n = min(CHUNK, len(replay))
                        for i in range(n):
                            chunk[i] = max(-32768, min(32767, chunk[i] + replay[i]))
                        del replay[:n]
                    c.sendall(chunk.tobytes())
                    sent += 1
                r, _, _ = select.select([c], [], [], 0.005)
                if r:
                    data = c.recv(65536)
                    if not data:
                        break
                    if out:
                        out.write(data)
                        out.flush()
                    if a.echo:
                        pending += data
                        whole = len(pending) // 2 * 2
                        s = array.array("h")
                        s.frombytes(pending[:whole])
                        pending = pending[whole:]
                        if any(abs(x) > LOUD for x in s):
                            last_loud = time.monotonic()
                        if last_loud and (segment or time.monotonic() - last_loud < 0.05):
                            segment.extend(s)
                if a.echo and segment and time.monotonic() - last_loud > ECHO_GAP_S:
                    replay.extend(segment)
                    segment = array.array("h")
                    last_loud = 0.0
        except (ConnectionError, OSError):
            pass
        c.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
