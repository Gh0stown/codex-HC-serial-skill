---
name: hc-serial
description: Control and debug the user's HC-06 or HC-05 Bluetooth serial car through a persistent Windows SPP COM session using the bundled JSONL Agent. Use when Codex needs to connect to COM19 or another paired HC Bluetooth COM port, query car status, send start or stop commands, tune Kp/Kd/Base/Kslow or target laps, listen for UART output, diagnose SPP connection failures, or avoid repeatedly opening and closing the serial port during car debugging.
---

# Control HC Car Serial

Use the bundled `scripts/hc_serial_agent.py` as the only serial owner. Prefer its persistent `serve` mode for interactive debugging.

## Establish the session

1. Confirm the car and HC module are powered. If the user says they are off, do not attempt a real COM connection.
2. Ensure the GUI serial assistant and other serial tools have released the target port.
3. Default to `COM19`, Bluetooth device `TEST`, and `9600 8N1` for this car unless current evidence says otherwise.
4. Run `python "<skill-dir>/scripts/hc_serial_agent.py" ports` if the port is uncertain.
5. Start one long-lived process:

```powershell
python "<skill-dir>/scripts/hc_serial_agent.py" serve --port COM19 --baud 9600 --wait 4 --idle 1.5 --keepalive 10
```

Start it with a short yield and retain the returned process/session ID. Read the initial JSON `ready` event before sending requests. A brief change between blinking and steady HC LED during this first SPP connection is normal.

If `ready.connected` is false, report the exact error and leave the process available for a later `reconnect` or query. Do not send state-changing requests while disconnected.

## Exchange requests

Write exactly one compact JSON object plus a newline to the running process, then inspect its response before deciding the next request. Use unique `id` values.

Match responses by `id`. A keepalive recovery or failure can emit an unsolicited `event: "keepalive"` object without an `id`; handle that event, then continue waiting for the requested response.

Always begin a live debugging session with the read-only query:

```json
{"id":"q1","action":"command","name":"query"}
```

Treat `ok`, `connected`, `link_state`, `reply_received`, `tx_bytes`, `rx_bytes`, `rx_hex`, `rx_text`, `attempt_count`, and `connection_count` as evidence. `tx_bytes > 0` only means Windows accepted the bytes; it does not prove the MCU executed them.

Read [references/protocol.md](references/protocol.md) before sending tuning commands, arbitrary HEX/text, or handling nontrivial errors.

## Preserve connection and safety

- Keep the same process alive across queries and tuning steps. Confirm `connection_count` stays unchanged during ordinary requests.
- Keep the default 10-second read-only keepalive for long idle sessions. Disable it with `{"action":"keepalive","interval":0}` only when testing idle behavior or when the user requests no background traffic.
- Let the Agent retry the first empty query on the current link. Reconnect only after repeated empty replies or a write error; inspect `attempts[].next_action` to distinguish both paths.
- Never run the GUI and the Agent against the same COM port simultaneously.
- Never automatically replay `start`, `stop`, tuning, lap-count, or arbitrary `send` operations after a timeout. The Agent only retries `query` automatically.
- Require an explicit user request or clear existing authorization before `start`. Confirm the car cannot leave the work area or cause injury.
- Change one parameter by one step, then query and report the observed state before another change.
- Do not infer success from Bluetooth LED state alone; combine serial response and physical behavior.
- Preserve raw `rx_hex` when text decoding is garbled or incomplete.
- Do not interpret `AD FE` receiving no reply as a disconnect by itself. Verify with `status` and a subsequent `query`; never auto-replay arbitrary commands.

## Finish the session

If movement was tested, issue one `stop` request and inspect its result before closing. Then send:

```json
{"id":"bye","action":"exit"}
```

Confirm the process reports `event: "closed"`. Closing the process releases the COM port and normally returns the HC LED to blinking.

## Validate offline

When modifying this Skill or Agent, do not touch COM19 for tests. Run:

```powershell
python "<skill-dir>/scripts/hc_serial_agent.py" self-test
python "<skill-dir>/scripts/hc_serial_agent.py" session-self-test
```

Use `loop://` for additional serial tests. Real HC-06 verification requires the user to power the car and explicitly place the hardware in scope.
