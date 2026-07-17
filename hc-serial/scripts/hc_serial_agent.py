from __future__ import annotations

import argparse
import json
import os
import queue
import re
import sys
import threading
import time
from pathlib import Path

import serial
from serial.tools import list_ports


APP_NAME = "HC 串口 Agent 接口"
APP_VERSION = "1.3.0"
DEFAULT_SETTLE = 1.5
DEFAULT_OPEN_RETRIES = 3
DEFAULT_QUERY_RETRIES = 2
DEFAULT_SAME_LINK_RETRIES = 1
DEFAULT_QUERY_RETRY_DELAY = 0.5
DEFAULT_RECONNECT_DELAY = 1.2
DEFAULT_IDLE = 1.5
DEFAULT_KEEPALIVE_INTERVAL = 10.0

if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if sys.stderr is not None and hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

COMMANDS = {
    "query": ("查询参数和状态", "DD FE"),
    "start": ("启动小车", "EE FE"),
    "stop": ("停止小车", "FF FE"),
    "circle-up": ("目标圈数 +1", "88 FE"),
    "circle-down": ("目标圈数 -1", "99 FE"),
    "kp-up": ("Kp +0.1", "00 FE"),
    "kp-down": ("Kp -0.1", "11 FE"),
    "kd-up": ("Kd +0.1", "44 FE"),
    "kd-down": ("Kd -0.1", "55 FE"),
    "base-up": ("Base +1", "22 FE"),
    "base-down": ("Base -1", "33 FE"),
    "kslow-up": ("Kslow +0.1", "66 FE"),
    "kslow-down": ("Kslow -0.1/关闭", "77 FE"),
}


def runtime_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def config_candidates() -> list[Path]:
    appdata = Path(os.environ.get("APPDATA", str(Path.home())))
    return [
        runtime_dir() / "hc_serial_config.json",
        appdata / "HCSerialAssistant" / "hc_serial_config.json",
    ]


def load_gui_config() -> dict:
    for path in config_candidates():
        try:
            if path.exists():
                payload = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(payload, dict):
                    return payload
        except Exception:
            continue
    return {}


def normalize_hex(text: str) -> bytes:
    value = re.sub(r"0[xX]", "", text)
    value = re.sub(r"[\s,;:_-]+", "", value)
    if not value:
        return b""
    if re.search(r"[^0-9a-fA-F]", value):
        raise ValueError("HEX 数据只能包含 0-9、A-F 和常见分隔符")
    if len(value) % 2:
        raise ValueError("HEX 数据必须是完整字节")
    return bytes.fromhex(value)


def port_record(port) -> dict:
    hwid = port.hwid or ""
    upper = hwid.upper()
    if "BTHENUM" in upper:
        if "LOCALMFG&0000" in upper:
            kind = "bluetooth-incoming"
            recommended = False
        else:
            kind = "bluetooth-spp"
            recommended = True
    else:
        kind = "serial"
        recommended = False
    return {
        "device": port.device,
        "description": port.description or "",
        "hwid": hwid,
        "kind": kind,
        "recommended": recommended,
    }


def available_ports() -> list[dict]:
    return [port_record(port) for port in list_ports.comports()]


def resolve_port(requested: str) -> str:
    if requested and requested.lower() != "auto":
        return requested
    config = load_gui_config()
    configured = str(config.get("connection", {}).get("last_port", "")).strip()
    devices = {item["device"] for item in available_ports()}
    if configured and configured in devices:
        return configured
    recommended = [
        item["device"] for item in available_ports() if item["recommended"]
    ]
    if len(recommended) == 1:
        return recommended[0]
    if not recommended:
        raise RuntimeError("没有检测到可用的蓝牙 SPP 串口")
    raise RuntimeError(
        "检测到多个蓝牙 SPP 串口，请使用 --port COMx 明确指定："
        + ", ".join(recommended)
    )


def resolve_baud(requested: int | None) -> int:
    if requested:
        return requested
    config = load_gui_config()
    try:
        return int(config.get("connection", {}).get("baud", 9600))
    except (TypeError, ValueError):
        return 9600


