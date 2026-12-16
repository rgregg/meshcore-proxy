"""Tests for the TCP radio backend (#19).

A fake WiFi companion radio listens on a local port and speaks the firmware's
TCP framing: commands arrive as ``<`` + 2-byte little-endian length + payload,
replies and pushes go out as ``>`` + length + payload. Like the firmware
(SerialWifiInterface), it serves one client at a time: a new connection
drops the previous one.

The proxy uses meshcore's real TCPConnection against it.
"""

import asyncio
import socket
import sys
from unittest.mock import patch

import pytest

from meshcore_proxy import cli
from meshcore_proxy.proxy import EventLogLevel, MeshCoreProxy

from .test_multi_client import (
    ADVERT,
    APP_START,
    BATTERY,
    GET_BATT,
    GET_CONTACTS,
    MSG_WAITING,
    SELF_INFO,
    SYNC,
    Client,
    SimRadio,
    contact_msg,
    wait_for,
)


def frame(payload: bytes) -> bytes:
    """A radio -> app frame, as the firmware writes it."""
    return b">" + len(payload).to_bytes(2, "little") + payload


class FakeWifiRadio:
    """A MeshCore WiFi companion radio on 127.0.0.1."""

    def __init__(self):
        self.sim = SimRadio()  # reply logic and offline message queue
        self.server = None
        self.port = None
        self.connections = 0  # connections accepted so far
        self.writer = None  # the current client
        self.received = []  # every command payload, in order
        self.coalesce = False  # write all reply frames in one TCP segment

    async def start(self, port=0):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", port)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self):
        if self.writer:
            self.writer.close()
        self.server.close()
        await self.server.wait_closed()

    @property
    def client_connected(self) -> bool:
        return self.writer is not None and not self.writer.is_closing()

    async def _serve(self, reader, writer):
        # New client replaces the old one, as in SerialWifiInterface
        if self.writer is not None:
            self.writer.close()
        self.writer = writer
        self.connections += 1
        buf = b""
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    return
                buf += chunk
                while len(buf) >= 3:
                    assert buf[0:1] == b"<", f"bad frame type {buf[0:1]!r}"
                    size = int.from_bytes(buf[1:3], "little")
                    if len(buf) < 3 + size:
                        break
                    payload, buf = buf[3 : 3 + size], buf[3 + size :]
                    self.received.append(payload)
                    self._reply(writer, self.sim._replies(payload))
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            if self.writer is writer:
                self.writer = None
            writer.close()

    def _reply(self, writer, frames):
        if self.coalesce:
            writer.write(b"".join(frame(f) for f in frames))
        else:
            for f in frames:
                writer.write(frame(f))

    def push(self, payload: bytes):
        """Send an unsolicited frame to the current client."""
        self.writer.write(frame(payload))

    def receive_message(self, payload: bytes):
        """A message arrives over the mesh."""
        self.sim.offline_queue.append(payload)
        self.push(MSG_WAITING)

    def drop_client(self):
        """The radio closes the connection (reboot, WiFi hiccup...)."""
        self.writer.close()


@pytest.fixture
async def wifi_rig():
    """A fake WiFi radio and a proxy connected to it over TCP."""
    radio = FakeWifiRadio()
    await radio.start()
    proxy = MeshCoreProxy(
        tcp_radio_host="127.0.0.1",
        tcp_radio_port=radio.port,
        event_log_level=EventLogLevel.OFF,
        tcp_port=0,
    )
    proxy.RESPONSE_TIMEOUT = 0.5
    task = asyncio.create_task(proxy.run())
    clients = []

    async def connect(auto_fetch=False):
        port = proxy._tcp_server.sockets[0].getsockname()[1]
        client = await Client.connect(port, auto_fetch)
        clients.append(client)
        await wait_for(lambda: len(proxy._clients) >= len(clients))
        return client

    try:
        await wait_for(lambda: proxy._radio_connected and proxy._tcp_server is not None)
        yield proxy, radio, connect
    finally:
        for client in clients:
            await client.close()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await radio.stop()


async def test_commands_and_replies_cross_the_tcp_link(wifi_rig):
    proxy, radio, connect = wifi_rig
    client = await connect()

    await client.send(APP_START)
    await wait_for(lambda: SELF_INFO in client.frames)
    await client.send(GET_BATT)
    await wait_for(lambda: BATTERY in client.frames)

    assert radio.received == [APP_START, GET_BATT]
    assert client.frames == [SELF_INFO, BATTERY]


