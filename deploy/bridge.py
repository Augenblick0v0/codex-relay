#!/usr/bin/env python3
"""Inside the offline container: bridge Codex's loopback HTTP to /gate/api.

The runtime image is generic: it contains Python only.  The verified official
Codex package is mounted read-only at /opt/codex and this file is mounted
read-only at /opt/relay/bridge.py.  Every invocation creates a fresh HOME,
CODEX_HOME and TMPDIR; child processes get a small allowlisted environment,
never the container's (or host's) full environment.

The optional vision MCP server is intentionally only a reserved interface:
``/opt/vision_mcp.py`` is never configured unless RELAY_VISION_MCP=1 and a
regular, non-symlink file exists at that path at startup.
"""
import argparse
import json
import os
from pathlib import Path
import re
import selectors
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading


GATE_SOCKET = "/gate/api"
CODEX_BIN = "/opt/codex/bin/codex"
VISION_MCP_PATH = "/opt/vision_mcp.py"
CONFIG_VERSION = 1
CONFIG_PATH = "/tmp/home/.codex/config.toml"  # legacy default; actual path is fresh
_VERSION_RE = re.compile(r"\b(\d+\.\d+\.\d+)\b")


class Bridge(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.socket(socket.AF_UNIX) as remote, selectors.DefaultSelector() as poll:
            remote.connect(os.environ.get("RELAY_GATE_SOCKET", GATE_SOCKET))
            for src, dest in [(self.request, remote), (remote, self.request)]:
                poll.register(src, selectors.EVENT_READ, dest)
            while True:
                ready = poll.select(300)
                if not ready:
                    return
                for key, _ in ready:
                    part = key.fileobj.recv(65536)
                    if not part:
                        return
                    key.data.sendall(part)


def make_config(model, port, *, vision_mcp=False, vision_mcp_path=VISION_MCP_PATH):
    """Render the complete, pinned Codex config for a single relay session."""
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model must be a non-empty string")
    if not isinstance(port, int) or not 0 < port < 65536:
        raise ValueError("port must be a TCP port")
    lines = [
        "# Generated for one Codex Relay session; relay-config-version = %d" % CONFIG_VERSION,
        "# Host config, personal MCP servers and personal extensions are never included.",
        "model = %s" % json.dumps(model),
        'model_provider = "relay"',
        'approval_policy = "never"',
        'approvals_reviewer = "user"',
        'sandbox_mode = "danger-full-access"',
        "model_auto_compact_token_limit = 1000000000",
        'web_search = "disabled"',
        "check_for_update_on_startup = false",
        "",
        "[model_providers.relay]",
        'name = "Local Relay"',
        'base_url = "http://127.0.0.1:%d/v1"' % port,
        'wire_api = "responses"',
        "supports_websockets = false",
        "request_max_retries = 0",
        "stream_max_retries = 0",
    ]
    block = _vision_mcp_block(vision_mcp_path, vision_mcp)
    if block:
        lines.extend(["", block.rstrip("\n")])
    return "\n".join(lines) + "\n"


def _vision_mcp_block(path, enabled):
    """Reserved extension point; returns '' unless explicitly enabled.

    When enabled later, the host mounts a stdio MCP helper at
    /opt/vision_mcp.py read-only and sets RELAY_VISION_MCP=1.  It is the only
    MCP server this bridge will ever configure.
    """
    if not enabled:
        return ""
    candidate = Path(path)
    try:
        if candidate.is_symlink() or not candidate.is_file():
            return ""
    except OSError:
        return ""
    return ('[mcp_servers.relay_vision]\n'
            'command = "python3"\n'
            'args = ["-I", %s]\n' % json.dumps(str(candidate)))


def child_environment(home, codex_home=None, temp=None):
    """Build the entire environment handed to codex; never copy os.environ."""
    home = Path(home)
    codex_home = Path(codex_home) if codex_home is not None else home / ".codex"
    temp = Path(temp) if temp is not None else home / "tmp"
    return {
        "PATH": "/opt/codex/codex-path:/opt/codex/bin:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(home),
        "CODEX_HOME": str(codex_home),
        "TMPDIR": str(temp),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": "dumb",
        "NO_COLOR": "1",
    }


def make_state_base(base=None):
    """Create a fresh per-session state tree and return its paths."""
    base = Path(base if base is not None else os.environ.get("RELAY_STATE_ROOT", "/tmp"))
    base.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="relay-session-", dir=str(base)))
    os.chmod(root, 0o700)
    home = root / "home"
    codex_home = home / ".codex"
    temp = root / "tmp"
    for path in (home, codex_home, temp):
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)
    return {"root": root, "home": home, "codex_home": codex_home, "temp": temp}