def open_serial(port: str, baud: int):
    kwargs = {
        "baudrate": baud,
        "bytesize": serial.EIGHTBITS,
        "parity": serial.PARITY_NONE,
        "stopbits": serial.STOPBITS_ONE,
        "timeout": 0.05,
        "write_timeout": 2,
    }
    if "://" in port:
        return serial.serial_for_url(port, **kwargs)
    return serial.Serial(port=port, **kwargs)


def collect_rx(instance, wait: float, idle: float) -> bytes:
    deadline = time.monotonic() + max(0.0, wait)
    last_data_at: float | None = None
    data = bytearray()
    while time.monotonic() < deadline:
        waiting = instance.in_waiting
        chunk = instance.read(waiting if waiting > 0 else 1)
        if chunk:
            data.extend(chunk)
            last_data_at = time.monotonic()
        elif last_data_at is not None and time.monotonic() - last_data_at >= idle:
            break
        time.sleep(0.01)
    return bytes(data)


class SerialSession:
    def __init__(
        self,
        port: str,
        baud: int,
        settle: float = DEFAULT_SETTLE,
        open_retries: int = DEFAULT_OPEN_RETRIES,
        reconnect_delay: float = DEFAULT_RECONNECT_DELAY,
    ) -> None:
        self.port = port
        self.baud = baud
        self.settle = max(0.0, settle)
        self.open_retries = max(1, open_retries)
        self.reconnect_delay = max(0.0, reconnect_delay)
        self.instance = None
        self.connection_count = 0
        self.last_error = ""
        self.link_state = "disconnected"
        self.consecutive_empty_queries = 0
        self.last_rx_at = None

    @property
    def connected(self) -> bool:
        return bool(self.instance is not None and self.instance.is_open)

    def connect(self) -> dict:
        if self.connected:
            return self.status()
        self.close()
        errors = []
        for attempt in range(1, self.open_retries + 1):
            try:
                self.instance = open_serial(self.port, self.baud)
                self.connection_count += 1
                time.sleep(self.settle)
                self.instance.reset_input_buffer()
                self.last_error = ""
                self.link_state = "open"
                self.consecutive_empty_queries = 0
                result = self.status()
                result["open_attempt"] = attempt
                return result
            except Exception as exc:
                self.close()
                self.last_error = str(exc)
                errors.append(f"{attempt}: {exc}")
                if attempt < self.open_retries:
                    time.sleep(self.reconnect_delay)
        raise serial.SerialException(
            f"打开 {self.port} 失败（已尝试 {self.open_retries} 次）："
            + " | ".join(errors)
        )

    def close(self) -> None:
        instance = self.instance
        self.instance = None
        self.link_state = "disconnected"
        if instance is not None:
            try:
                instance.close()
            except Exception:
                pass

    def reconnect(self) -> dict:
        self.close()
        if self.reconnect_delay:
            time.sleep(self.reconnect_delay)
        return self.connect()

    def status(self) -> dict:
        result = {
            "ok": True,
            "port": self.port,
            "baud": self.baud,
            "connected": self.connected,
            "connection_count": self.connection_count,
            "link_state": self.link_state,
            "consecutive_empty_queries": self.consecutive_empty_queries,
            "last_error": self.last_error,
        }
        if self.last_rx_at is not None:
            result["last_rx_age_ms"] = round(
                (time.monotonic() - self.last_rx_at) * 1000
            )
        return result

    def exchange(
        self,
        payload: bytes,
        wait: float,
        idle: float,
        encoding: str,
        safe_retries: int = 0,
        expect_reply: bool = False,
        same_link_retries: int = DEFAULT_SAME_LINK_RETRIES,
        query_retry_delay: float = DEFAULT_QUERY_RETRY_DELAY,
    ) -> dict:
        started = time.monotonic()
        attempts = []
        total_attempts = max(1, safe_retries + 1)
        same_link_retries = max(0, same_link_retries)
        same_link_used = 0
        query_retry_delay = max(0.0, query_retry_delay)
        for attempt in range(1, total_attempts + 1):
            try:
                self.connect()
                self.instance.reset_input_buffer()
                written = 0
                if payload:
                    written = self.instance.write(payload)
                    self.instance.flush()
                received = collect_rx(self.instance, wait, idle)
                attempts.append(
                    {
                        "attempt": attempt,
                        "tx_bytes": written,
                        "rx_bytes": len(received),
                    }
                )
                reply_received = bool(received)
                if reply_received:
                    self.last_rx_at = time.monotonic()
                    self.consecutive_empty_queries = 0
                    self.link_state = "healthy"
                    self.last_error = ""
                elif expect_reply:
                    self.consecutive_empty_queries += 1
                    self.link_state = "suspect"
                    self.last_error = "查询未收到回复"
                elif payload:
                    self.link_state = "unverified"
                if received or attempt >= total_attempts:
                    result = {
                        "ok": reply_received if expect_reply else True,
                        "port": self.port,
                        "baud": self.baud,
                        "connected": self.connected,
                        "connection_count": self.connection_count,
                        "link_state": self.link_state,
                        "reply_expected": expect_reply,
                        "reply_received": reply_received,
                        "consecutive_empty_queries": self.consecutive_empty_queries,
                        "attempt_count": attempt,
                        "attempts": attempts,
                        "tx_bytes": written,
                        "tx_hex": payload.hex(" ").upper(),
                        "rx_bytes": len(received),
                        "rx_hex": received.hex(" ").upper(),
                        "rx_text": received.decode(encoding, errors="replace"),
                        "elapsed_ms": round((time.monotonic() - started) * 1000),
                    }
                    if expect_reply and not reply_received:
                        result["error_type"] = "NoReply"
                        result["error"] = "查询重试结束后仍未收到回复"
                    return result
                # A read-only query gets one gentle retry on the current SPP
                # link before a reconnect. This avoids turning a single lost
                # response into needless Bluetooth link churn.
                if same_link_used < same_link_retries:
                    same_link_used += 1
                    attempts[-1]["next_action"] = "retry_same_link"
                    if query_retry_delay:
                        time.sleep(query_retry_delay)
                    continue
                attempts[-1]["next_action"] = "reconnect"
                self.reconnect()
                same_link_used = 0
            except Exception as exc:
                if (
                    attempts
                    and attempts[-1].get("attempt") == attempt
                    and attempts[-1].get("next_action") == "reconnect"
                ):
                    attempts[-1]["reconnect_error"] = str(exc)
                else:
                    failed_attempt = {
                        "attempt": attempt,
                        "tx_bytes": 0,
                        "rx_bytes": 0,
                        "error": str(exc),
                    }
                    if attempt < total_attempts:
                        failed_attempt["next_action"] = "reconnect"
                    attempts.append(failed_attempt)
                self.last_error = str(exc)
                self.close()
                same_link_used = 0
                if attempt >= total_attempts:
                    raise
                time.sleep(self.reconnect_delay)
        raise RuntimeError("串口操作未完成")


