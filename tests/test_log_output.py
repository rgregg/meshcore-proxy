"""Guards against untagged output leaking from the proxy (#28).

The end-to-end tests run the real ``meshcore-proxy`` CLI in a subprocess
against a fake WiFi companion radio, drive one client through it, then stop
it with SIGTERM. Every human-readable line on stdout and stderr must be a
logger line with a ``[LEVEL]`` tag at or above the chosen ``--log-level``;
in ``--json`` mode stdout must hold only JSON lines.

The static test fails if a new ``print()`` appears anywhere in the package
outside the two places that are meant to write directly.
"""

import ast
import asyncio
import json
import logging
import os
import re
import signal
import socket
import sys
from pathlib import Path

import pytest

from .test_multi_client import BATTERY, GET_BATT, Client, wait_for
from .test_tcp_radio import FakeWifiRadio

PACKAGE_DIR = Path(__file__).resolve().parent.parent / "src" / "meshcore_proxy"

# A logger line, as set up by logging.basicConfig in cli.main()
LOG_LINE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} "
    r"\[(DEBUG|INFO|WARNING|ERROR|CRITICAL)\] \S+: "
)

# Lowest level each --log-level choice may print
MIN_LEVEL = {
    "error": logging.ERROR,
    "warning": logging.WARNING,
    "info": logging.INFO,
    "debug": logging.DEBUG,
    "verbose": logging.DEBUG,
}

# CMD_APPSTART whose app name starts with a line break, as in the issue
APP_START_NEWLINE = b"\x01\x03" + b"\x00" * 6 + b"\nMeshCoreOpen"

RADIO_ENV_VARS = ("SERIAL_PORT", "BLE_ADDRESS", "TCP_RADIO")
CONFIG_ENV_VARS = ("LOG_LEVEL", "LOG_JSON", "TCP_PORT", "TCP_HOST")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _proxy_env() -> dict:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in RADIO_ENV_VARS + CONFIG_ENV_VARS
    }
    src = str(PACKAGE_DIR.parent)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [src, env.get("PYTHONPATH")]))
    env["PYTHONUNBUFFERED"] = "1"
    return env


async def _run_proxy(log_level: str, json_mode: bool) -> tuple[list[str], list[str]]:
    """Run the CLI through one client exchange; return (stdout, stderr) lines."""
    radio = FakeWifiRadio()
    await radio.start()
    port = _free_port()
    args = [
        sys.executable,
        "-m",
        "meshcore_proxy.cli",
        "--tcp",
        f"127.0.0.1:{radio.port}",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--log-level",
        log_level,
    ]
    if json_mode:
        args.append("--json")
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_proxy_env(),
    )
    client = None
    try:
        await wait_for(lambda: radio.client_connected, timeout=15)
        deadline = asyncio.get_running_loop().time() + 10
        while client is None:
            try:
                client = await Client.connect(port)
            except OSError:
                if asyncio.get_running_loop().time() > deadline:
                    raise
                await asyncio.sleep(0.05)
        await client.send(APP_START_NEWLINE)
        await client.send(GET_BATT)
        await wait_for(lambda: BATTERY in client.frames, timeout=10)
    finally:
        if client is not None:
            client.writer.close()
        if proc.returncode is None:
            proc.send_signal(signal.SIGTERM)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=15)
        except asyncio.TimeoutError:
            proc.kill()
            out, err = await proc.communicate()
        await radio.stop()

    assert proc.returncode == 0, err.decode(errors="replace")
    return out.decode().splitlines(), err.decode().splitlines()


def _check_tagged(lines: list[str], log_level: str, stream: str) -> list[str]:
    """Every line is a tagged logger line at or above the level; return messages."""
    messages = []
    for line in lines:
        match = LOG_LINE.match(line)
        assert match, f"untagged line on {stream} at --log-level {log_level}: {line!r}"
        level = logging.getLevelName(match.group(1))
        assert level >= MIN_LEVEL[log_level], (
            f"{match.group(1)} line on {stream} at --log-level {log_level}: {line!r}"
        )
        messages.append(line[match.end():])
    return messages


pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="stops the proxy with SIGTERM"
)


@pytest.mark.parametrize("log_level", list(MIN_LEVEL))
async def test_readable_output_is_tagged_and_filtered(log_level):
    out, err = await _run_proxy(log_level, json_mode=False)

    messages = _check_tagged(out, log_level, "stdout") + _check_tagged(
        err, log_level, "stderr"
    )

    events = [m for m in messages if m.startswith(("-> ", "<- ", "   ["))]
    if log_level in ("debug", "verbose"):
        assert "-> CMD_GET_BATTERY" in "\n".join(events)
        assert any(m.startswith("<- BATTERY") for m in events)
        # The app name's line break is escaped, not split onto its own line
        assert any("\\nMeshCoreOpen" in m for m in events)
    else:
        assert events == []
    hex_lines = [m for m in events if "bytes]: " in m]
    assert bool(hex_lines) == (log_level == "verbose")
    if log_level == "info":
        assert any(m.startswith("Starting MeshCore Proxy") for m in messages)


@pytest.mark.parametrize("log_level", list(MIN_LEVEL))
async def test_json_stdout_is_only_json(log_level):
    out, err = await _run_proxy(log_level, json_mode=True)

    events = []
    for line in out:
        try:
            events.append(json.loads(line))
        except ValueError:
            pytest.fail(f"non-JSON line on stdout with --json: {line!r}")
        assert isinstance(events[-1], dict), line
    _check_tagged(err, log_level, "stderr")

    types = [e["packet_type"] for e in events]
    if log_level in ("error", "warning"):
        assert events == []
    else:
        # --json events are unchanged: shown from the default info level
        assert "CMD_GET_BATTERY" in types and "BATTERY" in types
    has_hex = any("payload_hex" in e for e in events)
    assert has_hex == (log_level == "verbose")


# Every print() the package is allowed to have: (file, enclosing function).
PRINT_ALLOWLIST = {
    # Warning about several radio env vars, before logging is set up
    ("cli.py", "parse_args"),
    # The --json event emitter (machine output on stdout, not a log line)
    ("proxy.py", "_log_event"),
}


def _print_calls(path: Path):
    """Yield (enclosing function name, line) for every print() call."""
    tree = ast.parse(path.read_text(), filename=str(path))

    def visit(node, func):
        for child in ast.iter_child_nodes(node):
            name = func
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = child.name
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id == "print"
            ):
                yield func, child.lineno
            yield from visit(child, name)

    yield from visit(tree, None)


def test_no_bare_print_outside_allowlist():
    """Log through ``logger``; a new print() would bypass --log-level and tags."""
    found = set()
    offenders = []
    for path in sorted(PACKAGE_DIR.rglob("*.py")):
        for func, line in _print_calls(path):
            key = (path.name, func)
            if key in PRINT_ALLOWLIST:
                found.add(key)
            else:
                offenders.append(f"{path.relative_to(PACKAGE_DIR)}:{line} in {func}()")
    assert not offenders, (
        "print() outside the allowlist; use the module logger instead: "
        + ", ".join(offenders)
    )
    # Keep the allowlist honest: drop entries whose print() is gone.
    assert found == PRINT_ALLOWLIST


def test_json_emitter_is_the_only_print_in_log_event():
    """The one print() in _log_event writes json.dumps(...), nothing else."""
    tree = ast.parse((PACKAGE_DIR / "proxy.py").read_text())
    log_event = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_log_event"
    )
    prints = [
        n for n in ast.walk(log_event)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "print"
    ]
    assert len(prints) == 1
    (arg,) = prints[0].args
    assert isinstance(arg, ast.Call) and ast.unparse(arg.func) == "json.dumps"
