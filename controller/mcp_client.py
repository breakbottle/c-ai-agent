"""Minimal MCP client for controller-managed transports."""

from __future__ import annotations

import json
import queue
import subprocess
import threading
import urllib.request
from typing import Any
from urllib.parse import urljoin

class MCPClientError(RuntimeError):
    """Raised when an MCP client operation fails."""

class MCPClient:
    """Minimal MCP client for listing tools across supported transports."""

    def __init__(self, protocol_version: str = "2025-03-26") -> None:
        self.protocol_version = protocol_version
        self.user_agent = "c-agent/0.1.0"

    def list_tools(self, server_config: dict[str, Any]) -> list[dict[str, Any]]:
        transport = server_config.get("transport")
        if transport == "stdio":
            return self._list_tools_stdio(server_config)
        if transport == "sse":
            return self._list_tools_sse(server_config)
        if transport in {"http", "streamable-http"}:
            return self._list_tools_streamable_http(server_config)
        raise MCPClientError(f"Unsupported transport: {transport}")

    def _list_tools_stdio(self, server_config: dict[str, Any]) -> list[dict[str, Any]]:
        command = server_config.get("command")
        args = server_config.get("args", [])
        if not command:
            raise MCPClientError("stdio server config requires `command`")

        process = subprocess.Popen(
            [command, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        try:
            self._send_json_line(
                process,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": self.protocol_version,
                        "capabilities": {},
                        "clientInfo": {"name": "c-agent", "version": "0.1.0"},
                    },
                },
            )
            self._read_response_line(process, expected_id=1)
            self._send_json_line(
                process,
                {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            )
            self._send_json_line(
                process,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            tools_response = self._read_response_line(process, expected_id=2)
            return tools_response.get("result", {}).get("tools", [])
        finally:
            if process.stdin:
                process.stdin.close()
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)

    def _list_tools_streamable_http(self, server_config: dict[str, Any]) -> list[dict[str, Any]]:
        url = server_config.get("url")
        if not url:
            raise MCPClientError("streamable-http server config requires `url`")

        session_headers: dict[str, str] = {}
        response_headers, initialize_response = self._post_json(
            url,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": self.protocol_version,
                    "capabilities": {},
                    "clientInfo": {"name": "c-agent", "version": "0.1.0"},
                },
            },
        )
        session_id = response_headers.get("mcp-session-id")
        if session_id:
            session_headers["mcp-session-id"] = session_id

        self._post_json(
            url,
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            headers=session_headers,
        )
        _, tools_response = self._post_json(
            url,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            headers=session_headers,
        )
        return tools_response.get("result", {}).get("tools", [])

    def _list_tools_sse(self, server_config: dict[str, Any]) -> list[dict[str, Any]]:
        url = server_config.get("url")
        if not url:
            raise MCPClientError("sse server config requires `url`")

        event_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        endpoint_queue: queue.Queue[str] = queue.Queue()
        error_queue: queue.Queue[Exception] = queue.Queue()
        stop_event = threading.Event()
        response_holder: dict[str, Any] = {}

        def reader() -> None:
            try:
                req = urllib.request.Request(url, method="GET")
                req.add_header("Accept", "text/event-stream")
                req.add_header("User-Agent", self.user_agent)
                response = urllib.request.urlopen(req, timeout=30)
                response_holder["response"] = response

                event_name = "message"
                data_lines: list[str] = []
                while not stop_event.is_set():
                    raw = response.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not line:
                        data = "\n".join(data_lines)
                        if event_name == "endpoint" and data:
                            endpoint_queue.put(data)
                        elif event_name == "message" and data:
                            try:
                                event_queue.put(json.loads(data))
                            except json.JSONDecodeError:
                                pass
                        event_name = "message"
                        data_lines = []
                        continue
                    if line.startswith("event:"):
                        event_name = line.split(":", 1)[1].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line.split(":", 1)[1].strip())
            except Exception as exc:
                error_queue.put(exc)

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()

        try:
            endpoint = endpoint_queue.get(timeout=10)
            message_url = urljoin(url, endpoint)

            self._post_json(
                message_url,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": self.protocol_version,
                        "capabilities": {},
                        "clientInfo": {"name": "c-agent", "version": "0.1.0"},
                    },
                },
                allow_non_json=True,
            )
            self._wait_for_event(event_queue, error_queue, expected_id=1)
            self._post_json(
                message_url,
                {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
                allow_non_json=True,
            )
            self._post_json(
                message_url,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                allow_non_json=True,
            )
            tools_response = self._wait_for_event(event_queue, error_queue, expected_id=2)
            return tools_response.get("result", {}).get("tools", [])
        finally:
            stop_event.set()
            response = response_holder.get("response")
            if response is not None:
                response.close()
            thread.join(timeout=2)

    def _post_json(
        self,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str] | None = None,
        allow_non_json: bool = False,
    ) -> tuple[dict[str, str], dict[str, Any]]:
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(url, data=data, method="POST")
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "application/json, text/event-stream")
        request.add_header("mcp-protocol-version", self.protocol_version)
        request.add_header("User-Agent", self.user_agent)
        for key, value in (headers or {}).items():
            request.add_header(key, value)

        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read().decode("utf-8", errors="replace")
            response_headers = {key.lower(): value for key, value in response.headers.items()}
        if not body:
            return response_headers, {}
        try:
            return response_headers, json.loads(body)
        except json.JSONDecodeError:
            if allow_non_json:
                return response_headers, {"_raw": body}
            raise

    def _send_json_line(self, process: subprocess.Popen[str], payload: dict[str, Any]) -> None:
        if process.stdin is None:
            raise MCPClientError("stdio process missing stdin")
        process.stdin.write(json.dumps(payload) + "\n")
        process.stdin.flush()

    def _read_response_line(
        self, process: subprocess.Popen[str], expected_id: int, timeout: float = 30.0
    ) -> dict[str, Any]:
        if process.stdout is None:
            raise MCPClientError("stdio process missing stdout")

        result_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        error_queue: queue.Queue[Exception] = queue.Queue()

        def reader() -> None:
            try:
                while True:
                    line = process.stdout.readline()
                    if not line:
                        raise MCPClientError("stdio process closed stdout before response")
                    payload = json.loads(line)
                    if payload.get("id") == expected_id:
                        result_queue.put(payload)
                        return
            except Exception as exc:
                error_queue.put(exc)

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            raise MCPClientError("Timed out waiting for stdio MCP response")
        if not error_queue.empty():
            raise error_queue.get()
        return result_queue.get()

    def _wait_for_event(
        self,
        event_queue: queue.Queue[dict[str, Any]],
        error_queue: queue.Queue[Exception],
        expected_id: int,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        try:
            while True:
                if not error_queue.empty():
                    raise error_queue.get()
                payload = event_queue.get(timeout=timeout)
                if payload.get("id") == expected_id:
                    return payload
        except queue.Empty as exc:
            raise MCPClientError("Timed out waiting for SSE MCP response") from exc