def transact(
    port: str,
    baud: int,
    payload: bytes,
    wait: float,
    idle: float,
    encoding: str,
    settle: float = DEFAULT_SETTLE,
    open_retries: int = DEFAULT_OPEN_RETRIES,
    safe_retries: int = 0,
    expect_reply: bool = False,
    same_link_retries: int = DEFAULT_SAME_LINK_RETRIES,
    query_retry_delay: float = DEFAULT_QUERY_RETRY_DELAY,
) -> dict:
    session = SerialSession(
        port,
        baud,
        settle=settle,
        open_retries=open_retries,
    )
    try:
        result = session.exchange(
            payload,
            wait,
            idle,
            encoding,
            safe_retries=safe_retries,
            expect_reply=expect_reply,
            same_link_retries=same_link_retries,
            query_retry_delay=query_retry_delay,
        )
        session.close()
        result["connected"] = False
        result["link_state"] = "disconnected"
        result["persistent"] = False
        result["connection_released"] = True
        return result
    finally:
        session.close()


def emit(payload: dict | list, pretty: bool) -> None:
    print(
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2 if pretty else None,
            separators=None if pretty else (",", ":"),
        ),
        flush=True,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="HC串口Agent接口",
        description="供 Codex 或其他 AI Agent 使用的 HC-06 串口 JSON 接口",
    )
    parser.add_argument("--version", action="version", version=APP_VERSION)
    parser.add_argument("--pretty", action="store_true", help="格式化 JSON 输出")
    sub = parser.add_subparsers(dest="action", required=True)

    sub.add_parser("ports", help="列出串口")
    sub.add_parser("commands", help="列出内置小车命令")

    command = sub.add_parser("command", help="发送内置小车命令")
    command.add_argument("name", choices=sorted(COMMANDS))
    add_serial_options(command)

    send = sub.add_parser("send", help="发送任意 HEX 或文本")
    mode = send.add_mutually_exclusive_group(required=True)
    mode.add_argument("--hex", dest="hex_data")
    mode.add_argument("--text")
    send.add_argument("--append", choices=["none", "crlf", "lf", "cr"], default="none")
    add_serial_options(send)

    listen = sub.add_parser("listen", help="只监听串口")
    add_serial_options(listen)

    serve = sub.add_parser("serve", help="常驻串口并通过标准输入接收 JSONL 指令")
    add_serial_options(serve)
    serve.add_argument(
        "--keepalive",
        type=float,
        default=DEFAULT_KEEPALIVE_INTERVAL,
        help="空闲多少秒后发送只读查询保活，0 表示关闭",
    )

    sub.add_parser("self-test", help=argparse.SUPPRESS)
    sub.add_parser("session-self-test", help=argparse.SUPPRESS)
    return parser


