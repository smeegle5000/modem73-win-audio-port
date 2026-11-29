#!/usr/bin/env python3
"""Record what modem73 hears to a WAV file, from its audio port.

Saves S seconds of RX audio (16-bit WAV; the port itself sends float32),
and reports what the stream said along the way: gaps (this client fell
behind), audio heard while modem73 was transmitting, busy channel, peak
level, and whether sample_index ran on without a break.

    record_audio_port.py [host:port] [--seconds S] [--out FILE] [--float]

Defaults: 127.0.0.1:8074, 5 s, rx_capture.wav. --float writes a 32-bit
float WAV instead (exactly what the port sent).
"""
import argparse
import array
import struct
import sys
import wave

from port import Port, RX_AUDIO, FLAG_TX, FLAG_BUSY, FLAG_GAP, rx_audio


def write_float_wav(path, rate, samples):
    data = samples.tobytes()
    with open(path, "wb") as f:
        f.write(b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE")
        f.write(b"fmt " + struct.pack("<IHHIIHH", 16, 3, 1, rate, rate * 4, 4, 32))
        f.write(b"data" + struct.pack("<I", len(data)) + data)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("target", nargs="?", default="127.0.0.1:8074")
    ap.add_argument("--seconds", type=float, default=5.0)
    ap.add_argument("--out", default="rx_capture.wav")
    ap.add_argument("--float", action="store_true", help="32-bit float WAV")
    a = ap.parse_args()

    p = Port(a.target)
    want = int(p.sample_rate * a.seconds)
    rec = array.array("f")
    chunks = gaps = tx_chunks = busy_chunks = breaks = 0
    first = next_index = None
    peak = 0.0
    print(f"recording {a.seconds:g} s from {a.target} ...")
    while len(rec) < want:
        r = p.read(timeout=5)
        if r is None:
            print("no audio for 5 s, stopping")
            break
        t, payload = r
        if t != RX_AUDIO:
            continue
        flags, index, s = rx_audio(payload)
        chunks += 1
        if first is None:
            first = index
        elif index != next_index:
            breaks += 1
        next_index = index + len(s)
        gaps += bool(flags & FLAG_GAP)
        tx_chunks += bool(flags & FLAG_TX)
        busy_chunks += bool(flags & FLAG_BUSY)
        peak = max(peak, max(abs(x) for x in s) if s else 0.0)
        rec.extend(s)
    p.close()
    del rec[want:]

    if a.float:
        write_float_wav(a.out, p.sample_rate, rec)
    else:
        pcm = array.array("h", (int(max(-1.0, min(1.0, x)) * 32767) for x in rec))
        with wave.open(a.out, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(p.sample_rate)
            w.writeframes(pcm.tobytes())

    secs = len(rec) / p.sample_rate
    print(f"wrote {a.out}: {secs:.2f} s, {chunks} chunks, sample_index {first} .. {next_index}")
    print(f"peak {peak:.3f}" + ("  (CLIPPING)" if peak >= 0.999 else ""))
    if breaks or gaps:
        print(f"(!) {gaps} gap flag(s), {breaks} break(s) in sample_index - this client fell behind")
    if tx_chunks:
        print(f"{tx_chunks} chunk(s) while modem73 was transmitting")
    if busy_chunks:
        print(f"{busy_chunks} chunk(s) while channel occupancy was high")
    return 0 if len(rec) == want else 1


if __name__ == "__main__":
    sys.exit(main())
