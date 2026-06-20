# MyChron Wi-Fi Tools

Reverse-engineered tooling for the **AiM MyChron 5S 2T** racing data logger's
Wi-Fi protocol — a documented spec plus a working Python client that lists and
downloads recorded sessions over the device's built-in Wi-Fi access point.

The protocol was worked out purely by observing **Race Studio 3 ⇄ device**
traffic on a network the owner controls, for **interoperability**. No firmware,
keys, or proprietary code are included.

> ⚠️ **Work in progress.** This started as a way to **list and download session
> data** over Wi-Fi — that path works today. Other areas of the protocol
> (writes, live channel values) are documented in the spec but not all wired
> into the client yet.

## What's here

| File | Description |
|------|-------------|
| `mychron_full_api_guide.md` | Full protocol spec — transport, frame format, command catalog, the chunked transfer mechanism. Every item is confidence-tagged: `[C]` confirmed byte-for-byte against a capture, `[I]` inferred, `[?]` open. |
| `mychron_wifi.py` | Reference client (v3). Pure Python standard library, no dependencies. |
| `a_0217.xrk` | Example session, downloaded and decompressed by the client. |

## How it works (the short version)

The MyChron is its own Wi-Fi access point (gateway `10.0.0.1`). A single
long-lived **TCP** socket on port `2000` multiplexes everything through an
ASCII-delimited frame envelope, while a **UDP** keepalive on `36002` holds the
session open. Bulk reads stream in ≤64 KB chunks that the client drives by
ACK-ing the running byte offset. Sessions arrive as zlib-compressed `.xrz`,
which inflate to AiM `.xrk` files.

See [`mychron_full_api_guide.md`](mychron_full_api_guide.md) for the complete protocol.

## Connecting to the device

The MyChron's Wi-Fi runs on an ESP32, and its network stack is a bit
unstable — a **static IPv4** address is far more reliable than DHCP. To connect:

1. On the logger, check its Wi-Fi address under **Menu > Wi-Fi**.
2. Join its access point (`MyChron5 ID <serial>`).
3. Manually set your computer's IPv4 (for that adapter) to the device's subnet.
   If the logger shows **`10.0.0.1`**, use:
   - **IP address:** `10.0.0.2` — any `10.0.0.X` other than the device's own
   - **Subnet mask:** `255.255.0.0`
   - **Gateway:** `10.0.0.1` (the device)
4. Confirm you actually hold a `10.0.0.x` address, and close Race Studio — it
   holds the single TCP socket the device allows.

Pin or disable other network adapters so the OS doesn't shuffle routes
mid-session. If the device goes silent (the ESP32 stack does this), the client
reports it via its keepalive watchdog — power-cycle the unit and retry.

## Usage

Once you're connected:

```sh
python mychron_wifi.py info                          # hardware + filesystem map
python mychron_wifi.py list                          # list recorded sessions
python mychron_wifi.py get  a_0217.xrz -o out.xrk    # download + inflate a session
python mychron_wifi.py read 0:/chgrps.jsn -o ch.json # read any file by volume:/path
```

Requires Python 3 (standard library only).

## Status

**Working:** connect/handshake, device info, session list, and chunked file
download (multi-chunk safe — the v3 fix for the truncation bug).

**Decoded but not yet wired in:** file and settings **writes** (these can
corrupt device config, so they'll be added deliberately) and live channel
values (`iPRL`). See the TODO list at the end of the spec.

## Hardware

Verified against a MyChron 5S 2T (ESP32, USA region, 2T, no IMU) driving
Race Studio 3. Other AiM units on the same Wi-Fi stack may work but are
untested.

## License

[GPL-3.0-or-later](LICENSE).

Copyright (C) 2026 TheAngryRaven.

This tooling is for interoperability with hardware you own. *AiM*, *MyChron*,
and *Race Studio* are trademarks of their respective owners; this project is
not affiliated with or endorsed by AiM Tech.
