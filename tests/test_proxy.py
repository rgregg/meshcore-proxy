import asyncio
import json
import logging
from unittest.mock import patch

import pytest
from meshcore_proxy.proxy import (
    CommandKind,
    EventLogLevel,
    MeshCoreProxy,
    QueuedCommand,
    TCPClient,
)


class MockRadio:
    def __init__(self, connect_fails=0):
        self.connect_fails = connect_fails
        self.connect_attempts = 0
        self.is_connected = False
        self.on_disconnect = None
        self.on_receive = None
        self.send_buffer = []
        # Optional function giving the radio's reply frame for a command
        self.reply = None

    async def connect(self):
        self.connect_attempts += 1
        if self.connect_attempts <= self.connect_fails:
            raise ConnectionError("Failed to connect")
        self.is_connected = True
        return "mock-radio"

    async def disconnect(self):
        self.is_connected = False
        if self.on_disconnect:
            result = self.on_disconnect()
            if asyncio.iscoroutine(result):
                await result

    async def send(self, data):
        if not self.is_connected:
            raise ConnectionError("Not connected")
        self.send_buffer.append(data)
        if self.reply and self.on_receive:
            asyncio.get_running_loop().create_task(self.on_receive(self.reply(data)))

    def set_disconnect_callback(self, handler):
        self.on_disconnect = handler

    def set_reader(self, reader):
        self.on_receive = reader.handle_rx


