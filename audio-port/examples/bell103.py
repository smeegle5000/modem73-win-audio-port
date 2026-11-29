#!/usr/bin/env python3
"""Bell 103 (300 baud FSK) over modem73's audio port - a small, readable
example of a mode modem73 knows nothing about, using the port end to end.

  send      encode text as Bell 103, queue it as TX_AUDIO, follow its
            events to tx_done
  receive   demodulate RX audio as it streams in, print what it decodes,
            and hold a busy lease while it hears a carrier so modem73
            doesn't transmit over it
  loopback  send, then decode the same text from RX audio (needs
            something that plays the TX back: a second station on the same
            frequency, or the test kit's fake sound card with --echo)

    bell103.py send     [host:port] "TEXT" [--answer]
    bell103.py receive  [host:port] [--answer] [--seconds S] [--no-lease] [--hear-own]
    bell103.py loopback [host:port] "TEXT" [--answer]

Originate tones (default): mark 1270 Hz, space 1070 Hz. --answer: mark
2225 Hz, space 2025 Hz. Async framing: start bit (space), 8 data bits LSB
first, stop bit (mark); mark between bytes and as lead-in.
"""
import argparse
import array
import cmath
import math
import sys
import time

from port import Port, RX_AUDIO, FLAG_TX, FLAG_GAP, rx_audio

BAUD = 300
TONES = {"originate": (1270.0, 1070.0), "answer": (2225.0, 2025.0)}  # (mark, space)
REF_OFFSET = 500.0      # Hz outside the tone pair, for the noise reference
CD_ON, CD_OFF = 4.0, 2.0  # carrier on / off: tone power vs reference power
CD_SMOOTH_BITS = 4        # power averages over about this many bits
IDLE_BITS = 10            # mark needed before the first start bit
MARK_CHECK = 150.0        # Hz: that idle mark must beat bins this far either side
LEASE_MS = 1000         # busy lease length while a carrier is heard
LEASE_RENEW_S = 0.3


# ---- modulator ---------------------------------------------------------------

def bits_for(data, lead_ms=300, tail_ms=100):
    lead = [1] * max(1, int(lead_ms * BAUD / 1000))
    bits = list(lead)
    for b in data:
        bits += [0] + [(b >> i) & 1 for i in range(8)] + [1]
    return bits + [1] * max(1, int(tail_ms * BAUD / 1000))


def modulate(data, rate=48000, mode="originate", level=0.5):
    """bytes -> float32 samples, phase-continuous FSK."""
    mark, space = TONES[mode]
    out = array.array("f")
    phase = 0.0
    spb = rate / BAUD
    bits = bits_for(data)
    n_total = int(len(bits) * spb)
    ramp = int(rate * 0.005)
    for i in range(n_total):
        f = mark if bits[int(i / spb)] else space
        phase += 2 * math.pi * f / rate
        env = min(1.0, i / ramp, (n_total - i) / ramp) if ramp else 1.0
        out.append(level * env * math.sin(phase))
    return out


# ---- demodulator -------------------------------------------------------------

