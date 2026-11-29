#!/usr/bin/env python3
"""Send a test tone through modem73's audio port and follow it on air.

Queues one TX_AUDIO clip, then prints its events: queued, waiting (CSMA's
draw), started (PTT on), done (PTT off). This keys the radio, like any
queued packet, after normal CSMA.

    send_test_tone.py [host:port] [--freq HZ] [--seconds S] [--level 0..1] [--answer]

Defaults: 127.0.0.1:8074, 1000 Hz, 2 s, 0.5.
"""
import argparse
import array
import math
import sys
import time

from port import Port


def tone(rate, freq, seconds, level):
    n = int(rate * seconds)
    ramp = max(1, int(rate * 0.01))  # 10 ms fade so it doesn't click
    out = array.array("f", bytes(4 * n))
    for i in range(n):
        env = min(1.0, i / ramp, (n - i) / ramp)
        out[i] = level * env * math.sin(2 * math.pi * freq * i / rate)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("target", nargs="?", default="127.0.0.1:8074")
    ap.add_argument("--freq", type=float, default=1000.0)
    ap.add_argument("--seconds", type=float, default=2.0)
    ap.add_argument("--level", type=float, default=0.5)
    ap.add_argument("--answer", action="store_true", help="fast responder channel access")
    a = ap.parse_args()

    p = Port(a.target, rx_audio=False)
    clip = tone(p.sample_rate, a.freq, a.seconds, a.level)
    t0 = time.time()
    job = p.tx_audio(clip, ref="test-tone", label=f"test tone {a.freq:.0f} Hz", answer=a.answer)
    print(f"queued job {job}: {a.seconds:g} s of {a.freq:g} Hz at {a.level:g}")
    started = None
    for e in p.job_events(job):
        dt = time.time() - t0
        ev = e["event"]
        if ev == "tx_waiting":
            print(f"{dt:6.2f}s  waiting: quiet {e['quiet_ms']} ms + random {e['contention_ms']} ms"
                  + (" (responder)" if e["responder"] else ""))
        elif ev == "tx_started":
            started = e
            print(f"{dt:6.2f}s  on air (sample_index {e['sample_index']})")
        elif ev == "tx_done":
            print(f"{dt:6.2f}s  done, {e['air_ms']} ms on air incl. PTT lead/tail")
        elif ev == "tx_dropped":
            print(f"{dt:6.2f}s  dropped: {e['reason']}")
            return 1
        elif ev != "tx_queued":
            print(f"{dt:6.2f}s  {e}")
    return 0 if started else 1


if __name__ == "__main__":
    sys.exit(main())
