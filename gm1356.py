"""
gm1356 — talk to a Benetech GM1356 USB-HID sound level meter from Python.

Two capabilities, both pure-Python over libhidapi (macOS + Linux):

  * live readings           -> Meter.capture()
  * download stored logs    -> Meter.download()   <-- the bit nobody else documents

The meter is a USB-HID device (VID 0x64bd / PID 0x74e3, NATIONS N32G45x MCU).
It exposes 8-byte unnumbered IN/OUT reports. See PROTOCOL.md for the full wire
protocol; this module is a faithful, verified implementation of it.

The download (import) protocol was previously only implemented in gymnasty/gm1356
(Go); this is an independent, documented Python port verified against real
hardware (it reproduced two on-device recordings of 16 and 5642 samples exactly).
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

VENDOR_ID = 0x64BD
PRODUCT_ID = 0x74E3

# Command marks (first byte of an 8-byte OUT report)
CMD_CONFIGURE = 0x56          # set range / weighting / fast-slow / max-hold
CMD_CAPTURE = 0xB3            # request the current live reading
CMD_IMPORT = 0xB5            # begin downloading stored recordings
CMD_NEXT = 0xC4            # "send next 8-byte chunk" during a download

# Response marks (first byte of an 8-byte IN report)
RESP_CONFIGURED = 0xC4        # ack of CMD_CONFIGURE
RESP_IMPORT_HDR = 0xEF        # first reply after CMD_IMPORT (skip its 8 bytes)
MARK_BLOCK = 0xFD            # start of a recording block header (9 bytes)
MARK_NO_DATA = 0xFF            # no (more) recorded data

# Flag bits in the live/flags byte and the block-header flags byte
FLAG_FAST = 0x40
FLAG_MAXHOLD = 0x20
FLAG_DBC = 0x10
RANGE_MASK = 0x0F
RANGES = ["30-130", "30-80", "50-100", "60-110", "80-130"]

# Magic-data tails captured from SoundLAB (see PROTOCOL.md "magic id"). The device
# treats bytes 1..7 as an opaque nonce; these known-good values work, and the
# capture command additionally must not *reuse* an id across re-enumeration, so we
# randomise the capture nonce per call.
_IMPORT_TAIL = bytes([0x00, 0x00, 0x00, 0x50, 0x7C, 0x7E, 0x02])
_NEXT_FIRST_TAIL = bytes([0x00, 0x00, 0x00, 0x0A, 0xEB, 0x6F, 0x00])


def _load_hidapi():
    """Locate libhidapi across macOS/Linux/Homebrew layouts."""
    names = []
    if os.environ.get("GM1356_HIDAPI"):
        names.append(os.environ["GM1356_HIDAPI"])
    for n in ("hidapi", "hidapi-hidraw", "hidapi-libusb"):
        found = ctypes.util.find_library(n)
        if found:
            names.append(found)
    names += [
        "/opt/homebrew/lib/libhidapi.dylib", "/usr/local/lib/libhidapi.dylib",
        "libhidapi.dylib", "libhidapi.0.dylib",
        "libhidapi-hidraw.so.0", "libhidapi-libusb.so.0", "libhidapi.so",
    ]
    last = None
    for name in names:
        try:
            return ctypes.CDLL(name)
        except OSError as exc:
            last = exc
    raise OSError(
        "Could not load libhidapi. Install it (macOS: `brew install hidapi`, "
        "Debian/Ubuntu: `apt install libhidapi-hidraw0`), or set $GM1356_HIDAPI "
        f"to its path. Last error: {last}"
    )


def _bind(lib):
    lib.hid_init.restype = ctypes.c_int
    lib.hid_exit.restype = ctypes.c_int
    lib.hid_open.restype = ctypes.c_void_p
    lib.hid_open.argtypes = [ctypes.c_ushort, ctypes.c_ushort, ctypes.c_void_p]
    lib.hid_close.argtypes = [ctypes.c_void_p]
    lib.hid_write.restype = ctypes.c_int
    lib.hid_write.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
    lib.hid_read_timeout.restype = ctypes.c_int
    lib.hid_read_timeout.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int]
    lib.hid_error.restype = ctypes.c_wchar_p
    lib.hid_error.argtypes = [ctypes.c_void_p]
    # macOS hidapi opens devices exclusively by default since 0.12; the OS already
    # holds a handle so hid_open would return NULL. Open non-exclusively.
    if hasattr(lib, "hid_darwin_set_open_exclusive"):
        lib.hid_darwin_set_open_exclusive.argtypes = [ctypes.c_int]
        lib.hid_darwin_set_open_exclusive(0)
    return lib


def decode_flags(flags):
    return {
        "weighting": "dBC" if flags & FLAG_DBC else "dBA",
        "speed": "fast" if flags & FLAG_FAST else "slow",
        "max_hold": bool(flags & FLAG_MAXHOLD),
        "range": RANGES[flags & RANGE_MASK] if (flags & RANGE_MASK) < len(RANGES) else "?",
    }


def _bcd(byte):
    """The device stores time fields as 'hex looks like decimal' (e.g. 0x21 -> 21)."""
    return int(format(byte, "x"))


@dataclass
class Reading:
    db: float
    weighting: str
    speed: str
    max_hold: bool
    range: str


@dataclass
class Recording:
    start: datetime
    interval_s: int
    weighting: str
    range: str
    samples: list = field(default_factory=list)  # list[float] dB, one per interval

    def rows(self):
        """Yield (datetime, db) for each sample."""
        for i, db in enumerate(self.samples):
            yield self.start + timedelta(seconds=self.interval_s * i), db


class Meter:
    def __init__(self):
        self.lib = _bind(_load_hidapi())
        self.lib.hid_init()
        self.dev = self.lib.hid_open(VENDOR_ID, PRODUCT_ID, None)
        if not self.dev:
            raise RuntimeError(
                "GM1356 not found / could not open. Is it plugged in and powered on? "
                "On macOS, if it was just power-cycled, retry."
            )
        self._buf = ctypes.create_string_buffer(64)

    # --- low level ---
    def _write(self, eight_bytes):
        # macOS hidapi expects a leading report-id byte (0x00) for these unnumbered
        # reports; it is harmless on Linux hidraw too.
        report = bytes([0x00]) + bytes(eight_bytes)
        if self.lib.hid_write(self.dev, report, len(report)) < 0:
            raise IOError(f"hid_write failed: {self.lib.hid_error(self.dev)}")

    def _read(self, timeout_ms=200):
        n = self.lib.hid_read_timeout(self.dev, self._buf, 64, timeout_ms)
        if n < 0:
            raise IOError(f"hid_read failed: {self.lib.hid_error(self.dev)}")
        return self._buf.raw[:n] if n > 0 else None

    def _drain(self):
        while self._read(40) is not None:
            pass

    # --- live ---
    def configure(self, range_idx=0, fast=True, dbc=False, max_hold=False):
        flags = range_idx & RANGE_MASK
        if fast:
            flags |= FLAG_FAST
        if dbc:
            flags |= FLAG_DBC
        if max_hold:
            flags |= FLAG_MAXHOLD
        self._drain()
        self._write([CMD_CONFIGURE, flags, 0, 0, 0, 0, 0, 0])
        time.sleep(0.05)
        self._drain()

    def capture(self, timeout_ms=1000):
        """One live reading. Uses a fresh random nonce (the device rejects a reused one)."""
        self._drain()
        self._write(bytes([CMD_CAPTURE]) + os.urandom(3) + bytes(4))
        deadline = time.time() + timeout_ms / 1000.0
        while time.time() < deadline:
            r = self._read(150)
            if r and len(r) >= 3:
                db = ((r[0] << 8) | r[1]) / 10.0
                f = decode_flags(r[2])
                return Reading(db=db, **f)
        raise TimeoutError("no response from meter")

    # --- download stored recordings ---
    def download(self, max_chunks=8000):
        """Import all onboard recordings. Returns list[Recording]."""
        raw = self._pull_import_stream(max_chunks)
        return parse_import_stream(raw)

    def _pull_import_stream(self, max_chunks):
        self._drain()
        self._write(bytes([CMD_IMPORT]) + _IMPORT_TAIL)
        stream = bytearray()
        first = True
        ff_run = 0
        timeouts = 0
        for _ in range(max_chunks):
            rep = self._read_chunk()
            if rep is None:
                timeouts += 1
                if timeouts >= 3:
                    break
                self._send_next(first); first = False
                continue
            timeouts = 0
            stream.extend(rep)
            if all(b == 0xFF for b in rep):
                ff_run += 1
                if ff_run >= 6:          # device is out of data
                    break
            else:
                ff_run = 0
            self._send_next(first); first = False
        return bytes(stream)

    def _read_chunk(self, timeout_ms=1200):
        deadline = time.time() + timeout_ms / 1000.0
        while time.time() < deadline:
            r = self._read(150)
            if r:
                return r
        return None

    def _send_next(self, first):
        tail = _NEXT_FIRST_TAIL if first else (bytes([0, 0, 0]) + os.urandom(4))
        self._write(bytes([CMD_NEXT]) + tail)

    def close(self):
        if self.dev:
            self.lib.hid_close(self.dev); self.dev = None
        self.lib.hid_exit()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def parse_import_stream(stream, divisor=20.0):
    """Decode the raw import byte stream into Recording objects.

    Stream grammar (see PROTOCOL.md):
      0xEF <7 bytes>            import header, ignored
      0xFD <flags> <6B time> <interval>   recording block header
      0xFF                       no/zero data
      else                       12-bit packed samples, 2 per 3 bytes, dB = v / 20

    Faithful port of gymnasty/gm1356's nibble-aligned state machine.
    """
    recordings = []
    cur = None
    data = []
    skip_half = False
    skip_left = 0
    idx = 0

    def aligned(buf):
        if skip_half:
            return [((buf[i] << 4) | (buf[i + 1] >> 4)) & 0xFF for i in range(len(buf) - 1)]
        return list(buf)

    for byte in stream:
        if skip_left > 0:
            skip_left -= 1
            continue
        data.append(byte)
        al = aligned(data)
        mark = al[0]
        if mark == MARK_BLOCK:
            if len(al) < 9:
                continue
            flags = al[1]
            sec, mn, hr, day, mon, yr = (_bcd(x) for x in al[2:8])
            start = datetime(2000 + yr, mon, day, hr, mn, sec)
            f = decode_flags(flags)
            cur = Recording(start=start, interval_s=al[8],
                            weighting=f["weighting"], range=f["range"])
            recordings.append(cur)
            idx = 0
            data = data[9:]
        elif mark == RESP_IMPORT_HDR:
            data = data[1:]
            skip_left = 7
        elif mark == MARK_NO_DATA:
            data = data[1:]
        else:
            if len(al) < 2:
                continue
            if cur is not None:
                cur.samples.append(((al[0] << 4) | (al[1] >> 4)) / divisor)
            data = data[1:]
            if skip_half:
                data = data[1:]
            idx += 1
            skip_half = not skip_half
    return recordings