class Demod:
    """Streaming Bell 103 receiver. feed() float32 audio at `rate`;
    on_byte(b) for each byte, on_carrier(True/False) when the carrier
    comes and goes."""

    FS = 9600  # works at this rate after decimation: 32 samples per bit

    def __init__(self, rate=48000, mode="originate", on_byte=None, on_carrier=None):
        self.dec = max(1, rate // self.FS)
        fs = rate / self.dec
        self.n = int(round(fs / BAUD))  # samples per bit = correlator length
        mark, space = TONES[mode]
        # mark, space, two noise references 500 Hz outside the pair, and
        # two bins either side of mark to check a "mark" is really on mark
        freqs = (mark, space, space - REF_OFFSET, mark + REF_OFFSET,
                 mark - MARK_CHECK, mark + MARK_CHECK)
        self.rot = [cmath.exp(-2j * math.pi * f / fs) for f in freqs]
        self.on_byte = on_byte or (lambda b: None)
        self.on_carrier = on_carrier or (lambda c: None)
        self.reset()

    def reset(self):
        """Forget everything (after a gap in the audio)."""
        n = self.n
        self.acc = self.acc_n = 0
        self.osc = [1 + 0j] * 6
        self.ring = [[0j] * n for _ in range(6)]
        self.sums = [0j] * 6
        self.sig_avg = self.ref_avg = 0.0
        self.pos = 0
        self.t = 0
        self.carrier = False
        self.cd_count = 0
        self.state = "hunt"   # hunt -> (steady mark) idle -> (space edge) byte
        self.mark_run = 0
        self.sample_at = 0
        self.bit = 0
        self.byte = 0
        self.framing_errors = 0

    @property
    def locked(self):
        """Carrier present and past the hunt for a steady mark: Bell, not a stray tone."""
        return self.carrier and self.state != "hunt"

    def feed(self, samples):
        dec = self.dec
        for x in samples:
            self.acc += x
            self.acc_n += 1
            if self.acc_n == dec:
                self._sample(self.acc / dec)
                self.acc = 0.0
                self.acc_n = 0

    def _sample(self, x):
        n, i = self.n, self.pos
        # one-bit sliding correlation against each tone
        for k in range(6):
            self.osc[k] *= self.rot[k]
            prod = x * self.osc[k]
            self.sums[k] += prod - self.ring[k][i]
            self.ring[k][i] = prod
        self.pos = (i + 1) % n
        self.t += 1
        if self.pos == 0:  # keep the oscillators on the unit circle
            self.osc = [o / abs(o) for o in self.osc]

        pm = abs(self.sums[0]) ** 2
        ps = abs(self.sums[1]) ** 2
        ref = abs(self.sums[2]) ** 2 + abs(self.sums[3]) ** 2
        # Carrier detect: tone power against the noise next to it, so it
        # works however loud the wideband noise is (flat FM audio). Noise
        # alone gives a ratio of about 1.
        tc = CD_SMOOTH_BITS * n
        self.sig_avg += (pm + ps - self.sig_avg) / tc
        self.ref_avg += (ref - self.ref_avg) / tc
        want = self.sig_avg > (CD_OFF if self.carrier else CD_ON) * self.ref_avg + 1e-12
        if want != self.carrier:
            self.cd_count += 1
            if self.cd_count >= 2 * n:  # held for 2 bits
                self.carrier = want
                self.cd_count = 0
                if not want:
                    self.state = "hunt"
                self.on_carrier(self.carrier)
        else:
            self.cd_count = 0
        if not self.carrier:
            return
        on_mark = pm > abs(self.sums[4]) ** 2 and pm > abs(self.sums[5]) ** 2
        self._uart(pm > ps, pm + ps > CD_OFF * ref, on_mark)

    def _uart(self, mark, strong, on_mark=True):
        n = self.n
        if self.state == "hunt":  # wait for a steady mark (idle) before trusting a start bit
            self.mark_run = self.mark_run + 1 if mark and on_mark else 0
            if self.mark_run >= IDLE_BITS * n:
                self.state = "idle"
                self.mark_run = 0
        elif self.state == "idle":
            if not mark:  # falling edge: the correlator is half into the start bit
                self.state = "byte"
                self.bit = 0
                self.byte = 0
                self.sample_at = self.t + n // 2  # middle of the start bit's window
        elif self.t >= self.sample_at:
            if not strong:  # the carrier is fading out: noise, not a bit
                self.state = "hunt"
                return
            b = self.bit
            if b == 0:
                if mark:  # not a start bit after all
                    self.state = "idle"
                    return
            elif b <= 8:
                self.byte |= (1 if mark else 0) << (b - 1)
            else:
                if mark:
                    self.on_byte(self.byte)
                else:
                    self.framing_errors += 1
                self.state = "idle" if mark else "hunt"
                return
            self.bit += 1
            self.sample_at += n


# ---- the three commands ------------------------------------------------------

def send(p, text, mode, quiet=False):
    say = (lambda *a: None) if quiet else print
    clip = modulate(text.encode(), p.sample_rate, mode)
    job = p.tx_audio(clip, ref="bell103", label=f"Bell 103 {mode}: {text[:20]}")
    say(f"job {job}: {len(text)} bytes, {len(clip) / p.sample_rate:.2f} s of Bell 103 ({mode})")
    done = None
    for e in p.job_events(job, on_audio=getattr(p, "_audio_sink", None)):
        if e["event"] == "tx_started":
            say("  on air")
        elif e["event"] == "tx_done":
            done = e
            say(f"  done ({e['air_ms']} ms)")
        elif e["event"] == "tx_dropped":
            say(f"  dropped: {e['reason']}")
    return done


class Receiver:
    """Feeds a port's RX audio to a Demod; holds busy leases while it hears
    Bell (a carrier that has shown 10 bits of steady mark)."""

    def __init__(self, p, mode, lease=True, hear_own=False, quiet=False):
        self.p = p
        self.lease = lease
        self.hear_own = hear_own
        self.quiet = quiet
        self.text = bytearray()
        self.messages = []
        self.last_lease = 0.0
        self.demod = Demod(p.sample_rate, mode, self._byte, self._carrier)
        self.leases = 0
        self.heard = False     # this carrier has been confirmed as Bell
        self.bell_heard = 0

    def _byte(self, b):
        self.text.append(b)
        if not self.quiet:
            ch = chr(b) if 32 <= b < 127 else "."
            print(ch, end="", flush=True)

    def _carrier(self, on):
        if on or not self.heard:
            return  # a carrier only counts once it looks like Bell (see audio())
        self.heard = False
        if self.text:
            self.messages.append(bytes(self.text))
        self.text = bytearray()
        if not self.quiet:
            print(" [end]")

    def _renew(self, force=False):
        if not self.lease:
            return
        now = time.time()
        if force or now - self.last_lease >= LEASE_RENEW_S:
            self.p.send(5, b'{"cmd": "channel_busy", "ms": %d, "ref": "bell103"}' % LEASE_MS)
            self.last_lease = now
            self.leases += 1

    def audio(self, flags, index, samples):
        if flags & FLAG_GAP:
            self.demod.reset()
        if flags & FLAG_TX and not self.hear_own:
            if self.demod.carrier or self.demod.t:
                self.demod.reset()  # our own transmission: skip it
            return
        self.demod.feed(samples)
        if self.demod.locked:  # carrier with a steady mark: Bell, not just any tone
            if not self.heard:
                self.heard = True
                self.bell_heard += 1
                if not self.quiet:
                    print("[bell] ", end="", flush=True)
                self._renew(force=True)
            else:
                self._renew()

    def run(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            r = self.p.read(timeout=max(0.01, end - time.time()))
            if r is None:
                break
            t, payload = r
            if t == RX_AUDIO:
                self.audio(*rx_audio(payload))
            # replies to our channel_busy and other MSGs are ignored here
        if self.text:
            self.messages.append(bytes(self.text))
            self.text = bytearray()
        return self.messages


def loopback(p, text, mode, timeout=30, quiet=False):
    """Send, then decode from RX audio until the text comes back."""
    rx = Receiver(p, mode, lease=False, quiet=True)
    p._audio_sink = rx.audio  # keep decoding while waiting for the TX events
    done = send(p, text, mode, quiet)
    if not done:
        return None
    end = time.time() + timeout
    while time.time() < end:
        for m in rx.messages + [bytes(rx.text)]:
            if text.encode() in m:
                return m
        r = p.read(timeout=0.5)
        if r and r[0] == RX_AUDIO:
            rx.audio(*rx_audio(r[1]))
    return None


def main():
    ap = argparse.ArgumentParser(description="Bell 103 over modem73's audio port")
    ap.add_argument("cmd", choices=["send", "receive", "loopback"])
    ap.add_argument("args", nargs="*", help="[host:port] [TEXT]")
    ap.add_argument("--answer", action="store_true", help="answer tones (2225/2025 Hz)")
    ap.add_argument("--seconds", type=float, default=30.0, help="receive: how long to listen")
    ap.add_argument("--no-lease", action="store_true", help="receive: don't mark the channel busy")
    ap.add_argument("--hear-own", action="store_true", help="receive: also decode our own TX")
    a = ap.parse_args()
    mode = "answer" if a.answer else "originate"
    target = "127.0.0.1:8074"
    rest = list(a.args)
    if rest and (":" in rest[0] or rest[0].replace(".", "").isdigit()) and (a.cmd == "receive" or len(rest) > 1):
        target = rest.pop(0)
    text = rest[0] if rest else "CQ CQ DE BELL 103 TEST"

    if a.cmd == "send":
        p = Port(target, rx_audio=False)
        return 0 if send(p, text, mode) else 1
    if a.cmd == "receive":
        p = Port(target)
        print(f"listening {a.seconds:g} s for Bell 103 ({mode}) on {target}"
              + ("" if not a.no_lease else ", no busy leases"))
        rx = Receiver(p, mode, lease=not a.no_lease, hear_own=a.hear_own)
        msgs = rx.run(a.seconds)
        print(f"\n{rx.bell_heard} Bell carrier(s) heard, {len(msgs)} with text, "
              f"{rx.leases} busy lease(s) sent, {rx.demod.framing_errors} framing error(s)")
        return 0 if msgs else 1
    p = Port(target)
    got = loopback(p, text, mode)
    print(f"decoded back: {got!r}" if got else "not decoded back")
    return 0 if got else 1


if __name__ == "__main__":
    sys.exit(main())
