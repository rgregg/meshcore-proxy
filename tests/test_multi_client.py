"""Multi-client tests: per-client message queues and reply routing (#10, #21).

A simulated companion radio answers commands the way the firmware does, and
several TCP clients talk to it through the proxy at the same time.
"""

import asyncio
from hashlib import sha256
from unittest.mock import patch

import pytest

from meshcore_proxy.channel_virtualizer import ChannelSlotAllocator
from meshcore_proxy.proxy import EventLogLevel, MeshCoreProxy

# Commands (client -> radio)
APP_START = b"\x01\x03" + b"\x00" * 6 + b"test"
SEND_CHAN_MSG = 0x03
GET_CONTACTS = b"\x04"
SYNC = b"\x0a"
REBOOT = b"\x13reboot"
GET_BATT = b"\x14"
SELF_TELEMETRY = b"\x27\x00\x00\x00"

# Replies (radio -> client)
OK = b"\x00"
CONTACTS_START = 0x02
CONTACT = 0x03
END_OF_CONTACTS = 0x04
SELF_INFO = b"\x05" + b"\x11" * 20
NO_MORE = b"\x0a"
BATTERY = b"\x0c\xb7\x10"
TELEMETRY = b"\x8b\x00" + b"\x22" * 6 + b"\x01\x74\x01\x9a"
MSG_WAITING = b"\x83"
ADVERT = b"\x80" + b"\x33" * 32


def contact_msg(text: str) -> bytes:
    """A CONTACT_MSG_RECV_V3 frame."""
    return b"\x10\x28\x00\x00" + b"\xaa" * 6 + b"\xff\x00" + b"\x01\x02\x03\x04" + text.encode()


def channel_msg(idx: int, text: str) -> bytes:
    """A CHANNEL_MSG_RECV_V3 frame for channel slot ``idx``."""
    return b"\x11\x28\x00\x00" + bytes([idx]) + b"\xff\x00" + b"\x01\x02\x03\x04" + text.encode()


def set_channel(idx: int, name: str) -> bytes:
    name_bytes = name.encode()[:32].ljust(32, b"\x00")
    return b"\x20" + bytes([idx]) + name_bytes + sha256(name.encode()).digest()[:16]


class SimRadio:
    """A companion radio that answers commands like the firmware does.

    Every command gets one reply frame, except GET_CONTACTS (a stream ending
    in END_OF_CONTACTS) and REBOOT (no reply). Incoming mesh messages go on an
    offline queue, announced with MESSAGES_WAITING, and come off it one per
    SYNC_NEXT_MESSAGE.
    """

    def __init__(self, contacts=3, frame_delay=0.01):
        self.reader = None
        self.on_disconnect = None
        self.sent = []  # every command the radio received, in order
        self.log = []  # ("cmd", payload) / ("frame", payload), in order
        self.offline_queue = []
        self.contacts = contacts
        self.frame_delay = frame_delay
        self.silent = set()  # command codes the radio never answers
        self.connected = False

    # Connection interface used by the proxy
    async def connect(self):
        self.connected = True
        return "sim-radio"

    async def disconnect(self):
        self.connected = False

    def set_reader(self, reader):
        self.reader = reader

    def set_disconnect_callback(self, handler):
        self.on_disconnect = handler

    async def send(self, data):
        self.sent.append(data)
        self.log.append(("cmd", data))
        frames = self._replies(data)
        if frames:
            asyncio.get_running_loop().create_task(self._emit_all(frames))

    # Radio behaviour
    def _replies(self, cmd: bytes) -> list:
        code = cmd[0]
        if code in self.silent or cmd == REBOOT:
            return []
        if cmd == SYNC:
            return [self.offline_queue.pop(0) if self.offline_queue else NO_MORE]
        if cmd == GET_CONTACTS:
            frames = [bytes([CONTACTS_START]) + self.contacts.to_bytes(4, "little")]
            frames += [bytes([CONTACT, n]) + b"\x00" * 10 for n in range(self.contacts)]
            frames.append(bytes([END_OF_CONTACTS]) + b"\x00" * 4)
            return frames
        if cmd == SELF_TELEMETRY:
            return [TELEMETRY]
        if code == 0x01:
            return [SELF_INFO]
        if code == 0x14:
            return [BATTERY]
        return [OK]

    async def _emit_all(self, frames):
        for frame in frames:
            await asyncio.sleep(self.frame_delay)
            await self.emit(frame)

    async def emit(self, frame: bytes):
        self.log.append(("frame", frame))
        await self.reader.handle_rx(frame)

    async def receive_message(self, frame: bytes):
        """A message arrives over the mesh."""
        self.offline_queue.append(frame)
        await self.emit(MSG_WAITING)

    def count(self, cmd: bytes) -> int:
        return sum(1 for c in self.sent if c == cmd)