async def test_replies_route_to_sender_and_pushes_to_all(wifi_rig):
    proxy, radio, connect = wifi_rig
    a = await connect()
    b = await connect()

    await a.send(GET_BATT)
    await wait_for(lambda: BATTERY in a.frames)
    radio.push(ADVERT)
    await wait_for(lambda: ADVERT in a.frames and ADVERT in b.frames)

    assert a.frames == [BATTERY, ADVERT]
    assert b.frames == [ADVERT]


async def test_frames_coalesced_in_one_segment_are_split(wifi_rig):
    """A contacts stream written in one TCP segment still arrives frame by frame."""
    proxy, radio, connect = wifi_rig
    radio.coalesce = True
    client = await connect()

    await client.send(GET_CONTACTS)
    await wait_for(lambda: any(f[0] == 0x04 for f in client.frames))

    assert [f[0] for f in client.frames] == [0x02, 0x03, 0x03, 0x03, 0x04]


async def test_mesh_messages_fan_out_to_every_client(wifi_rig):
    proxy, radio, connect = wifi_rig
    a = await connect(auto_fetch=True)
    b = await connect(auto_fetch=True)

    msg = contact_msg("hello over wifi")
    radio.receive_message(msg)

    await wait_for(lambda: msg in a.messages() and msg in b.messages())
    # The proxy drained the radio once; it did not forward each client's SYNC.
    assert radio.received.count(SYNC) == 2  # the message, then NO_MORE_MSGS


async def test_reconnects_when_radio_drops_the_connection(wifi_rig):
    proxy, radio, connect = wifi_rig
    client = await connect()
    assert radio.connections == 1

    radio.drop_client()
    await wait_for(lambda: not proxy._radio_connected)
    await wait_for(lambda: proxy._radio_connected and radio.connections == 2, timeout=5)

    # Clients stay connected to the proxy and keep working, and each event
    # arrives once (the dropped connection is not left delivering too).
    await client.send(GET_BATT)
    await wait_for(lambda: BATTERY in client.frames)
    radio.push(ADVERT)
    await wait_for(lambda: ADVERT in client.frames)
    await asyncio.sleep(0.2)
    assert client.frames == [BATTERY, ADVERT]


async def test_repeated_reconnects_keep_a_single_radio_connection(wifi_rig):
    """Regression guard in the spirit of #23, for the TCP backend."""
    proxy, radio, connect = wifi_rig
    client = await connect()

    for n in range(3):
        old = proxy._radio_connection
        # A transport-level error report while the socket stays up
        await old._disconnect_callback("tcp_no_response")
        await wait_for(lambda n=n: proxy._radio_connected and radio.connections == n + 2, timeout=5)
        assert old.transport is None, "replaced connection was not closed"

    radio.push(ADVERT)
    await wait_for(lambda: ADVERT in client.frames)
    await asyncio.sleep(0.2)
    assert client.frames == [ADVERT]


async def test_reconnects_after_radio_restarts():
    """The radio goes away entirely, then comes back on the same port."""
    radio = FakeWifiRadio()
    await radio.start()
    port = radio.port
    proxy = MeshCoreProxy(
        tcp_radio_host="127.0.0.1",
        tcp_radio_port=port,
        event_log_level=EventLogLevel.OFF,
        tcp_port=0,
    )
    # Skip the real backoff: retry right away
    real_sleep = asyncio.sleep

    async def fast_sleep(delay, *args, **kwargs):
        await real_sleep(min(delay, 0.05), *args, **kwargs)

    with patch("meshcore_proxy.proxy.asyncio.sleep", fast_sleep):
        task = asyncio.create_task(proxy.run())
        try:
            await wait_for(lambda: proxy._radio_connected)
            await radio.stop()
            await wait_for(lambda: not proxy._radio_connected)

            restarted = FakeWifiRadio()
            await restarted.start(port)
            try:
                await wait_for(lambda: proxy._radio_connected, timeout=5)
                assert restarted.connections == 1
            finally:
                await restarted.stop()
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


async def test_keepalive_is_enabled_on_radio_socket(wifi_rig):
    proxy, radio, connect = wifi_rig
    sock = proxy._radio_connection.transport.get_extra_info("socket")
    assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0
    if hasattr(socket, "TCP_KEEPIDLE"):
        assert (
            sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE)
            == MeshCoreProxy.RADIO_TCP_KEEPALIVE_IDLE
        )


