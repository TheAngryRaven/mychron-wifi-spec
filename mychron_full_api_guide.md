# AiM MyChron Wi-Fi Protocol — Full API Guide

**Version 1.1** · verified against **Race Studio 3** ⇄ **MyChron 5S 2T** hardware (ESP32, USA region, 2T, no IMU).

Reverse-engineered from three Race Studio 3 packet captures (cold connect/refresh; settings
read+write; track-DB reads; logo upload; device-info). Everything here is pure observation of
traffic between devices on a network the owner controls — for **interoperability**. Confidence is
tagged per item: `[C]` confirmed (validated byte-for-byte against capture) · `[I]` inferred
(strongly implied, not proven) · `[?]` open/TODO.

> **What's new in 1.1:** the chunked transfer is now confirmed byte-for-byte (a 337,664-byte file
> replays through the reference client and reproduces RS3's exact ACK sequence). The **write/upload**
> path, the **settings read (CSV schema) and write (key=value records)**, the **directory** and
> **counter** ops, and the **device-info clock handshake** are all decoded from real frames.

---

## 1. Transport `[C]`

| | |
|---|---|
| Link | Device is a **Wi-Fi access point**; gateway **10.0.0.1**, client (PC) **10.0.0.2**. SSID `MyChron5 ID <serial>`. AP mode ⇒ the device is always the gateway, so there is **no discovery step** — talk to `.1`. |
| Control + data | **TCP :2000** — one long-lived connection multiplexes everything: handshake, device-info, file list, reads, writes, settings. RS3 opened 3 sequential connections in the capture (one per "page"), but a single persistent socket works fine. |
| Keepalive / status | **UDP :36002** — PC sends ASCII `aim-ka` (6 bytes) ~every 1.1 s; device replies a **236-byte** status blob (`ec 00 00 00 …`, `0xEC`=236=length). |

**Reliability gotchas (both real, both bit the author):**
- *Windows mangles the interface.* The "constant disconnect" was Windows juggling routes/IPs across adapters, **not** the protocol. Pin the adapter / disable other interfaces; confirm a `10.0.0.x` address before connecting, and close Race Studio (it holds the single :2000 socket).
- *The device hangs silently.* It can stop servicing the socket mid-session with **no FIN/RST** — a zombie half-open connection. A stalled `aim-ka` reply is the earliest signal. Use a read timeout + keepalive watchdog and reconnect on stall.

---

## 2. Frame format `[C]`

Every TCP :2000 message is one ASCII-delimited envelope:

```
<h | TAG(4) | LEN(uint32 LE) | FLAG(uint8) | >   header  (12 bytes)
PAYLOAD[LEN]                                      body
<  | TAG(4) | CKSUM(uint16 LE) | >                trailer (8 bytes)
```

- `TAG` — 4-char ASCII type id (§3). `LEN` — payload length, little-endian.
- `FLAG` — 1 byte; `0x00` in every observed frame. `[?]`
- `CKSUM` — **(sum of all payload bytes) & 0xFFFF**, little-endian. Verified on every frame in the capture (PC→device *and* device→PC).

**Worked example** (HELLO):
```
3c 68 53 54 43 50 | 08 00 00 00 | 00 | 3e      <h STCP len=8 flag=0 >
00 00 00 00 06 08 00 00                          payload
3c 53 54 43 50 | 0e 00 | 3e                      < STCP cksum=0x000e >   (Σ payload = 0x0e ✓)
```

The same envelope **nests** inside payloads: the XRK file format (tags `CNF`/`CHS`/`CDE`) and the
device-info bundle (tags `iMST`/`iHW `/…) both use it. One parser works at every level.

---

## 3. Channels / tags `[C]`

| Tag | Direction | Role |
|-----|-----------|------|
| `STNC` | PC → device | **commands** (opcode + sub-code + optional path/arg) |
| `STCP` | both | control frames, transfer ACKs, and **all bulk data** — responses *and* uploads |

---

## 4. Connection lifecycle `[C]`

1. TCP connect to `10.0.0.1:2000`.
2. PC → **HELLO** (`STCP`, payload `00 00 00 00 06 08 00 00`, opcode `0x0806`); device → `STCP` `…06 09…` (`0x0906`). Single 8-byte reply.
3. RS3 then pulls the **device-info bundle** (§9) and starts the `aim-ka` keepalive in parallel.
4. Issue commands (§5–§8).

---

## 5. The universal transfer — **READ** `[C]`

**This is the core mechanism.** File reads, the session list, and the device-info bundle all use it.
Data streams in chunks; the PC drives the transfer by ACK-ing the running byte offset.