class Client:
    """A TCP client of the proxy that records every frame it receives."""

    def __init__(self, reader, writer, auto_fetch=False):
        self.reader = reader
        self.writer = writer
        self.frames = []
        self.syncs_sent = 0
        self.auto_fetch = auto_fetch
        self._task = asyncio.get_running_loop().create_task(self._read())

    @classmethod
    async def connect(cls, port, auto_fetch=False):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        return cls(reader, writer, auto_fetch)

    async def _read(self):
        buf = b""
        while True:
            chunk = await self.reader.read(4096)
            if not chunk:
                return
            buf += chunk
            while len(buf) >= 3:
                assert buf[0:1] == b"\x3e"
                size = int.from_bytes(buf[1:3], "little")
                if len(buf) < 3 + size:
                    break
                frame = buf[3 : 3 + size]
                buf = buf[3 + size :]
                self.frames.append(frame)
                # Like meshcore_py / the apps: fetch until NO_MORE_MSGS
                if self.auto_fetch and (
                    frame == MSG_WAITING or frame[0] in (0x07, 0x08, 0x10, 0x11)
                ):
                    await self.send(SYNC)

    async def send(self, payload: bytes):
        if payload == SYNC:
            self.syncs_sent += 1
        self.writer.write(b"\x3c" + len(payload).to_bytes(2, "little") + payload)
        await self.writer.drain()

    def sync_replies(self):
        return [f for f in self.frames if f == NO_MORE or f[0] in (0x07, 0x08, 0x10, 0x11)]

    def messages(self):
        return [f for f in self.frames if f[0] in (0x07, 0x08, 0x10, 0x11)]

    async def close(self):
        self.writer.close()
        try:
            await self.writer.wait_closed()
        except Exception:
            pass
        self._task.cancel()


async def wait_for(predicate, timeout=3.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.02)


async def settle(seconds=0.3):
    await asyncio.sleep(seconds)


@pytest.fixture
async def rig():
    """A running proxy on a free port, backed by a SimRadio."""
    radio = SimRadio()
    clients = []
    with patch("meshcore_proxy.proxy.SerialConnection", return_value=radio):
        proxy = MeshCoreProxy(
            serial_port="/dev/ttyUSB0", event_log_level=EventLogLevel.OFF, tcp_port=0
        )
        proxy.RESPONSE_TIMEOUT = 0.5
        task = asyncio.create_task(proxy.run())
        await wait_for(lambda: proxy._radio_connected and proxy._tcp_server is not None)
        port = proxy._tcp_server.sockets[0].getsockname()[1]

        async def connect(auto_fetch=False):
            client = await Client.connect(port, auto_fetch)
            clients.append(client)
            await wait_for(lambda: len(proxy._clients) >= len([c for c in clients if c]))
            return client

        try:
            yield proxy, radio, connect
        finally:
            for client in clients:
                await client.close()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


async def test_message_fans_out_to_every_client(rig):
    proxy, radio, connect = rig
    clients = [await connect(auto_fetch=True) for _ in range(3)]

    await radio.receive_message(contact_msg("hello"))
    await radio.receive_message(channel_msg(0, "Bob: hi all"))

    for client in clients:
        await wait_for(lambda c=client: len(c.messages()) == 2)
    await settle()
    for client in clients:
        assert client.messages() == [contact_msg("hello"), channel_msg(0, "Bob: hi all")]
        # every fetch loop ends with NO_MORE_MSGS, answered by the proxy
        assert client.frames[-1] == NO_MORE
        # exactly one reply per sync this client sent; none of the others'
        assert len(client.sync_replies()) == client.syncs_sent
    # The proxy drained the radio itself; the radio's queue is empty.
    assert radio.offline_queue == []
    assert radio.count(SYNC) >= 3  # two messages + NO_MORE


async def test_client_sync_without_push_gets_nothing_twice(rig):
    proxy, radio, connect = rig
    a = await connect(auto_fetch=True)
    b = await connect(auto_fetch=False)

    await radio.receive_message(contact_msg("one"))
    await wait_for(lambda: len(a.messages()) == 1)
    await wait_for(lambda: MSG_WAITING in b.frames)
    await settle()
    assert b.messages() == [], "B is not sent replies to A's syncs"

    # B fetches later and still gets the message A already took.
    await b.send(SYNC)
    await wait_for(lambda: len(b.messages()) == 1)
    await b.send(SYNC)
    await wait_for(lambda: b.frames[-1] == NO_MORE)
    assert b.messages() == [contact_msg("one")]