@pytest.mark.asyncio
@patch("meshcore_proxy.proxy.SerialConnection")
async def test_initial_connection_failure_and_reconnect(mock_serial_connection):
    """
    Tests that the proxy attempts to reconnect if the initial connection fails.
    """
    mock_radio = MockRadio(connect_fails=1)
    mock_serial_connection.return_value = mock_radio

    proxy = MeshCoreProxy(
        serial_port="/dev/ttyUSB0",
        event_log_level=EventLogLevel.OFF,
        tcp_port=5001,
    )

    proxy_task = asyncio.create_task(proxy.run())
    await asyncio.sleep(6)

    assert proxy._radio_connected
    assert mock_radio.connect_attempts == 2

    proxy_task.cancel()
    try:
        await proxy_task
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
@patch("meshcore_proxy.proxy.SerialConnection")
async def test_disconnection_and_reconnection(mock_serial_connection):
    """
    Tests that the proxy reconnects after a disconnection.
    """
    mock_radio = MockRadio(connect_fails=0)
    mock_serial_connection.return_value = mock_radio

    proxy = MeshCoreProxy(
        serial_port="/dev/ttyUSB0",
        event_log_level=EventLogLevel.OFF,
        tcp_port=5002,
    )

    proxy_task = asyncio.create_task(proxy.run())
    await asyncio.sleep(1)
    assert proxy._radio_connected

    await mock_radio.disconnect()
    assert not proxy._radio_connected

    await asyncio.sleep(6)
    assert proxy._radio_connected

    proxy_task.cancel()
    try:
        await proxy_task
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
@patch("meshcore_proxy.proxy.SerialConnection")
async def test_backoff_delay(mock_serial_connection):
    """
    Tests that the backoff delay increases after each failed attempt.
    """
    mock_radio = MockRadio(connect_fails=2)
    mock_serial_connection.return_value = mock_radio

    proxy = MeshCoreProxy(
        serial_port="/dev/ttyUSB0",
        event_log_level=EventLogLevel.OFF,
        tcp_port=5003,
    )

    start_time = asyncio.get_event_loop().time()
    proxy_task = asyncio.create_task(proxy.run())

    await asyncio.sleep(16)

    end_time = asyncio.get_event_loop().time()
    duration = end_time - start_time

    assert proxy._radio_connected
    assert mock_radio.connect_attempts == 3
    assert duration > 15

    proxy_task.cancel()
    try:
        await proxy_task
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
@patch("meshcore_proxy.proxy.SerialConnection")
async def test_commands_serialized_through_queue(mock_serial_connection):
    """
    Tests that commands from multiple clients are serialized through the queue
    and arrive at the radio one at a time in FIFO order.
    """
    mock_radio = MockRadio(connect_fails=0)
    mock_radio.reply = lambda data: b"\x00"  # OK
    mock_serial_connection.return_value = mock_radio

    proxy = MeshCoreProxy(
        serial_port="/dev/ttyUSB0",
        event_log_level=EventLogLevel.OFF,
        tcp_port=5010,
    )

    proxy_task = asyncio.create_task(proxy.run())
    await asyncio.sleep(1)
    assert proxy._radio_connected

    # Enqueue three commands
    payload_a = b"\x01"  # CMD_APPSTART
    payload_b = b"\x14"  # CMD_GET_BATTERY
    payload_c = b"\x05"  # CMD_GET_TIME

    for payload in (payload_a, payload_b, payload_c):
        await proxy._command_queue.put(QueuedCommand(CommandKind.RADIO, None, payload))

    # Give the worker time to process
    await asyncio.sleep(0.5)

    assert mock_radio.send_buffer == [payload_a, payload_b, payload_c]

    proxy_task.cancel()
    try:
        await proxy_task
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
@patch("meshcore_proxy.proxy.SerialConnection")
async def test_tcp_client_commands_go_through_queue(mock_serial_connection):
    """
    Tests that commands received from a TCP client are routed through the
    command queue rather than sent directly to the radio.
    """
    mock_radio = MockRadio(connect_fails=0)
    mock_serial_connection.return_value = mock_radio

    proxy = MeshCoreProxy(
        serial_port="/dev/ttyUSB0",
        event_log_level=EventLogLevel.OFF,
        tcp_port=5011,
    )

    proxy_task = asyncio.create_task(proxy.run())
    await asyncio.sleep(1)
    assert proxy._radio_connected

    # Connect a TCP client and send a framed command
    reader, writer = await asyncio.open_connection("127.0.0.1", 5011)

    # Send a framed CMD_APPSTART: 0x3c + 2-byte size (1, little-endian) + payload
    payload = b"\x01"
    frame = b"\x3c" + len(payload).to_bytes(2, byteorder="little") + payload
    writer.write(frame)
    await writer.drain()

    # Give time for processing
    await asyncio.sleep(0.5)

    assert mock_radio.send_buffer == [payload]

    writer.close()
    await writer.wait_closed()

    proxy_task.cancel()
    try:
        await proxy_task
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
@patch("meshcore_proxy.proxy.SerialConnection")
async def test_commands_dropped_when_radio_disconnected(mock_serial_connection):
    """
    Tests that commands enqueued while the radio is disconnected are dropped
    with a warning rather than causing errors.
    """
    mock_radio = MockRadio(connect_fails=0)
    mock_serial_connection.return_value = mock_radio

    proxy = MeshCoreProxy(
        serial_port="/dev/ttyUSB0",
        event_log_level=EventLogLevel.OFF,
        tcp_port=5012,
    )

    proxy_task = asyncio.create_task(proxy.run())
    await asyncio.sleep(1)
    assert proxy._radio_connected

    # Disconnect the radio and prevent reconnection
    mock_radio.connect_fails = 999
    await mock_radio.disconnect()
    assert not proxy._radio_connected

    # Record send count before enqueuing
    send_count_before = len(mock_radio.send_buffer)

    # Enqueue a command while disconnected
    await proxy._command_queue.put(QueuedCommand(CommandKind.RADIO, None, b"\x01"))

    # Give the worker time to process
    await asyncio.sleep(0.5)

    # Command should not appear in send buffer (it was dropped)
    assert len(mock_radio.send_buffer) == send_count_before

    proxy_task.cancel()
    try:
        await proxy_task
    except asyncio.CancelledError:
        pass


def test_frame_payload_uses_server_direction_byte():
    """
    Tests that _frame_payload uses 0x3E (server -> client direction byte)
    per the MeshCore TCP framing protocol.
    """
    proxy = MeshCoreProxy(serial_port="/dev/ttyUSB0")
    payload = b"\x05\x01\x02"
    framed = proxy._frame_payload(payload)

    assert framed[0:1] == b"\x3e", "Direction byte should be 0x3E (server -> client)"
    assert framed[1:3] == len(payload).to_bytes(2, byteorder="little"), "Size should be little-endian"
    assert framed[3:] == payload, "Payload should follow header unchanged"