```
PC  -> command (STNC: op/sub [+ path])
DEV -> header frame #1   (64 B; echoes the command/arg, size field = 0)
       [device-info only: PC sends a 68 B clock frame here, device replies a 4 B ack — see §9]
DEV -> header frame #2   (64 B; TOTAL payload size at body offset 16, u32 LE)
loop until `total` data bytes received:
    PC  -> ACK (STCP, 4-byte payload = running data-byte offset; first ACK = 0)
    DEV -> chunk (STCP):  body = [4-byte offset prefix][<= 65472 data bytes]
```

- **Chunk data caps at 65472 bytes** (`0xFFC0`); the chunk *frame* is that + the 4-byte prefix (65476).
- **Each ACK = total data bytes received so far** = the offset of the next chunk. After the final
  (partial) chunk, `len(data) == total`, so the PC sends **no** further ACK and moves on.
- The 4-byte prefix on each chunk equals its file offset — use it to place/verify data.

**Worked example — `READ 0:/tkk/al.ria` (337,664-byte file), straight from the capture:**
```
header#2 size = 0x00052700 = 337,664
PC ACK 0       -> chunk @0        frame len 65476  (65,472 data)
PC ACK 65472   -> chunk @65472    frame len 65476
PC ACK 130944  -> chunk @130944   frame len 65476
PC ACK 196416  -> chunk @196416   frame len 65476
PC ACK 261888  -> chunk @261888   frame len 65476
PC ACK 327360  -> chunk @327360   frame len 10308  (10,304 data)  -> total reached, done
```
Files ≤ 65,472 bytes (the session list, small configs) are a single chunk: header×2 → ACK 0 → one chunk.

> **This is the download bug.** A client that sends one ACK and reads one chunk truncates anything
> over 65,472 bytes → `zlib error: incomplete or truncated stream`. The fix is the full ACK/chunk
> loop above. Validated: replaying the captured al.ria stream through the reference client (`v3`)
> reassembles all 337,664 bytes and emits the exact ACK sequence RS3 sent.

---

## 6. The universal transfer — **WRITE / upload** `[C]` sequence

The mirror of READ. Observed end-to-end uploading a boot logo (`splash.bmp`, 2,110 bytes):

```
PC  -> WRITE command (STNC: op 0x0001 / sub 0x0004, arg16 = file size,
                      path = the ".N" STAGING dir, e.g. 0:/lgo.N/splash.bmp)
DEV -> header frame (64 B; size echoed at offset 16)
PC  -> data chunk (STCP): body = [4-byte offset][file bytes]      (here one 2,114-byte frame: "BM" bitmap)
DEV -> ACK (4 bytes)
DEV -> completion header (64 B, size 0)
PC  -> FINALIZE (STNC: op 0x0101 / sub 0x0006)     -> commits staging ".N" copy to the live path
PC  -> COMMIT   (STNC: op 0x0009 / sub 0x0000)     -> applies/persists
```

- Writes always target the **`.N` staging path**. Every filesystem entry exposes both `path` and
  `path.N` (§10); you write to `.N`, then FINALIZE swaps it live. This is what makes config edits atomic.
- Single-chunk upload is confirmed `[C]`. Large/multi-chunk uploads aren't in the capture but
  mirror the read loop (PC streams `[offset][data]`, device ACKs each) `[I]`.
- **A bad write can corrupt device config** — exercise care; keep the original `.N`/live distinction intact.

---

## 7. Command catalog

Command = `(opcode / sub-code)` at STNC body offsets 8 and 10 (both u16 LE). The **sub-code is a
family**, the **opcode is the operation** — a useful model for predicting commands.

### Family `sub = 0x0004` — filesystem
| op / sub | operation | Conf |
|----------|-----------|:----:|
| 0x0002 / 0x0004 | **READ file** by path (chunked, §5) | `[C]` |
| 0x0001 / 0x0004 | **WRITE file** (upload to `.N`; arg16 = size, §6) | `[C]` |
| 0x0005 / 0x0004 | **directory op** on a dir path (`0:/tkk` → 526-byte listing) | `[I]` |
| 0x0006 / 0x0004 | file stat / reset-to-default (splash; returned headers only / "already set") | `[I]` |
| 0x0140 / 0x0004 | descriptor op, carries a category string in the path (`,prdtrl`) → 17-byte reply | `[I]` |
| 0x0019 / 0x0004 | **counter / enumeration START** (§15) | `[C]` seq |
| 0x001a / 0x0004 | **counter / enumeration TICK** (fired ~110× = session count) | `[C]` seq |