async def test_reply_goes_only_to_sender(rig):
    proxy, radio, connect = rig
    a = await connect()
    b = await connect()

    await a.send(APP_START)
    await b.send(GET_BATT)
    await wait_for(lambda: a.frames and b.frames)
    await settle()

    assert a.frames == [SELF_INFO]
    assert b.frames == [BATTERY]


async def test_pushes_go_to_every_client(rig):
    proxy, radio, connect = rig
    a = await connect()
    b = await connect()

    await radio.emit(ADVERT)
    await wait_for(lambda: a.frames and b.frames)
    assert a.frames == [ADVERT]
    assert b.frames == [ADVERT]


async def test_contacts_stream_goes_only_to_sender_and_is_not_interleaved(rig):
    proxy, radio, connect = rig
    radio.contacts = 5
    a = await connect()
    b = await connect()

    await a.send(GET_CONTACTS)
    await asyncio.sleep(0.015)  # stream under way
    await b.send(GET_BATT)
    await radio.emit(ADVERT)  # a push in the middle of the stream

    await wait_for(lambda: any(f[0] == END_OF_CONTACTS for f in a.frames))
    await wait_for(lambda: BATTERY in b.frames)

    contacts_frames = [f for f in a.frames if f != ADVERT]
    assert contacts_frames[0][0] == CONTACTS_START
    assert [f[0] for f in contacts_frames[1:-1]] == [CONTACT] * 5
    assert contacts_frames[-1][0] == END_OF_CONTACTS
    assert ADVERT in a.frames
    assert b.frames == [ADVERT, BATTERY]

    # B's command reached the radio only after A's stream had finished.
    end_at = next(
        i for i, e in enumerate(radio.log) if e[0] == "frame" and e[1][0] == END_OF_CONTACTS
    )
    batt_at = radio.log.index(("cmd", GET_BATT))
    assert batt_at > end_at


async def test_client_disconnect_mid_transaction(rig):
    proxy, radio, connect = rig
    radio.contacts = 10
    radio.frame_delay = 0.02
    a = await connect()
    b = await connect()

    await a.send(GET_CONTACTS)
    await wait_for(lambda: len(a.frames) >= 2)
    await a.close()
    await wait_for(lambda: len(proxy._clients) == 1)
    await b.send(GET_BATT)

    await wait_for(lambda: BATTERY in b.frames)
    # None of A's contacts stream leaked to B.
    assert b.frames == [BATTERY]
    assert proxy._in_flight is None


async def test_queued_commands_of_disconnected_client_are_skipped(rig):
    proxy, radio, connect = rig
    radio.contacts = 10
    radio.frame_delay = 0.02
    a = await connect()
    b = await connect()

    await a.send(GET_CONTACTS)  # holds the queue for a while
    await wait_for(lambda: len(a.frames) >= 1)
    await b.send(APP_START)  # waits behind A's stream
    await settle(0.05)
    await b.close()
    await wait_for(lambda: len(proxy._clients) == 1)

    await wait_for(lambda: any(f[0] == END_OF_CONTACTS for f in a.frames))
    await settle()
    assert APP_START not in radio.sent


async def test_unanswered_command_times_out_and_queue_moves_on(rig):
    proxy, radio, connect = rig
    radio.silent.add(0x05)  # GET_DEVICE_TIME never answered
    a = await connect()

    await a.send(b"\x05")
    await a.send(GET_BATT)
    await wait_for(lambda: BATTERY in a.frames, timeout=3)
    assert proxy._in_flight is None


async def test_reboot_does_not_wait_for_reply(rig):
    proxy, radio, connect = rig
    a = await connect()
    await a.send(REBOOT)
    await a.send(GET_BATT)
    # Well inside RESPONSE_TIMEOUT: REBOOT did not hold the queue.
    await wait_for(lambda: BATTERY in a.frames, timeout=0.3)


async def test_self_telemetry_reply_goes_to_sender(rig):
    proxy, radio, connect = rig
    a = await connect()
    b = await connect()
    await a.send(SELF_TELEMETRY)
    await wait_for(lambda: TELEMETRY in a.frames)
    await a.send(GET_BATT)  # queue not held by a timeout
    await wait_for(lambda: BATTERY in a.frames, timeout=0.3)
    assert b.frames == []


async def test_messages_stay_on_radio_with_no_clients(rig):
    proxy, radio, connect = rig
    await radio.receive_message(contact_msg("while nobody was here"))
    await settle()
    assert SYNC not in radio.sent
    assert len(radio.offline_queue) == 1

    # The first client to sync pulls it from the radio.
    a = await connect()
    await a.send(SYNC)
    await wait_for(lambda: a.messages() == [contact_msg("while nobody was here")])
    await a.send(SYNC)
    await wait_for(lambda: a.frames[-1] == NO_MORE)


