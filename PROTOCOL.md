# Benetech GM1356 USB-HID protocol

Reverse-engineered wire protocol for the **Benetech GM1356** digital sound level
meter (also sold under other brands). Covers both live readings *and* — the part
that is essentially undocumented elsewhere — **downloading the onboard recorded
logs**.

Verified on real hardware (macOS, libhidapi): the download decoder below
reproduced two on-device recordings of **16** and **5642** samples exactly.

---

## 1. Device identity & transport

| | |
|---|---|
| USB Vendor ID | `0x64BD` (NATIONS) |
| USB Product ID | `0x74E3` |
| MCU | NATIONS N32G45x (N32G452 family, Cortex-M4) |
| USB class | **HID**, vendor usage page `0xFFA0` |
| Reports | 8-byte, **unnumbered** (no Report ID), one IN + one OUT |

HID report descriptor (decoded): one application collection on vendor usage page
`0xFFA0`, with an 8×8-bit Input report and an 8×8-bit Output report, no Report ID.

All commands are an **8-byte OUT report**; all responses are an **8-byte IN
report**.

> **macOS / libhidapi note:** because the reports are *unnumbered*, `hid_write`
> expects a leading Report-ID byte of `0x00`, so you actually send **9 bytes**
> (`00` + the 8 command bytes). On Linux hidraw the same leading `00` is harmless.
> Also, since hidapi 0.12 the macOS backend opens devices *exclusively* and
> `hid_open` returns `NULL`; call `hid_darwin_set_open_exclusive(0)` first.

---

## 2. Live protocol (already known)

Credit: pvachon, ciembor (`PROTOCOL.md`), dobra-noc, michris, classilla, ebswift.

### 2.1 Capture — request the current reading

OUT: `B3 <id0> <id1> <id2> 00 00 00 00`

Bytes 1–3 are a **"magic id" nonce**. The device **rejects a reused id** (you get
no response) — SoundLAB uses one random id per app session; the safest approach is
a *fresh random* id per request. `00 00 00` works once but gets locked out after a
USB re-enumeration.

IN: 8 bytes — `[value:16][flags:8][unused:40]`

```
dB     = ((byte0 << 8) | byte1) / 10.0
flags  = byte2:
           0x40  FAST (else SLOW)
           0x20  MAX-hold
           0x10  dBC  (else dBA)
           0x0F  range index -> 30-130 / 30-80 / 50-100 / 60-110 / 80-130
bytes 3..7 = 0     (on a clean device — see "gotchas")
```

### 2.2 Configure — set range / weighting / mode

OUT: `56 <flags> 00 00 00 00 00 00`  → IN starts with `C4` (ack)

`flags` byte uses the same bit layout as the response flags byte above
(`0x40` fast, `0x20` max, `0x10` dBC, low nibble = range 0..4).

---

## 3. Download protocol (the new part)

The GM1356 logs measurements to onboard memory in **REC** mode (start/stop on the
device; adjustable record interval; ~4700-sample spec capacity). The PC app
"SoundLAB" can download them — but no open-source *live* tool implements it. The
only prior implementation is [gymnasty/gm1356](https://github.com/gymnasty/gm1356)
(Go); this section documents and verifies that protocol.

### 3.1 Handshake — a pull loop

```
OUT  B5 00 00 00 50 7C 7E 02          # import request
IN   EF ...                           # import header (ignore these 8 bytes)
loop:
    OUT  C4 00 00 00 0A EB 6F 00       # "send next chunk" (first time)
    OUT  C4 00 00 00 <4 random>        #                   (every time after)
    IN   <next 8 bytes of the stream>
until the device returns 0xFF bytes (no more data).
```

The key insight: **each `C4` request clocks out the next 8-byte chunk.** Send one
`C4` after *every* reply. (If you send `B5` and just read, you get only the `EF`
header and nothing else — which is what makes this protocol easy to miss.) The
tails (`50 7C 7E 02`, `0A EB 6F 00`) are SoundLAB nonces captured by gymnasty; the
device treats them as opaque.

### 3.2 Stream grammar

Concatenate every received chunk into one byte stream and parse:

| Lead byte | Meaning | Consume |
|---|---|---|
| `0xEF` | import header | 8 bytes (skip) |
| `0xFD` | **recording block header** | 9 bytes |
| `0xFF` | no / end of data | 1 byte |
| anything else | a packed sample | see §3.4 |

A download contains **one `0xFD` block per recording**, back to back.

### 3.3 Block header (9 bytes)

```
FD  <flags>  <sec> <min> <hour> <day> <month> <year>  <interval_seconds>
```

* `flags` — same bit layout as the live flags byte (weighting / range).
* The 6 time bytes are **"hex-looks-like-decimal"** (a.k.a. BCD): byte `0x21` → 21.
  Order is **sec, min, hour, day, month, year**; year is `20YY`.
* `interval_seconds` — spacing between samples in this recording.

Each sample's timestamp = `start + interval × sample_index`.

**Worked example** — header `FD 40 13 40 07 21 06 26 01`:
flags `0x40` = fast/dBA/range 30-130; time = sec 13, min 40, hour 07, day 21,
month 06, year 26 → **2026-06-21 07:40:13**; interval `0x01` = 1 s.

### 3.4 Samples — 12-bit packed, 2 per 3 bytes

Samples are **12-bit values packed two-per-three-bytes** (nibble-aligned), so
they alternate between byte-aligned and half-byte-aligned. Decode each 12-bit
value `v` and:

```
dB = v / 20.0
```

> **Why /20 and not /10?** The live reading is 16-bit deci-dB (`/10`). Stored
> samples are 12-bit and use `/20`. Confirmed empirically: on a 30–130 dB range
> recording, `/10` produces values up to 154 dB (impossible — above the meter's
> 130 dB ceiling), while `/20` yields a clean 33–77 dBA. So `/20` is correct.

A correct streaming decoder (matching gymnasty's nibble bookkeeping) is in
[`gm1356.py`](gm1356.py) → `parse_import_stream()`; it alternates a `skip_half`
flag and realigns the byte buffer by 4 bits between samples.

---

## 4. Gotchas (things that cost real debugging time)

* **Magic-id lockout.** Reusing the capture nonce (incl. all-zero) stops working
  after a re-enumeration. Use a fresh random nonce per `B3`.
* **Drain the input queue.** Stale IN reports sit in the host HID queue; if you
  don't drain before reading, you'll attribute an old reply to a new command and
  see "phantom" responses. Drain (read with a short timeout until empty) first.
* **You must send `C4` to advance the download.** Bare reads after `B5` return
  only the `EF` header.
* **Latch behaviour while probing.** Poking unknown opcodes (`0xB6`..) makes the
  firmware echo a single latched buffer for a whole opcode band and leak it into
  bytes 3–7 of later live replies until you power-cycle. Those "opcodes" aren't
  real commands — they're re-reads of one internal buffer (often a stale import
  chunk). Don't be fooled into thinking each is a distinct command.
* **Occasional USB re-enumeration.** The meter sometimes drops and re-enumerates
  under heavy command traffic; just reopen.

## 5. Safety

**Erase ("CLR") is a front-panel-only operation** (hold the AC/CLEAR key on the
device until `CLR` shows). There is no erase button in SoundLAB and no known USB
erase command, so reading/importing over USB cannot wipe your recordings.

---

## Credits

* Live protocol: pvachon, ciembor, dobra-noc, michris, classilla, Troy Simpson
  (ebswift), Andy Reischle (areresearch).
* Download/import protocol: **[gymnasty/gm1356](https://github.com/gymnasty/gm1356)** —
  this repo is an independent, documented Python port + verification of it.