### Family `sub = 0x0002` — config / status reads
| op / sub | notes | Conf |
|----------|-------|:----:|
| 0x0024 / 0x0002 | **LIST sessions** → CSV (§11) | `[C]` |
| 0x0003 / 0x0002 | **READ STATUS** → small `<hiMST…>` snapshot (≈358 B) (§16) | `[C]` |
| 0x0053 / 0x0002 | status poll → tiny reply (12 B, `kkk…` sentinel) | `[C]` obs |
| 0x0002 / 0x0002 | binary config blob (≈8.7 KB; `System`/`Usr…` records, §14) | `[C]` obs |
| 0x0008 / 0x0002 | binary config blob (≈1.8 KB) | `[C]` obs |
| 0x0051 / 0x0002 | config query; arg carries `ff ff ff ff` | `[I]` |

### Family `sub = 0x0006` — settings
| op / sub | notes | Conf |
|----------|-------|:----:|
| 0x0023 / 0x0006 | **READ settings** → CSV schema `GRP,KEY,TXT,TYPE,VAL,DEF,VALS` (§13) | `[C]` |
| 0x0027 / 0x0006 | **WRITE settings** (arg16 = record length; PC pushes `key=value\|` records, §13) | `[C]` |
| 0x0024 / 0x0006, 0x0028 / 0x0006, 0x0101 / 0x0006 | settings page ops / upload FINALIZE | `[I]` |

### Family `sub = 0x0001` — device info / live
| op / sub | notes | Conf |
|----------|-------|:----:|
| 0x0010 / 0x0001 | **device-info bundle** (arg16 = 0x40, §9) | `[C]` |
| 0x0006 / 0x0001 | online/refresh variant, paired with device-info at connect | `[I]` |

### Family `sub = 0x0000` — commit
| op / sub | notes | Conf |
|----------|-------|:----:|
| 0x0009 / 0x0000 | **COMMIT** — apply/persist staged changes (after writes) | `[C]` seq |

**STNC body layout** (64 bytes): `[0:8]` zero · `[8:10]` opcode u16 · `[10:12]` sub-code u16 ·
`[16:20]` arg16 (0x40 for device-info; file size for writes; else 0) · `[24]` = 0x01 ·
`[32:]` path, NUL-padded, `volume:/dir/name`.

The recurring **68-byte clock frame** (`STCP`) carries the current date/time as u32 fields
(year @ payload offset 12, month @16, day @20, hour @24, minute @28; year repeats @44). Sent during
the device-info wakeup. `[C]` structure.

---

## 8. (reserved)

---

## 9. Device-info bundle — `<hiM…>` `[C]`

Returned by `0x0010 / 0x0001` (arg16 = 0x40). The device-info read uses the §5 transfer but with a
**clock handshake spliced between the two headers**:

```
PC  -> STNC device-info (arg16 = 0x40)
DEV -> header #1 (64 B, echoes arg = 0x40)
PC  -> clock frame (68 B, current date/time)
DEV -> 4-byte ack
DEV -> header #2 (64 B, total size)
PC  -> ACK 0
DEV -> bundle chunk  (4-byte prefix + nested <h iXXX> sub-frames)
```

Sub-frames (`i` = info):

| Sub-frame | Contents |
|-----------|----------|
| `iMST` | master / identity (`idn`) |
| `iHW ` | **hardware string**: `WiFi=ESP32 \| Reg=usa \| Var=2T \| NoIMU \| Led=PI33TB` |
| `iUSR` | session fields: `device=`, `pilota=`, `veicolo=`, `campionato=`, `venue_type=`, `desired_racem=`, `vehicle_type=` |
| `iPTH` | **filesystem map** (§10) |
| `iLCK` | lock state `[?]` |
| `iSST` | status `[?]` |
| `iLTS` | last session `[?]` |
| `iPRL` | peripheral / live-value list `[?]` — **likely the real-time channel values; top decode priority** |

---

## 10. Filesystem layout `[C]`

Two volumes; every entry exposes a live path **and** a `.N` staging/commit path (writes go to `.N`, §6):

| Volume | Contents |
|--------|----------|
| `0:` | device system & config storage |
| `1:` | recorded data (`/mem`, `/logs`) |