def test_parse_tcp_frame_accepts_valid_header():
    """
    Tests that _parse_tcp_frame accepts frames with 0x3C direction byte.
    """
    proxy = MeshCoreProxy(serial_port="/dev/ttyUSB0")
    client = TCPClient(reader=None, writer=None, addr=("127.0.0.1", 9999))

    payload = b"\x01\x02\x03"
    frame = b"\x3c" + len(payload).to_bytes(2, byteorder="little") + payload

    result = proxy._parse_tcp_frame(client, frame)
    assert result == [payload]


def test_parse_tcp_frame_rejects_invalid_header():
    """
    Tests that _parse_tcp_frame discards frames with wrong direction byte.
    """
    proxy = MeshCoreProxy(serial_port="/dev/ttyUSB0")
    client = TCPClient(reader=None, writer=None, addr=("127.0.0.1", 9999))

    payload = b"\x01\x02\x03"
    # Use 0x3E (server -> client) instead of 0x3C (client -> server)
    bad_frame = b"\x3e" + len(payload).to_bytes(2, byteorder="little") + payload

    result = proxy._parse_tcp_frame(client, bad_frame)
    assert result == [], "Frame with wrong direction byte should be discarded"


@pytest.mark.asyncio
@patch("meshcore_proxy.proxy.SerialConnection")
async def test_virtualized_channels_rewrite_set_channel(mock_serial_connection):
    """
    Tests that with virtualize_channels enabled, SET_CHANNEL commands get
    rewritten with physical slot indices.
    """
    mock_radio = MockRadio(connect_fails=0)
    mock_serial_connection.return_value = mock_radio

    proxy = MeshCoreProxy(
        serial_port="/dev/ttyUSB0",
        event_log_level=EventLogLevel.OFF,
        tcp_port=5020,
        virtualize_channels=True,
    )

    proxy_task = asyncio.create_task(proxy.run())
    await asyncio.sleep(1)
    assert proxy._radio_connected

    # Connect TCP client and send SET_CHANNEL
    reader, writer = await asyncio.open_connection("127.0.0.1", 5020)

    # Build SET_CHANNEL(virtual_idx=5, "TestChannel")
    from hashlib import sha256
    name = "TestChannel"
    name_bytes = name.encode("utf-8")[:32].ljust(32, b"\x00")
    secret = sha256(name.encode("utf-8")).digest()[:16]
    payload = b"\x20\x05" + name_bytes + secret
    frame = b"\x3c" + len(payload).to_bytes(2, byteorder="little") + payload

    writer.write(frame)
    await writer.drain()
    await asyncio.sleep(0.5)

    # Radio should receive SET_CHANNEL with a physical index (not necessarily 5)
    assert len(mock_radio.send_buffer) == 1
    sent = mock_radio.send_buffer[0]
    assert sent[0] == 0x20, "Command type preserved"
    assert sent[2:] == payload[2:], "Config bytes preserved"
    physical_idx = sent[1]
    assert 0 <= physical_idx < 40

    writer.close()
    await writer.wait_closed()

    proxy_task.cancel()
    try:
        await proxy_task
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
@patch("meshcore_proxy.proxy.SerialConnection")
async def test_virtualized_channels_dedup_suppresses_radio_command(mock_serial_connection):
    """
    Tests that duplicate SET_CHANNEL from a second client is suppressed
    (not sent to radio).
    """
    mock_radio = MockRadio(connect_fails=0)
    mock_serial_connection.return_value = mock_radio

    proxy = MeshCoreProxy(
        serial_port="/dev/ttyUSB0",
        event_log_level=EventLogLevel.OFF,
        tcp_port=5021,
        virtualize_channels=True,
    )

    proxy_task = asyncio.create_task(proxy.run())
    await asyncio.sleep(1)
    assert proxy._radio_connected

    # Build the same SET_CHANNEL payload for both clients
    from hashlib import sha256
    name = "SharedChannel"
    name_bytes = name.encode("utf-8")[:32].ljust(32, b"\x00")
    secret = sha256(name.encode("utf-8")).digest()[:16]
    payload = b"\x20\x00" + name_bytes + secret
    frame = b"\x3c" + len(payload).to_bytes(2, byteorder="little") + payload

    # Client A sends SET_CHANNEL
    reader_a, writer_a = await asyncio.open_connection("127.0.0.1", 5021)
    writer_a.write(frame)
    await writer_a.drain()
    await asyncio.sleep(0.5)
    assert len(mock_radio.send_buffer) == 1, "First SET_CHANNEL sent to radio"

    # Client B sends identical SET_CHANNEL
    reader_b, writer_b = await asyncio.open_connection("127.0.0.1", 5021)
    writer_b.write(frame)
    await writer_b.drain()
    await asyncio.sleep(0.5)
    assert len(mock_radio.send_buffer) == 1, "Dedup: second SET_CHANNEL NOT sent to radio"

    writer_a.close()
    writer_b.close()
    await writer_a.wait_closed()
    await writer_b.wait_closed()

    proxy_task.cancel()
    try:
        await proxy_task
    except asyncio.CancelledError:
        pass


