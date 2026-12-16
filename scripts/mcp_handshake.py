"""Complete a real JSON-RPC ``initialize`` handshake against a stdio MCP server.

Usage: python mcp_handshake.py <path-to-quantified-self-mcp-executable>

Exits non-zero unless the server answers ``initialize`` with a protocol version and
server info, lists at least one tool, and exits cleanly when stdin is closed.
"""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading

TIMEOUT = 60


def main() -> int:
    proc = subprocess.Popen(
        [sys.argv[1]],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    assert proc.stdin is not None and proc.stdout is not None
    lines: queue.Queue[str] = queue.Queue()
    stdout = proc.stdout

    def pump() -> None:
        for line in stdout:
            lines.put(line)

    threading.Thread(target=pump, daemon=True).start()

    def send(message: dict) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()

    def receive() -> dict:
        try:
            return json.loads(lines.get(timeout=TIMEOUT))
        except queue.Empty:
            proc.kill()
            raise SystemExit(f"no response from server within {TIMEOUT}s") from None

    send(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "ci", "version": "0"},
            },
        }
    )
    reply = receive()
    result = reply.get("result")
    assert reply.get("id") == 1 and result, f"bad initialize reply: {reply}"
    assert result["protocolVersion"] and result["serverInfo"]["name"], f"incomplete initialize result: {result}"
    print(f"initialize OK: protocol {result['protocolVersion']}, server {result['serverInfo']}")

    send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    reply = receive()
    assert reply.get("id") == 2 and reply["result"]["tools"], f"bad tools/list reply: {reply}"
    print(f"tools/list OK: {len(reply['result']['tools'])} tools")

    proc.stdin.close()
    try:
        code = proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise SystemExit("server did not exit after stdin closed") from None
    assert code == 0, f"server exited with {code}"
    print("clean shutdown")
    return 0


if __name__ == "__main__":
    sys.exit(main())