**Full map** (from `iPTH`, live device):
```
media          0:/             settings       0:/set          splash         0:/lgo
channels       0:/ch           overlay        0:/ov           can1stream     0:/cn1
can2stream     0:/cn2          can1stcrip     0:/cn1          can2stcrip     0:/cn2
kline1stream   0:/kl1          rs232_1stream  0:/rs1          mathchannels   0:/mth
smarty         0:/smc          shiftlights    0:/shf          leds           0:/led
outputs        0:/out          messages       0:/msg          popups         0:/pop
dsplmeas       0:/dsm          tracks         0:/gps          tkk            0:/tkk
canoutput1     0:/cno1         canoutss3      0:/smc3         software       0:/sw
eventuals      0:/vev          expansions     0:/e            expansions_fw  0:/es
generalpar     0:/par          font           0:/font         languages      0:/lang
outcmd         0:/cmdo         pwr_outs       0:/pwro         multicfgs      0:/c
demo           0:/demo         prdtrl         0:/prdtrl       sys            0:/sys
recorded       1:/mem          logs           1:/logs         lapinfo        1:/mem/linfo
dwnsm          1:/mem/dwnsm
```
Notable files seen: `0:/lgo/splash.bmp` (boot logo), `0:/chgrps.jsn` (channel groups, JSON),
`0:/tkk/*.ria` + `*.idx` (track database — the "track-zip" system), `0:/prdtrl/todaybst.cfx`
(today's best / predictive), `1:/mem/a_NNNN.xrz` (sessions).

---

## 11. Session list — `0x0024 / 0x0002` `[C]`

Read like any file (§5; the CSV is a single chunk for ~110 sessions ≈ 13 KB). Body = 4-byte prefix +
**CSV** (CRLF rows):
`name, size, date, hour, nlap, nbest, best, pilota, track_name, veicolo, campionato, venue_type, mode, trk, …`

| Field | Meaning |
|-------|---------|
| name | `a_NNNN.xrz` (sequential) |
| size | **compressed** on-disk bytes (inflate for true sample count) |
| date / hour | `DD/MM/YYYY` / `HH:MM:SS` |
| nlap / nbest / best | lap count / best-lap index / best-lap time |
| pilota / veicolo / campionato | driver / vehicle / championship (Italian) |
| track_name | e.g. `Orlando K FL` |

---

## 12. Session download `[C]`

`READ 1:/mem/a_NNNN.xrz` (chunked per §5) → body = **zlib** stream (`78 01`). `zlib.decompress()` →
**XRK** (`<hCNF…><hCHS…>`) → libxrk. `.xrz` = XRK-zipped; the listing `size` is the compressed length.
Sessions over 65,472 compressed bytes chunk — handle the full transfer (this is exactly where a
single-chunk reader fails).

---

## 13. Settings — read schema + write `[C]`

**READ — `0x0023 / 0x0006`** returns the device's settings as **CSV** (single chunk, ~1.3 KB):

```
GRP,KEY,TXT,TYPE,VAL,DEF,VALS
Date Time,tm_dfmt,Date Format,e,MM/DD/YY,MM/DD/YY,MM/DD/YY,DD/MM/YY,YY/MM/DD,
Date Time,tm_tfmt,Time Format,e,12H,12H,24H,12H,
Configuration,wifi_pwr,WiFI Power Mode,e,ON,AUTO,OFF,ON,AUTO,
Display,bkl_col,Backlight Color,e,WHITE,...,
Display,bkl_nv,Night Vision,e,AUTO,AUTO,AUTO,OFF,ON,
```

| Column | Meaning |
|--------|---------|
| GRP | setting group (`Date Time`, `Configuration`, `Display`, `Predictive Time`, …) |
| KEY | machine key (`tm_dfmt`, `wifi_pwr`, `bkl_col`, …) — this is what you write |
| TXT | human label |
| TYPE | value type (`e` = enum) |
| VAL | **current** value |
| DEF | default value |
| VALS | allowed values (comma-separated) |

**WRITE — `0x0027 / 0x0006`** (arg16 = record-block length). The PC then uploads a `key=value`
record block (`[4-byte offset][records]`), each field terminated by `|` then newline. Device ACKs;
finish with **COMMIT `0x0009 / 0x0000`**. Two real blocks from the capture:

```
op 0x0027 arg=0x55 (85 B):  device=|\npilota=|\nveicolo=|\ncampionato=|\nvenue_type=|\ndesired_racem=|\nvehicle_type=|\n
op 0x0027 arg=0x35 (53 B):  wifi_pwr=ON|\nwf_ssid=|\nwf_pwd=|\nwf_apw=|\nwf_mode=ap|\n
```
So `wifi_pwr=ON|` sets that key to `ON`; `pilota=|` sets an empty value. Read `0x0023` first to learn
the keys, current values and allowed options, then write the ones you want with `0x0027`. `[C]`

---

## 14. Binary config blobs `[C]` obs / `[?]` layout

Separate from the CSV settings: `0x0002/0x0002` and `0x0008/0x0002` return **binary records** with
ASCII section labels — `System`, `Usr 1`, `Usr 2`, … (system settings + user/profile slots),
fixed-width with embedded length fields. There are also large **JSON** blobs (e.g. channel config,
`<hM…>` with `MClk…`). Full record layout is `[?]` — these back RS3's lower-level config pages and
aren't needed for list/read/download.

---

## 15. The "counter" enumeration — `0x0019` + `0x001a / 0x0004` `[C]` seq / `[I]` purpose

RS3 fires one `0x0019/0x0004` (START), then a long run of `0x001a/0x0004` (TICK) — observed ~110
times, matching the session count. Each returns a 64-byte status frame with size 0 (no data payload),
so it's a poll/progress loop (RS3 shows a "counter" while it works), not a data transfer. Likely
per-session lap-info indexing (cf. `1:/mem/linfo`). Not required for the core read/list/download flow.

---

## 16. Status polls — `0x0003 / 0x0002` `[C]`

`0x0003/0x0002` returns a small `<hiMST…>` snapshot (≈358 B) — a mini device-info/status. `0x0053/0x0002`
returns a 12-byte sentinel (`kkk…`). RS3 polls these pairs repeatedly to keep the UI live; a plugin
doesn't need to imitate the cadence.

---

## 17. Keepalive / status — UDP :36002 `[C]` string / `[?]` payload

PC → `aim-ka` (6 bytes) ~every 1.1 s; device → **236-byte** status blob (`ec 00 00 00 02 00 00 00 …`,
`0xEC`=236=length). Keeps the session alive; a stalled reply is the earliest hang signal. Field layout `[?]`.

---

## 18. Disconnection / hang behavior `[C]`

The device can go **silent mid-session with no FIN/RST**, leaving a zombie half-open socket. Plan for it:
per-request **read timeout/watchdog** (never block forever), treat timeout/stall as *device hung →
close + reconnect*, keep the `aim-ka` cadence running (its stall is the early warning), and re-`HELLO`
+ re-issue after reconnect. The author's "constant disconnect" was a Windows multi-adapter/IP routing
issue, not the protocol — pin the adapter and confirm a `10.0.0.x` address first.

---

## 19. Reference client — `mychron_wifi.py` (v3) `[C]`

Stdlib only. Implements & validated against capture: frame codec + checksum, programmatic command
builder (`build_stnc`), HELLO + `device_info()` (clock handshake + bundle parse), UDP keepalive +
hang watchdog, and the **unified chunked transfer** for `read_file()` / `list_sessions()` /
`fetch_session()`. The al.ria replay confirms multi-chunk reassembly and byte-exact ACKs.

```
python mychron_wifi.py info                       # hardware + filesystem map
python mychron_wifi.py list                        # recorded sessions
python mychron_wifi.py get  a_0217.xrz -o out.xrk  # download + inflate (multi-chunk safe)
python mychron_wifi.py read 0:/chgrps.jsn -o ch.json
```

Write/upload (§6) and settings-write (§13) are decoded but **not** wired into the client yet (write
ops can corrupt device config — add deliberately).

---

## 20. Open questions / TODO

1. **`iPRL` sub-frame** — decode live channel values; turns this from a downloader into a live source. *Priority.*
2. **Multi-chunk WRITE** — confirm the upload loop for files > 65,472 B (offset-prefixed chunks, per-chunk ACK).
3. **Binary config records** (§14) + the JSON channel-config schema.
4. Exact semantics of `0x0019/0x001a` (counter), `0x0005/0x0004` (dir), `0x0140/0x0004` (descriptor), `0x0006/0x0001`.
5. **UDP :36002** 236-byte status layout; the clock frame's trailing fields (offset 32+); the header **FLAG** byte.
6. Track database (`0:/tkk/*.ria/.idx`) internal format — the "track-zip" system (deferred).
7. Reconnect/resume semantics after a hang.

---

## 21. Appendix — validated command frames (hex)

```
HELLO            3c685354435008000000003e00000000060800003c535443500e003e
ACK / offset 0   3c685354435004000000003e000000003c5354435000003e
ACK / offset N   <hSTCP 04 00 00 00 00>  [N as u32 LE]  <STCP cksum>

READ   0x0002/0x0004 + path           LIST     0x0024/0x0002
WRITE  0x0001/0x0004 + .N path (arg=size)       DEVINFO  0x0010/0x0001 (arg16=0x40)
SET-RD 0x0023/0x0006                  SET-WR   0x0027/0x0006 (arg=len) + key=value| records
FINAL  0x0101/0x0006                  COMMIT   0x0009/0x0000
```