class FakeAir:
    """The radio side of the link: every live connection hears every event.

    A real BLEConnection whose link is never closed keeps its notification
    subscription (and, on Linux, its D-Bus connection), so it keeps delivering
    events even after the proxy has stopped using it.
    """

    def __init__(self):
        self.connections = []

    def live(self):
        return [c for c in self.connections if c.link_up]

    async def emit(self, payload: bytes):
        for connection in self.live():
            await connection.reader.handle_rx(payload)


class FakeBleConnection:
    def __init__(self, air, disconnect_error=None):
        self.air = air
        self.link_up = False
        self.reader = None
        self.on_disconnect = None
        self.disconnect_calls = 0
        self.disconnect_error = disconnect_error

    async def connect(self):
        self.link_up = True
        return "AA:BB:CC:DD:EE:FF"

    async def disconnect(self):
        self.disconnect_calls += 1
        if self.disconnect_error:
            raise self.disconnect_error
        self.link_up = False

    async def send(self, data):
        pass

    def set_disconnect_callback(self, handler):
        self.on_disconnect = handler

    def set_reader(self, reader):
        self.reader = reader

    async def report_write_timeout(self):
        # What meshcore's BLEConnection.send() does on a write timeout: it
        # reports a disconnect but leaves the link (and notify session) up.
        await self.on_disconnect("ble_write_timeout")


async def _wait_for(predicate, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.05)


async def _read_frames(reader, timeout=0.5):
    """Read all complete frames that arrive within the timeout."""
    data = b""
    try:
        while True:
            chunk = await asyncio.wait_for(reader.read(4096), timeout=timeout)
            if not chunk:
                break
            data += chunk
    except asyncio.TimeoutError:
        pass
    frames = []
    while len(data) >= 3:
        assert data[0:1] == b"\x3e"
        size = int.from_bytes(data[1:3], "little")
        frames.append(data[3 : 3 + size])
        data = data[3 + size :]
    return frames


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect_error", [None, RuntimeError("D-Bus gone")])
async def test_ble_reconnects_deliver_each_event_once(disconnect_error):
    """Regression test for #23: N BLE reconnects must not multiply events.

    Also checks every replaced connection was closed, so its BleakClient (and
    its D-Bus connection on Linux) is released instead of leaking. If closing
    fails, the stale connection's events must still be ignored.
    """
    air = FakeAir()

    def factory(*args, **kwargs):
        connection = FakeBleConnection(air, disconnect_error=disconnect_error)
        air.connections.append(connection)
        return connection

    reconnects = 3
    with patch("meshcore_proxy.proxy.BLEConnection", side_effect=factory):
        proxy = MeshCoreProxy(
            ble_address="AA:BB:CC:DD:EE:FF",
            event_log_level=EventLogLevel.OFF,
            tcp_port=5030 if disconnect_error is None else 5031,
        )
        proxy_task = asyncio.create_task(proxy.run())
        try:
            await _wait_for(lambda: proxy._radio_connected)

            for n in range(reconnects):
                await air.connections[-1].report_write_timeout()
                assert not proxy._radio_connected
                await _wait_for(
                    lambda n=n: proxy._radio_connected and len(air.connections) == n + 2
                )

            reader, writer = await asyncio.open_connection("127.0.0.1", proxy.tcp_port)
            await _wait_for(lambda: len(proxy._clients) == 1)

            battery = b"\x0c\xb7\x10"
            await air.emit(battery)
            frames = await _read_frames(reader)
            assert frames == [battery], f"expected one delivery, got {len(frames)}"

            writer.close()
            await writer.wait_closed()

            assert len(air.connections) == reconnects + 1
            for old in air.connections[:-1]:
                assert old.disconnect_calls == 1, "replaced connection was not closed"
            if disconnect_error is None:
                assert air.live() == [air.connections[-1]]
        finally:
            proxy_task.cancel()
            try:
                await proxy_task
            except asyncio.CancelledError:
                pass

    # Shutdown closes the last connection too.
    assert air.connections[-1].disconnect_calls == 1