async def test_connect_attempt_times_out():
    """An unreachable radio does not hang the connect loop."""

    class HangingConnection:
        def __init__(self, host, port):
            self.disconnects = 0

        def set_reader(self, reader):
            pass

        def set_disconnect_callback(self, callback):
            pass

        async def connect(self):
            await asyncio.Event().wait()

        async def disconnect(self):
            self.disconnects += 1

    made = []

    def factory(host, port):
        made.append(HangingConnection(host, port))
        return made[-1]

    proxy = MeshCoreProxy(tcp_radio_host="192.0.2.1", event_log_level=EventLogLevel.OFF)
    proxy.RADIO_TCP_CONNECT_TIMEOUT = 0.1
    with patch("meshcore_proxy.proxy.TCPConnection", side_effect=factory):
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(asyncio.TimeoutError):
            # The outer bound only keeps a regression from hanging the suite
            await asyncio.wait_for(proxy._connect_radio(), timeout=2)
        assert loop.time() - started < 1

    assert proxy.tcp_radio_port == MeshCoreProxy.DEFAULT_RADIO_TCP_PORT
    assert proxy._radio_connection is None
    assert not proxy._radio_connected
    assert made[0].disconnects == 1


# CLI


@pytest.mark.parametrize(
    "value, expected",
    [
        ("192.168.1.50", ("192.168.1.50", 5000)),
        ("192.168.1.50:5100", ("192.168.1.50", 5100)),
        ("meshcore.local", ("meshcore.local", 5000)),
        ("meshcore.local:4000", ("meshcore.local", 4000)),
        ("fe80::1", ("fe80::1", 5000)),
        ("[fe80::1]", ("fe80::1", 5000)),
        ("[fe80::1]:5100", ("fe80::1", 5100)),
    ],
)
def test_parse_host_port(value, expected):
    assert cli.parse_host_port(value, 5000) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        ":5000",
        "host:",
        "host:abc",
        "host:0",
        "host:70000",
        "[fe80::1",
        "[fe80::1]x",
        "[nothex]:1",
    ],
)
def test_parse_host_port_rejects(value):
    with pytest.raises(ValueError):
        cli.parse_host_port(value, 5000)


RADIO_VARS = ("SERIAL_PORT", "BLE_ADDRESS", "TCP_RADIO", "TCP_PORT")


@pytest.fixture
def clean_env(monkeypatch):
    for var in RADIO_VARS:
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def _parse(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["meshcore-proxy", *argv])
    return cli.parse_args()


def test_cli_tcp_flag(clean_env):
    args = _parse(clean_env, "--tcp", "192.168.1.50:5100")
    assert (args.tcp_host, args.tcp_port) == ("192.168.1.50", 5100)
    assert args.serial is None and args.ble is None


def test_cli_tcp_default_port(clean_env):
    args = _parse(clean_env, "--tcp", "meshcore.local")
    assert (args.tcp_host, args.tcp_port) == ("meshcore.local", 5000)


def test_cli_tcp_from_env(clean_env):
    clean_env.setenv("TCP_RADIO", "10.0.0.7")
    args = _parse(clean_env)
    assert (args.tcp_host, args.tcp_port) == ("10.0.0.7", 5000)


def test_cli_flag_overrides_other_backend_env(clean_env):
    clean_env.setenv("SERIAL_PORT", "/dev/ttyUSB0")
    args = _parse(clean_env, "--tcp", "10.0.0.7")
    assert args.serial is None
    assert args.tcp_host == "10.0.0.7"


def test_cli_several_env_vars_keep_serial_first(clean_env, capsys):
    clean_env.setenv("SERIAL_PORT", "/dev/ttyUSB0")
    clean_env.setenv("TCP_RADIO", "10.0.0.7")
    args = _parse(clean_env)
    assert args.serial == "/dev/ttyUSB0"
    assert args.tcp is None and args.tcp_host is None
    assert "SERIAL_PORT, TCP_RADIO" in capsys.readouterr().err


def test_cli_backends_are_mutually_exclusive(clean_env):
    with pytest.raises(SystemExit):
        _parse(clean_env, "--serial", "/dev/ttyUSB0", "--tcp", "10.0.0.7")


def test_cli_requires_a_backend(clean_env):
    with pytest.raises(SystemExit):
        _parse(clean_env)


def test_cli_rejects_bad_tcp_address(clean_env):
    with pytest.raises(SystemExit):
        _parse(clean_env, "--tcp", "host:notaport")


@pytest.mark.parametrize("target", ["localhost", "127.0.0.1", "[::1]:5000"])
def test_cli_rejects_connecting_to_itself(clean_env, target):
    with pytest.raises(SystemExit):
        _parse(clean_env, "--tcp", target)


def test_cli_allows_local_radio_on_other_port(clean_env):
    args = _parse(clean_env, "--tcp", "127.0.0.1:5000", "--port", "5001")
    assert (args.tcp_host, args.tcp_port, args.port) == ("127.0.0.1", 5000, 5001)