def add_serial_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--port", default="auto", help="COM19 或 auto")
    parser.add_argument("--baud", type=int, default=None)
    parser.add_argument("--wait", type=float, default=2.0, help="最长监听秒数")
    parser.add_argument(
        "--idle", type=float, default=DEFAULT_IDLE, help="收到数据后的空闲结束时间"
    )
    parser.add_argument("--encoding", default="gbk")
    parser.add_argument(
        "--settle",
        type=float,
        default=DEFAULT_SETTLE,
        help="首次打开 SPP 后等待稳定的秒数",
    )
    parser.add_argument(
        "--open-retries",
        type=int,
        default=DEFAULT_OPEN_RETRIES,
        help="打开串口失败时的重试次数",
    )
    parser.add_argument(
        "--query-retries",
        type=int,
        default=DEFAULT_QUERY_RETRIES,
        help="只读查询没有回包时的安全重试次数",
    )
    parser.add_argument(
        "--same-link-retries",
        type=int,
        default=DEFAULT_SAME_LINK_RETRIES,
        help="查询无回包后先在原连接重试的次数",
    )
    parser.add_argument(
        "--query-retry-delay",
        type=float,
        default=DEFAULT_QUERY_RETRY_DELAY,
        help="查询重试前的等待秒数",
    )


def run_self_test() -> None:
    sample = bytes.fromhex("DD FE")
    result = transact(
        "loop://",
        9600,
        sample,
        1.0,
        0.1,
        "gbk",
        settle=0,
        open_retries=1,
    )
    assert result["tx_hex"] == "DD FE"
    assert result["rx_hex"] == "DD FE"
    assert result["rx_bytes"] == 2
    print("AGENT_SELF_TEST_OK")