# Event log output (issue #28): readable lines are DEBUG log records.

PROXY_LOGGER = "meshcore_proxy.proxy"
# CMD_APPSTART with an app name that has a line break in it.
APPSTART_PAYLOAD = b"\x01\x01" + b"\x00" * 6 + b"\nMeshCoreOpen"


def _event_proxy(level, json_mode=False):
    return MeshCoreProxy(
        serial_port="/dev/ttyUSB0", event_log_level=level, event_log_json=json_mode
    )


def _event_records(caplog):
    return [r for r in caplog.records if r.name == PROXY_LOGGER]


def test_event_summary_logged_at_debug(caplog, capsys):
    caplog.set_level(logging.DEBUG, logger=PROXY_LOGGER)
    proxy = _event_proxy(EventLogLevel.SUMMARY)

    proxy._log_event("TO_RADIO", 0x14, b"\x14")
    proxy._log_event("FROM_RADIO", 0x0C, b"\x0c" + b"\x00" * 10)

    records = _event_records(caplog)
    assert [r.levelno for r in records] == [logging.DEBUG, logging.DEBUG]
    assert records[0].getMessage() == "-> CMD_GET_BATTERY"
    assert records[1].getMessage().startswith("<- BATTERY")
    assert capsys.readouterr().out == ""


def test_event_verbose_hex_logged_at_debug(caplog, capsys):
    caplog.set_level(logging.DEBUG, logger=PROXY_LOGGER)
    proxy = _event_proxy(EventLogLevel.VERBOSE)

    proxy._log_event("TO_RADIO", 0x14, b"\x14")
    proxy._log_event("TO_RADIO", 0x01, APPSTART_PAYLOAD)

    records = _event_records(caplog)
    assert all(r.levelno == logging.DEBUG for r in records)
    messages = [r.getMessage() for r in records]
    assert messages[0] == "-> CMD_GET_BATTERY [1 bytes]: 14"
    assert messages[-1] == f"   [{len(APPSTART_PAYLOAD)} bytes]: {APPSTART_PAYLOAD.hex()}"
    assert capsys.readouterr().out == ""


def test_event_line_breaks_are_escaped(caplog):
    caplog.set_level(logging.DEBUG, logger=PROXY_LOGGER)
    proxy = _event_proxy(EventLogLevel.SUMMARY)

    proxy._log_event("TO_RADIO", 0x01, APPSTART_PAYLOAD)

    (record,) = _event_records(caplog)
    message = record.getMessage()
    assert "\n" not in message and "\r" not in message
    assert "\\nMeshCoreOpen" in message


@pytest.mark.parametrize("level", [logging.INFO, logging.WARNING, logging.ERROR])
@pytest.mark.parametrize("event_level", [EventLogLevel.SUMMARY, EventLogLevel.VERBOSE])
def test_event_lines_suppressed_above_debug(caplog, capsys, level, event_level):
    caplog.set_level(level, logger=PROXY_LOGGER)
    proxy = _event_proxy(event_level)

    proxy._log_event("TO_RADIO", 0x14, b"\x14")
    proxy._log_event("TO_RADIO", 0x01, APPSTART_PAYLOAD)

    assert _event_records(caplog) == []
    assert capsys.readouterr().out == ""


def test_event_json_stays_on_stdout(caplog, capsys):
    caplog.set_level(logging.INFO, logger=PROXY_LOGGER)
    proxy = _event_proxy(EventLogLevel.SUMMARY, json_mode=True)

    proxy._log_event("TO_RADIO", 0x14, b"\x14")

    assert _event_records(caplog) == []
    line = json.loads(capsys.readouterr().out)
    assert line["packet_type"] == "CMD_GET_BATTERY"
