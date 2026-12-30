"""A tiny Chrome DevTools Protocol client — stdlib only.

The GUI tests must run on a machine that has a Chromium binary but no third-party
websocket package, so this speaks just enough of RFC 6455 to drive one page target:
open, masked text frames out, unfragmented/fragmented frames in, ping/pong.

Deliberately small: no HTTP/2, no compression, no subprotocols. Chrome's DevTools
endpoint accepts that.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import struct
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

CHROME_CANDIDATES = (
    os.environ.get("BANANA_CHROME", ""),
    "/root/.hermes/tools/chromium-1208/chrome-linux64/chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
)


def chrome_path() -> str | None:
    """An executable Chromium, or None. Never raises: a path that exists but cannot be
    read (a locked /root on a shared runner) is simply not a candidate."""
    for candidate in CHROME_CANDIDATES:
        if not candidate:
            continue
        try:
            if Path(candidate).is_file() and os.access(candidate, os.X_OK):
                return candidate
        except OSError:
            continue
    return None


class CDPError(RuntimeError):
    pass


class WebSocket:
    """One client connection to a DevTools page target."""

    def __init__(self, url: str, timeout: float = 30.0):
        # ws://127.0.0.1:PORT/devtools/page/ID
        assert url.startswith("ws://"), url
        rest = url[len("ws://"):]
        hostport, _, path = rest.partition("/")
        host, _, port = hostport.partition(":")
        self.sock = socket.create_connection((host, int(port or 80)), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {hostport}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(request.encode())
        header = b""
        while b"\r\n\r\n" not in header:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise CDPError("DevTools closed during the handshake")
            header += chunk
        if b"101" not in header.split(b"\r\n", 1)[0]:
            raise CDPError(f"DevTools refused the websocket: {header[:200]!r}")
        self._buffer = header.split(b"\r\n\r\n", 1)[1]

    # ---------------------------------------------------------------- frames
    def _read_exact(self, count: int) -> bytes:
        out = self._buffer[:count]
        self._buffer = self._buffer[count:]
        while len(out) < count:
            chunk = self.sock.recv(count - len(out))
            if not chunk:
                raise CDPError("DevTools connection closed")
            out += chunk
        return out

    def _read_frame(self) -> tuple[bool, int, bytes]:
        first, second = self._read_exact(2)
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]
        mask = self._read_exact(4) if masked else b""
        payload = self._read_exact(length)
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    def send(self, text: str) -> None:
        payload = text.encode()
        mask = os.urandom(4)
        header = bytearray([0x81])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", length)
        header += mask
        self.sock.sendall(bytes(header) + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def recv(self) -> str:
        chunks: list[bytes] = []
        while True:
            fin, opcode, payload = self._read_frame()
            if opcode == 0x9:            # ping → pong
                self._pong(payload)
                continue
            if opcode == 0xA:            # pong
                continue
            if opcode == 0x8:
                raise CDPError("DevTools closed the websocket")
            chunks.append(payload)
            if fin:
                return b"".join(chunks).decode("utf-8", "replace")

    def _pong(self, payload: bytes) -> None:
        mask = os.urandom(4)
        header = bytes([0x8A, 0x80 | len(payload)]) + mask
        self.sock.sendall(header + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class Page:
    """A page target plus the event buffer the tests read for console/CSP errors."""

    def __init__(self, ws_url: str):
        self.ws = WebSocket(ws_url)
        self.next_id = 0
        self.events: list[dict] = []
        self.call("Page.enable")
        self.call("Runtime.enable")
        self.call("Log.enable")

    def call(self, method: str, timeout: float = 60.0, **params):
        self.next_id += 1
        message_id = self.next_id
        self.ws.send(json.dumps({"id": message_id, "method": method, "params": params}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = self.ws.recv()
            message = json.loads(raw)
            if message.get("id") == message_id:
                if "error" in message:
                    raise CDPError(f"{method}: {message['error']}")
                return message.get("result", {})
            if "method" in message:
                self.events.append(message)
        raise CDPError(f"{method}: timed out")

    def flush(self) -> None:
        """A round-trip after an action, so any console/CSP event it caused is read."""
        try:
            self.call("Runtime.evaluate", expression="1", returnByValue=True)
        except CDPError:
            pass

    def eval(self, expression: str, await_promise: bool = True):
        try:
            result = self.call(
                "Runtime.evaluate",
                expression=expression,
                returnByValue=True,
                awaitPromise=await_promise,
            )
        except CDPError as exc:
            # A form submit that redirects while an expression is in flight is a race, not
            # a UI bug: the target is replaced mid-call. Re-asking the new document is what
            # a person would do; one retry keeps the suite from failing on the timing.
            if "navigated or closed" not in str(exc):
                raise
            time.sleep(0.15)
            result = self.call(
                "Runtime.evaluate",
                expression=expression,
                returnByValue=True,
                awaitPromise=await_promise,
            )
        if "exceptionDetails" in result:
            detail = result["exceptionDetails"]
            raise CDPError(f"JS error: {detail.get('text')} "
                           f"{detail.get('exception', {}).get('description', '')[:300]}")
        return result.get("result", {}).get("value")

    def wait_for(self, expression: str, timeout: float = 8.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            try:
                if self.eval(expression):
                    return True
            except CDPError:
                pass
            time.sleep(0.08)
        return False

    def goto(self, url: str, timeout: float = 15.0) -> None:
        """Navigate and wait for the NEW document.

        `Page.navigate` returns before the old document is replaced, and the old one is
        already `complete` — so polling readyState alone can hand the caller the previous
        page. That raced a shell.js handler that had not bound yet and read as a UI bug.
        """
        mark = len(self.events)
        self.call("Page.navigate", url=url)
        end = time.time() + timeout
        navigated = False
        while time.time() < end:
            # The eval is also what drains the socket: events only land in `self.events`
            # while a call is waiting for its reply.
            try:
                state = self.eval("document.readyState")
            except CDPError:
                state = ""
            if not navigated:
                # A real top-level navigation has to be seen before readyState means
                # anything: the old document is already "complete".
                for event in self.events[mark:]:
                    if event.get("method") != "Page.frameNavigated":
                        continue
                    frame = (event.get("params") or {}).get("frame") or {}
                    if not frame.get("parentId"):
                        navigated = True
                        break
            if navigated and state == "complete":
                return
            time.sleep(0.05)
        raise CDPError(f"navigation to {url} did not finish")

    def screenshot(self, path: str | Path) -> Path:
        result = self.call("Page.captureScreenshot", format="png", captureBeyondViewport=False)
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(base64.b64decode(result["data"]))
        return target

    def console_errors(self) -> list[str]:
        """Console errors and CSP refusals since the last clear."""
        out = []
        for event in self.events:
            method = event.get("method")
            params = event.get("params") or {}
            if method == "Runtime.exceptionThrown":
                detail = params.get("exceptionDetails") or {}
                out.append("JS exception: " + str(detail.get("text") or detail.get("exception", {})))
            elif method == "Runtime.consoleAPICalled" and params.get("type") in {"error", "assert"}:
                parts = [str(arg.get("value", arg.get("description", "")))
                         for arg in params.get("args") or []]
                out.append("console.error: " + " ".join(parts))
            elif method == "Log.entryAdded":
                entry = params.get("entry") or {}
                if entry.get("level") in {"error", "warning"} and entry.get("source") in {"security", "javascript"}:
                    out.append(f"{entry.get('source')}: {entry.get('text')}")
                elif "Content Security Policy" in str(entry.get("text") or ""):
                    out.append("csp: " + str(entry.get("text")))
        return out

    def clear_errors(self) -> None:
        self.events.clear()


class Browser:
    """A headless Chromium with its own profile, port and teardown."""

    # A shared CI runner occasionally never binds the DevTools port: the process starts,
    # prints nothing and the endpoint never answers. That is a launch flake, not a
    # regression, so the launch is tried again on a clean profile and a fresh port before
    # anything is blamed on the app.
    ATTEMPTS = 3

    def __init__(self, port: int, profile_dir: Path, window: tuple[int, int] = (1440, 900)):
        self.port = port
        self.profile_dir = Path(profile_dir)
        self.window = window
        self.process: subprocess.Popen | None = None
        self.page: Page | None = None

    def start(self) -> "Browser":
        binary = chrome_path()
        if not binary:
            raise CDPError("no Chromium binary found (set BANANA_CHROME)")
        failures: list[str] = []
        for attempt in range(1, self.ATTEMPTS + 1):
            try:
                self._launch(binary, attempt)
                return self
            except CDPError as exc:
                failures.append(f"attempt {attempt}: {exc}")
                self.stop()
                if attempt < self.ATTEMPTS:
                    time.sleep(1.5 * attempt)
        raise CDPError(
            f"Chromium did not start after {self.ATTEMPTS} attempts — "
            + "; ".join(failures)
            + " (a launch flake, not an app failure: re-run the job)"
        )

    def _launch(self, binary: str, attempt: int) -> None:
        """One launch. Each attempt gets a clean profile and its own port."""
        import shutil
        shutil.rmtree(self.profile_dir, ignore_errors=True)
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        if attempt > 1:
            self.port = free_port(self.port + 1)
        self.process = subprocess.Popen(
            [binary, "--headless=new", f"--remote-debugging-port={self.port}",
             f"--user-data-dir={self.profile_dir}", "--no-first-run", "--no-default-browser-check",
             "--disable-gpu", "--hide-scrollbars", "--disable-dev-shm-usage",
             "--disable-extensions", "--disable-background-networking",
             "--js-flags=--max-old-space-size=256",
             "--no-sandbox", "--force-device-scale-factor=1",
             f"--window-size={self.window[0]},{self.window[1]}", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 20
        targets = None
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json", timeout=1) as res:
                    targets = json.load(res)
                if targets:
                    break
            except (urllib.error.URLError, OSError, ValueError):
                time.sleep(0.15)
        if not targets:
            raise CDPError(f"Chromium did not expose a DevTools endpoint on port {self.port}")
        page = next((t for t in targets if t.get("type") == "page"), None)
        if page is None:
            raise CDPError("Chromium exposed no page target")
        self.page = Page(page["webSocketDebuggerUrl"])

    def stop(self) -> None:
        if self.page:
            try:
                self.page.ws.close()
            except Exception:
                pass
            self.page = None
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.process.kill()
        import shutil
        shutil.rmtree(self.profile_dir, ignore_errors=True)

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()


def free_port(start: int = 9400) -> int:
    for port in range(start, start + 200):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise CDPError("no free port in range")
