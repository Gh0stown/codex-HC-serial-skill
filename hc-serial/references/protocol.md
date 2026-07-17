# HC car Agent protocol

## Known link

- Bluetooth name: `TEST`
- Windows SPP port: `COM19`
- UART settings: `9600 8N1`
- Firmware packet terminator: `FE`
- Agent version bundled with this Skill: `1.3.0`
- Default response idle window: `1.5 s`
- Default persistent keepalive: read-only `DD FE` after `10 s` idle

Treat these as the current car defaults, not universal HC-06 defaults. Recheck Windows port assignment after re-pairing.

## Persistent JSONL actions

Send one object per line. The response echoes `id`.

```json
{"id":"q1","action":"command","name":"query"}
{"id":"s1","action":"command","name":"stop"}
{"id":"raw1","action":"send","hex":"DD FE","wait":4,"idle":1.5}
{"id":"listen1","action":"listen","wait":10}
{"id":"status1","action":"status"}
{"id":"reconnect1","action":"reconnect"}
{"id":"ka10","action":"keepalive","interval":10}
{"id":"bye","action":"exit"}
```

`query` may include `"retries": 2`, `"same_link_retries": 1`, and `"retry_delay": 0.5`. The first empty query is retried on the same link; repeated empties or write errors trigger reconnect. Do not add retries to commands that alter state.

Successful keepalives are silent. A keepalive that retries, reconnects, recovers a suspect link, or fails emits an unsolicited `event: "keepalive"` line without a request `id`. Always correlate normal responses by `id`.

## Built-in firmware commands

| Name | HEX | Effect |
|---|---|---|
| `query` | `DD FE` | Query parameters and state |
| `start` | `EE FE` | Start car |
| `stop` | `FF FE` | Stop car |
| `circle-up` | `88 FE` | Target laps +1 |
| `circle-down` | `99 FE` | Target laps -1 |
| `kp-up` | `00 FE` | Kp +0.1 |
| `kp-down` | `11 FE` | Kp -0.1 |
| `kd-up` | `44 FE` | Kd +0.1 |
| `kd-down` | `55 FE` | Kd -0.1 |
| `base-up` | `22 FE` | Base +1 |
| `base-down` | `33 FE` | Base -1 |
| `kslow-up` | `66 FE` | Kslow +0.1 |
| `kslow-down` | `77 FE` | Kslow -0.1 or disable |

## Response interpretation

- `ok: true`: the Agent operation completed, not necessarily that the MCU acted.
- `connected: true`: the process currently owns an open serial connection.
- `connection_count`: number of serial connections established by this process. It should remain stable during a healthy persistent session.
- `link_state`: `healthy` means a reply was received; `unverified` means a write-only command has not yet been confirmed; `suspect` means an expected reply was empty.
- `reply_received`: distinguishes a real firmware reply from bytes merely accepted by Windows.
- `attempt_count`: number of attempts made for this request. Values above 1 should occur only for safe queries.
- `tx_bytes`: bytes handed to the serial driver.
- `rx_bytes`, `rx_hex`, `rx_text`: accumulated response until the idle timeout or total wait expires.

If a multi-line query is cut off, increase request `wait` and `idle` before changing firmware. Preserve the HEX response to distinguish transport splitting from text-decoding problems.

## Failure handling

- `PermissionError`: another program owns COM19. Release it; do not start a second Agent.
- Windows error 121 or signal-light timeout: module may be unpowered, SPP may still be settling, or Windows may have a stale Bluetooth serial state. Check power first, then use one `reconnect` or a safe query.
- Empty query response: allow one retry on the same connection. Only repeated empties or write timeout should rebuild SPP. Exhausted retries return `NoReply` rather than a false success.
- Bluetooth headset coexistence: simultaneous audio and RFCOMM are normally supported, but active A2DP/HFP traffic can expose radio, driver, range, or 2.4 GHz congestion weaknesses. Compare with the headset disconnected before blaming the command protocol.
- `AD FE` currently has no firmware reply. If a later `query` succeeds on the same connection, classify this as unsupported or silent firmware behavior, not Bluetooth link loss.
- Garbled text with plausible HEX: keep `rx_hex`, then test the firmware's actual text encoding.