async def test_backlog_pulled_by_one_client_reaches_the_others(rig):
    proxy, radio, connect = rig
    radio.offline_queue = [contact_msg("old 1"), contact_msg("old 2")]
    a = await connect(auto_fetch=False)
    b = await connect(auto_fetch=True)

    # A syncs on startup, as the apps do; B is told messages are waiting.
    await a.send(SYNC)
    await wait_for(lambda: len(a.messages()) == 1)
    await wait_for(lambda: len(b.messages()) == 2)
    assert b.messages() == [contact_msg("old 1"), contact_msg("old 2")]
    await a.send(SYNC)
    await wait_for(lambda: len(a.messages()) == 2)
    assert a.messages() == [contact_msg("old 1"), contact_msg("old 2")]
    await settle()
    for client in (a, b):
        assert len(client.sync_replies()) == client.syncs_sent


async def test_empty_sync_does_not_poll_radio_once_drained(rig):
    proxy, radio, connect = rig
    a = await connect(auto_fetch=True)
    await radio.receive_message(contact_msg("x"))
    await wait_for(lambda: a.frames and a.frames[-1] == NO_MORE)
    syncs = radio.count(SYNC)

    await a.send(SYNC)
    await wait_for(lambda: a.frames.count(NO_MORE) == 2)
    assert radio.count(SYNC) == syncs  # answered locally


async def test_client_queue_is_bounded(rig):
    proxy, radio, connect = rig
    proxy.MAX_CLIENT_MESSAGES = 3
    a = await connect()  # never fetches
    for n in range(5):
        await radio.receive_message(contact_msg(f"m{n}"))
    await wait_for(lambda: radio.offline_queue == [])
    await settle()
    client = next(iter(proxy._clients.values()))
    assert list(client.messages) == [contact_msg(f"m{n}") for n in (2, 3, 4)]
    assert a.messages() == []


async def test_single_client_session(rig):
    """One client sees the same conversation it would have with the radio."""
    proxy, radio, connect = rig
    a = await connect(auto_fetch=True)

    await a.send(APP_START)
    await wait_for(lambda: SELF_INFO in a.frames)
    await a.send(GET_CONTACTS)
    await wait_for(lambda: any(f[0] == END_OF_CONTACTS for f in a.frames))
    await radio.receive_message(contact_msg("hi"))
    await wait_for(lambda: a.frames[-1] == NO_MORE)
    await radio.emit(ADVERT)
    await wait_for(lambda: a.frames[-1] == ADVERT)

    codes = [f[0] for f in a.frames]
    assert codes == [0x05, 0x02, 0x03, 0x03, 0x03, 0x04, 0x83, 0x10, 0x0A, 0x80]
    # Every command the client sent other than SYNC reached the radio as is.
    assert [c for c in radio.sent if c != SYNC] == [APP_START, GET_CONTACTS]


async def test_virtualized_channel_messages_reach_each_client_on_its_own_slot():
    radio = SimRadio()
    with patch("meshcore_proxy.proxy.SerialConnection", return_value=radio):
        proxy = MeshCoreProxy(
            serial_port="/dev/ttyUSB0",
            event_log_level=EventLogLevel.OFF,
            tcp_port=0,
            virtualize_channels=True,
        )
        task = asyncio.create_task(proxy.run())
        try:
            await wait_for(lambda: proxy._radio_connected and proxy._tcp_server is not None)
            port = proxy._tcp_server.sockets[0].getsockname()[1]
            a = await Client.connect(port, auto_fetch=True)
            b = await Client.connect(port, auto_fetch=True)

            await a.send(set_channel(1, "Shared"))
            await wait_for(lambda: a.frames == [OK])
            # Same channel on a different slot: deduplicated, but still
            # confirmed to B by the proxy.
            await b.send(set_channel(4, "Shared"))
            await wait_for(lambda: b.frames == [OK])
            assert len([c for c in radio.sent if c[0] == 0x20]) == 1
            physical = next(c for c in radio.sent if c[0] == 0x20)[1]

            await radio.receive_message(channel_msg(physical, "Carol: hello"))
            await wait_for(lambda: a.messages() and b.messages())
            assert a.messages() == [channel_msg(1, "Carol: hello")]
            assert b.messages() == [channel_msg(4, "Carol: hello")]
            await a.close()
            await b.close()
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


def test_virtualizer_rewrites_v3_channel_index_at_offset_4():
    allocator = ChannelSlotAllocator()
    addr = ("127.0.0.1", 1)
    sent = allocator.process_outgoing(addr, set_channel(7, "Mesh"))
    physical = sent[1]
    frame = channel_msg(physical, "x")
    rewritten = allocator.process_incoming(addr, frame)
    assert rewritten[4] == 7
    assert rewritten[1] == frame[1], "SNR byte untouched"