def parse_codex_version(text):
    match = _VERSION_RE.search(text or "")
    if match is None:
        raise ValueError("codex did not report a version")
    return match.group(1)


def probe_codex_version(codex_bin, env, expected=None):
    """Run only ``codex --version`` in the allowlisted environment."""
    try:
        proc = subprocess.run(
            [str(codex_bin), "--version"], env=env, cwd="/",
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("codex --version failed: %s" % exc) from exc
    if proc.returncode != 0:
        raise RuntimeError("codex --version exited with %d" % proc.returncode)
    version = parse_codex_version(proc.stdout)
    if expected is not None and version != expected:
        raise RuntimeError("codex version mismatch: %s != %s" % (version, expected))
    return version


def _write_config(codex_home, text):
    codex_home = Path(codex_home)
    codex_home.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".config.", suffix=".tmp", dir=str(codex_home))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, codex_home / "config.toml")
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _wait_with_signals(proc):
    def forward(signum, _frame):
        if proc.poll() is None:
            try:
                proc.send_signal(signum)
            except OSError:
                pass

    previous = {}
    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            previous[signum] = signal.signal(signum, forward)
        except (ValueError, OSError):
            pass
    try:
        code = proc.wait()
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    return code if code >= 0 else 128 - code


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=os.environ.get("RELAY_MODEL"))
    parser.add_argument("--gate-socket", default=os.environ.get("RELAY_GATE_SOCKET", GATE_SOCKET))
    parser.add_argument("--codex-bin", default=os.environ.get("RELAY_CODEX_BIN", CODEX_BIN))
    parser.add_argument("--expected-version", default=os.environ.get("RELAY_CODEX_VERSION"))
    args = parser.parse_args(argv)
    if not args.model:
        print("bridge: RELAY_MODEL (or --model) is required", file=sys.stderr)
        return 2

    os.umask(0o077)
    state = make_state_base()
    child_env = child_environment(state["home"], state["codex_home"], state["temp"])
    if not os.path.isfile(args.codex_bin) or os.path.islink(args.codex_bin) or not os.access(args.codex_bin, os.X_OK):
        print("bridge: official codex package is missing at %s" % args.codex_bin, file=sys.stderr)
        return 2
    try:
        probe_codex_version(args.codex_bin, child_env, args.expected_version)
    except (RuntimeError, ValueError) as exc:
        print("bridge: %s" % exc, file=sys.stderr)
        return 78  # EX_CONFIG: a pinned release is not runnable in this runtime

    with _Server(("127.0.0.1", 0), Bridge) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        config = make_config(
            args.model, server.server_address[1],
            vision_mcp=(os.environ.get("RELAY_VISION_MCP") == "1"),
            vision_mcp_path=os.environ.get("RELAY_VISION_MCP_PATH", VISION_MCP_PATH),
        )
        _write_config(state["codex_home"], config)
        try:
            proc = subprocess.Popen(
                [args.codex_bin, "app-server", "--listen", "stdio://"],
                cwd="/work", env=child_env,
            )
        except OSError as exc:
            print("bridge: cannot start codex app-server: %s" % exc, file=sys.stderr)
            return 127
        return _wait_with_signals(proc)


if __name__ == "__main__":
    raise SystemExit(main())
