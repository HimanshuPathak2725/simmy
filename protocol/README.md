# Simmy Wire Protocol (v1)

`simmy-protocol.v1.json` is the JSON Schema (Draft 2020-12) defining the WebSocket wire protocol between Simmy's local loopback brain (`ws://127.0.0.1:8765/v1/session`) and its desktop host / clients.

- **Text frames:** JSON envelopes validated against `simmy-protocol.v1.json`.
- **Binary frames:** 13-byte big-endian header (`>BdI`: `kind:uint8`, `ts:float64`, `seq:uint32`) followed by JPEG screen frames (`kind=1`) or 24 kHz mono PCM16 audio (`kind=2` mic in, `kind=3` voice out).
- **Verification:** `pytest tests/test_protocol_spec.py` verifies that the schema is valid, all examples validate, and the Python brain emits and receives the exact event set declared in the spec.
