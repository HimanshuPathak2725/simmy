# Simmy Wire Protocol (v1)

`simmy-protocol.v1.json` is the JSON Schema (Draft 2020-12) defining the Protocol v1 message contract between Simmy's brain and its desktop host / clients.

## Transports

- **Default in-process transport (v0.3+):** By default, Simmy's desktop host (`simmy.win_host`) runs Protocol v1 directly in-process over zero-port `InProcessTransport` (paired with WebView2's `window.chrome.webview.postMessage` bridge) with no local TCP port opened.
- **Optional loopback WebSocket transport:** Passing `--server` to `simmy.win_host` (or running `simmy serve`) exposes the same Protocol v1 contract over a strictly loopback WebSocket endpoint at `ws://127.0.0.1:8765/v1/session` (also used by `--edge-fallback` and external local clients).

## Frame Format

- **Text frames / JSON messages:** JSON envelopes validated against `simmy-protocol.v1.json`.
- **Binary frames:** 13-byte big-endian header (`>BdI`: `kind:uint8`, `ts:float64`, `seq:uint32`) followed by JPEG screen frames (`kind=1`) or 24 kHz mono PCM16 audio (`kind=2` mic in, `kind=3` voice out).
- **Verification:** `pytest tests/test_protocol_spec.py` verifies that the schema is valid, all examples validate, and the Python brain emits and receives the exact event set declared in the spec.