def run_session_self_test() -> None:
    session = SerialSession("loop://", 9600, settle=0, open_retries=1)
    try:
        session.connect()
        first = session.exchange(bytes.fromhex("DD FE"), 0.5, 0.05, "gbk")
        second = session.exchange(bytes.fromhex("FF FE"), 0.5, 0.05, "gbk")
        assert first["rx_hex"] == "DD FE"
        assert second["rx_hex"] == "FF FE"
        assert session.connection_count == 1
        assert session.connected
    finally:
        session.close()

    class FakeSerial:
        def __init__(self, echo_from_write: int) -> None:
            self.echo_from_write = echo_from_write
            self.is_open = True
            self.buffer = bytearray()
            self.write_count = 0

        @property
        def in_waiting(self) -> int:
            return len(self.buffer)

        def reset_input_buffer(self) -> None:
            self.buffer.clear()

        def write(self, data: bytes) -> int:
            self.write_count += 1
            if self.write_count >= self.echo_from_write:
                self.buffer.extend(data)
            return len(data)

        def flush(self) -> None:
            return None

        def read(self, size: int) -> bytes:
            if not self.buffer:
                return b""
            data = bytes(self.buffer[:size])
            del self.buffer[:size]
            return data

        def close(self) -> None:
            self.is_open = False

    original_open_serial = globals()["open_serial"]
    fake_instances = []

    def fake_open_serial(_port: str, _baud: int):
        return fake_instances.pop(0)

    try:
        globals()["open_serial"] = fake_open_serial

        # A single lost query response should be retried on the same SPP
        # connection, without increasing connection_count.
        fake_instances[:] = [FakeSerial(echo_from_write=2)]
        same_link_session = SerialSession(
            "FAKE", 9600, settle=0, open_retries=1, reconnect_delay=0
        )
        same_link = same_link_session.exchange(
            bytes.fromhex("DD FE"),
            wait=0.05,
            idle=0.01,
            encoding="gbk",
            safe_retries=1,
            expect_reply=True,
            same_link_retries=1,
            query_retry_delay=0,
        )
        assert same_link["rx_hex"] == "DD FE"
        assert same_link["attempt_count"] == 2
        assert same_link["attempts"][0]["next_action"] == "retry_same_link"
        assert same_link_session.connection_count == 1
        same_link_session.close()

        # Two empty responses should then reconnect once and recover.
        fake_instances[:] = [
            FakeSerial(echo_from_write=999),
            FakeSerial(echo_from_write=1),
        ]
        reconnect_session = SerialSession(
            "FAKE", 9600, settle=0, open_retries=1, reconnect_delay=0
        )
        reconnected = reconnect_session.exchange(
            bytes.fromhex("DD FE"),
            wait=0.05,
            idle=0.01,
            encoding="gbk",
            safe_retries=2,
            expect_reply=True,
            same_link_retries=1,
            query_retry_delay=0,
        )
        assert reconnected["rx_hex"] == "DD FE"
        assert reconnected["attempt_count"] == 3
        assert reconnected["attempts"][1]["next_action"] == "reconnect"
        assert reconnect_session.connection_count == 2
        assert reconnected["link_state"] == "healthy"
        reconnect_session.close()

        # An exhausted query must be reported as NoReply, not a false success.
        fake_instances[:] = [FakeSerial(echo_from_write=999)]
        no_reply_session = SerialSession(
            "FAKE", 9600, settle=0, open_retries=1, reconnect_delay=0
        )
        no_reply = no_reply_session.exchange(
            bytes.fromhex("DD FE"),
            wait=0.02,
            idle=0.01,
            encoding="gbk",
            safe_retries=0,
            expect_reply=True,
        )
        assert not no_reply["ok"]
        assert no_reply["error_type"] == "NoReply"
        assert no_reply["link_state"] == "suspect"
        no_reply_session.close()
    finally:
        globals()["open_serial"] = original_open_serial
    print("AGENT_SESSION_TEST_OK")


def request_payload(request: dict, encoding: str) -> tuple[bytes, str | None]:
    action = str(request.get("action", "")).strip()
    if action == "command":
        name = str(request.get("name", "")).strip()
        if name not in COMMANDS:
            raise ValueError(f"未知内置命令：{name}")
        return normalize_hex(COMMANDS[name][1]), name
    if action == "send":
        if "hex" in request:
            return normalize_hex(str(request["hex"])), None
        if "text" in request:
            endings = {
                "none": b"",
                "crlf": b"\r\n",
                "lf": b"\n",
                "cr": b"\r",
            }
            append = str(request.get("append", "none"))
            if append not in endings:
                raise ValueError(f"未知行尾：{append}")
            data = str(request["text"]).encode(encoding, errors="replace")
            return data + endings[append], None
        raise ValueError("send 需要 hex 或 text 字段")
    if action == "listen":
        return b"", None
    raise ValueError(f"未知会话操作：{action}")


def serve_session(args) -> int:
    port = resolve_port(args.port)
    baud = resolve_baud(args.baud)
    keepalive_interval = max(0.0, args.keepalive)
    session = SerialSession(
        port,
        baud,
        settle=args.settle,
        open_retries=args.open_retries,
    )

    input_lines = queue.Queue()

    def read_input() -> None:
        try:
            for incoming_line in sys.stdin:
                input_lines.put(incoming_line)
        finally:
            input_lines.put(None)

    def run_keepalive() -> None:
        connection_count_before = session.connection_count
        link_state_before = session.link_state
        try:
            result = session.exchange(
                normalize_hex(COMMANDS["query"][1]),
                args.wait,
                args.idle,
                args.encoding,
                safe_retries=args.query_retries,
                expect_reply=True,
                same_link_retries=args.same_link_retries,
                query_retry_delay=args.query_retry_delay,
            )
            if (
                result["ok"]
                and result["attempt_count"] == 1
                and result["connection_count"] == connection_count_before
                and link_state_before not in ("suspect", "disconnected")
            ):
                return
            event = {
                "ok": result["ok"],
                "event": "keepalive",
                "persistent": True,
                "connected": result["connected"],
                "connection_count": result["connection_count"],
                "link_state": result["link_state"],
                "reply_received": result["reply_received"],
                "rx_bytes": result["rx_bytes"],
                "attempt_count": result["attempt_count"],
                "elapsed_ms": result["elapsed_ms"],
                "recovered": bool(
                    result["ok"]
                    and (
                        result["attempt_count"] > 1
                        or result["connection_count"] > connection_count_before
                        or link_state_before in ("suspect", "disconnected")
                    )
                ),
            }
            if not result["ok"]:
                event["error_type"] = result.get("error_type", "NoReply")
                event["error"] = result.get("error", "保活查询未收到回复")
            emit(event, False)
        except Exception as exc:
            emit(
                {
                    "ok": False,
                    "event": "keepalive",
                    "persistent": True,
                    "connected": session.connected,
                    "connection_count": session.connection_count,
                    "link_state": session.link_state,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
                False,
            )

    try:
        try:
            ready = session.connect()
            ready.update(
                {
                    "event": "ready",
                    "persistent": True,
                    "version": APP_VERSION,
                    "keepalive_interval": keepalive_interval,
                    "idle": args.idle,
                }
            )
        except Exception as exc:
            ready = {
                "ok": False,
                "event": "ready",
                "persistent": True,
                "version": APP_VERSION,
                "port": port,
                "baud": baud,
                "connected": False,
                "keepalive_interval": keepalive_interval,
                "idle": args.idle,
                "error_type": type(exc).__name__,
                "error": str(exc),
            }
        emit(ready, False)

        input_thread = threading.Thread(target=read_input, daemon=True)
        input_thread.start()
        last_activity_at = time.monotonic()

        while True:
            timeout = None
            if keepalive_interval > 0:
                timeout = max(
                    0.0,
                    keepalive_interval - (time.monotonic() - last_activity_at),
                )
            try:
                line = input_lines.get(timeout=timeout)
            except queue.Empty:
                # Avoid racing a request that arrived at the keepalive boundary.
                try:
                    line = input_lines.get_nowait()
                except queue.Empty:
                    run_keepalive()
                    last_activity_at = time.monotonic()
                    continue

            if line is None:
                return 0
            line = line.strip()
            if not line:
                continue
            request_id = None
            try:
                request = json.loads(line)
                if not isinstance(request, dict):
                    raise ValueError("每行输入必须是 JSON 对象")
                request_id = request.get("id")
                action = str(request.get("action", "")).strip()
                if action in ("exit", "close"):
                    response = {
                        "ok": True,
                        "id": request_id,
                        "event": "closed",
                        "connection_count": session.connection_count,
                    }
                    emit(response, False)
                    return 0
                if action == "status":
                    response = session.status()
                    response["keepalive_interval"] = keepalive_interval
                    response["idle"] = args.idle
                elif action == "reconnect":
                    response = session.reconnect()
                elif action == "keepalive":
                    keepalive_interval = max(
                        0.0, float(request.get("interval", keepalive_interval))
                    )
                    response = session.status()
                    response["keepalive_interval"] = keepalive_interval
                    response["idle"] = args.idle
                else:
                    encoding = str(request.get("encoding", args.encoding))
                    payload, command_name = request_payload(request, encoding)
                    wait = float(request.get("wait", args.wait))
                    idle = float(request.get("idle", args.idle))
                    safe_retries = (
                        int(request.get("retries", args.query_retries))
                        if command_name == "query"
                        else 0
                    )
                    response = session.exchange(
                        payload,
                        wait,
                        idle,
                        encoding,
                        safe_retries=safe_retries,
                        expect_reply=(command_name == "query"),
                        same_link_retries=int(
                            request.get(
                                "same_link_retries", args.same_link_retries
                            )
                        ),
                        query_retry_delay=float(
                            request.get("retry_delay", args.query_retry_delay)
                        ),
                    )
                    if command_name:
                        response.update(
                            {
                                "command": command_name,
                                "description": COMMANDS[command_name][0],
                            }
                        )
                response["id"] = request_id
                response["persistent"] = True
                emit(response, False)
            except Exception as exc:
                emit(
                    {
                        "ok": False,
                        "id": request_id,
                        "persistent": True,
                        "connected": session.connected,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    },
                    False,
                )
            finally:
                last_activity_at = time.monotonic()
    finally:
        session.close()


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.action == "self-test":
            run_self_test()
            return 0
        if args.action == "session-self-test":
            run_session_self_test()
            return 0
        if args.action == "ports":
            emit(
                {
                    "ok": True,
                    "ports": available_ports(),
                    "gui_config": str(config_candidates()[0]),
                },
                args.pretty,
            )
            return 0
        if args.action == "commands":
            emit(
                {
                    "ok": True,
                    "commands": [
                        {"name": name, "description": info[0], "hex": info[1]}
                        for name, info in COMMANDS.items()
                    ],
                },
                args.pretty,
            )
            return 0
        if args.action == "serve":
            return serve_session(args)

        port = resolve_port(args.port)
        baud = resolve_baud(args.baud)
        if args.action == "command":
            description, hex_data = COMMANDS[args.name]
            result = transact(
                port,
                baud,
                normalize_hex(hex_data),
                args.wait,
                args.idle,
                args.encoding,
                settle=args.settle,
                open_retries=args.open_retries,
                safe_retries=(
                    args.query_retries if args.name == "query" else 0
                ),
                expect_reply=(args.name == "query"),
                same_link_retries=args.same_link_retries,
                query_retry_delay=args.query_retry_delay,
            )
            result.update({"command": args.name, "description": description})
        elif args.action == "send":
            if args.hex_data is not None:
                payload = normalize_hex(args.hex_data)
            else:
                endings = {
                    "none": b"",
                    "crlf": b"\r\n",
                    "lf": b"\n",
                    "cr": b"\r",
                }
                payload = args.text.encode(args.encoding, errors="replace")
                payload += endings[args.append]
            result = transact(
                port,
                baud,
                payload,
                args.wait,
                args.idle,
                args.encoding,
                settle=args.settle,
                open_retries=args.open_retries,
            )
        else:
            result = transact(
                port,
                baud,
                b"",
                args.wait,
                args.idle,
                args.encoding,
                settle=args.settle,
                open_retries=args.open_retries,
            )
        emit(result, args.pretty)
        return 0
    except Exception as exc:
        emit(
            {
                "ok": False,
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
            getattr(args, "pretty", False),
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
