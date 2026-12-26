"""MeshCore TCP Proxy implementation."""

import asyncio
import json
import logging
import os
import socket
import sys
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

from .channel_virtualizer import ChannelSlotAllocator
from .decoder import decode_command, decode_response, format_decoded

logger = logging.getLogger(__name__)

# Try importing meshcore - first from installed package, then from submodule
try:
    from meshcore.serial_cx import SerialConnection
    from meshcore.ble_cx import BLEConnection
    from meshcore.tcp_cx import TCPConnection
    from meshcore.packets import PacketType
except ImportError:
    # Fall back to submodule path for development
    submodule_path = os.path.join(
        os.path.dirname(__file__), "..", "..", "..", "meshcore_py", "src"
    )
    sys.path.insert(0, os.path.abspath(submodule_path))
    from meshcore.serial_cx import SerialConnection
    from meshcore.ble_cx import BLEConnection
    from meshcore.tcp_cx import TCPConnection
    from meshcore.packets import PacketType


def _escape_line_breaks(text: str) -> str:
    """Escape CR and LF so a decoded value can't split a log line."""
    return text.replace("\r", "\\r").replace("\n", "\\n")


class EventLogLevel(Enum):
    """Event logging verbosity levels."""

    OFF = "off"
    SUMMARY = "summary"
    VERBOSE = "verbose"


# Map response packet types to human-readable names for logging
RESPONSE_TYPE_NAMES = {v.value: v.name for v in PacketType}

# Map command codes to human-readable names
# These are the first byte of outgoing packets (client -> radio)
COMMAND_TYPE_NAMES = {
    0x01: "CMD_APPSTART",
    0x02: "CMD_SEND_MSG",
    0x03: "CMD_SEND_CHAN_MSG",
    0x04: "CMD_GET_CONTACTS",
    0x05: "CMD_GET_TIME",
    0x06: "CMD_SET_TIME",
    0x07: "CMD_SEND_ADVERT",
    0x08: "CMD_SET_NAME",
    0x09: "CMD_UPDATE_CONTACT",
    0x0A: "CMD_GET_MSG",
    0x0B: "CMD_SET_RADIO",
    0x0C: "CMD_SET_TX_POWER",
    0x0D: "CMD_RESET_PATH",
    0x0E: "CMD_SET_COORDS",
    0x0F: "CMD_REMOVE_CONTACT",
    0x10: "CMD_SHARE_CONTACT",
    0x11: "CMD_EXPORT_CONTACT",
    0x12: "CMD_IMPORT_CONTACT",
    0x13: "CMD_REBOOT",
    0x14: "CMD_GET_BATTERY",
    0x15: "CMD_SET_TUNING",
    0x16: "CMD_DEVICE_QUERY",
    0x17: "CMD_EXPORT_PRIVATE_KEY",
    0x18: "CMD_IMPORT_PRIVATE_KEY",
    0x1A: "CMD_SEND_LOGIN",
    0x1B: "CMD_SEND_STATUS_REQ",
    0x1D: "CMD_SEND_LOGOUT",
    0x1F: "CMD_GET_CHANNEL",
    0x20: "CMD_SET_CHANNEL",
    0x21: "CMD_SIGN_START",
    0x22: "CMD_SIGN_DATA",
    0x23: "CMD_SIGN_FINISH",
    0x24: "CMD_SEND_TRACE",
    0x25: "CMD_SET_DEVICE_PIN",
    0x26: "CMD_SET_OTHER_PARAMS",
    0x27: "CMD_GET_TELEMETRY",
    0x28: "CMD_GET_CUSTOM_VARS",
    0x29: "CMD_SET_CUSTOM_VAR",
    0x32: "CMD_BINARY_REQ",
    0x33: "CMD_FACTORY_RESET",
    0x34: "CMD_PATH_DISCOVERY",
    0x36: "CMD_SET_FLOOD_SCOPE",
    0x37: "CMD_SEND_CONTROL_DATA",
    0x38: "CMD_GET_STATS",
    0x39: "CMD_REQUEST_ADVERT",
}


# Command codes the proxy handles itself (client -> radio)
CMD_GET_CONTACTS = 0x04
CMD_SYNC_NEXT_MESSAGE = 0x0A
CMD_REBOOT = 0x13
CMD_SEND_TELEMETRY_REQ = 0x27

# Response codes (radio -> client)
RESP_OK = 0x00
RESP_ERR = 0x01
RESP_END_OF_CONTACTS = 0x04
RESP_NO_MORE_MSGS = 0x0A

# Frames the radio returns from CMD_SYNC_NEXT_MESSAGE when it has a message
MESSAGE_RESPONSE_CODES = frozenset(
    {
        0x07,  # CONTACT_MSG_RECV
        0x08,  # CHANNEL_MSG_RECV
        0x10,  # CONTACT_MSG_RECV_V3
        0x11,  # CHANNEL_MSG_RECV_V3
        0x1B,  # CHANNEL_DATA_RECV
    }
)

# Codes at or above this value are unsolicited push notifications
PUSH_CODE_MIN = 0x80
PUSH_MESSAGES_WAITING = 0x83
PUSH_TELEMETRY_RESPONSE = 0x8B


@dataclass
class TCPClient:
    """Represents a connected TCP client."""

    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    addr: tuple

    # Frame parsing state (same as meshcore_py TCP connection)
    frame_started: bool = False
    frame_size: int = 0
    header: bytes = b""
    inframe: bytes = b""

    # Messages drained from the radio, waiting for this client's
    # CMD_SYNC_NEXT_MESSAGE (already rewritten for this client's channels)
    messages: deque = field(default_factory=deque)


class CommandKind(Enum):
    """What the command queue worker does with a queued item."""

    RADIO = "radio"  # send to the radio and route its reply to the sender
    SYNC = "sync"  # CMD_SYNC_NEXT_MESSAGE, answered from the sender's queue
    LOCAL_REPLY = "local_reply"  # answer the sender with a fixed frame
    DRAIN = "drain"  # pull every waiting message off the radio


@dataclass
class QueuedCommand:
    """An item on the FIFO command queue."""

    kind: CommandKind
    addr: Optional[tuple] = None  # sending client; None for the proxy itself
    payload: bytes = b""


@dataclass
class InFlightCommand:
    """The command currently awaiting its reply from the radio."""

    owner: Optional[tuple]  # client to route replies to; None for the proxy
    payload: bytes
    done: asyncio.Event = field(default_factory=asyncio.Event)
    activity: asyncio.Event = field(default_factory=asyncio.Event)
    response: Optional[bytes] = None  # last reply frame (proxy-owned commands)

    @property
    def command(self) -> int:
        return self.payload[0] if self.payload else -1

    def is_reply(self, frame: bytes) -> bool:
        """Is this radio frame part of the reply to this command?"""
        code = frame[0]
        if code < PUSH_CODE_MIN:
            return True
        # A 'self' telemetry request (no contact key) is answered with the
        # push code rather than a response code.
        return (
            code == PUSH_TELEMETRY_RESPONSE
            and self.command == CMD_SEND_TELEMETRY_REQ
            and len(self.payload) == 4
        )

    def is_final(self, frame: bytes) -> bool:
        """Is this reply frame the last one for this command?"""
        if self.command == CMD_GET_CONTACTS:
            # CONTACTS_START, CONTACT..., END_OF_CONTACTS (or ERR if busy)
            return frame[0] in (RESP_END_OF_CONTACTS, RESP_ERR)
        return True


class MeshCoreProxy:
    """
    TCP proxy for MeshCore companion radios.

    Connects to a MeshCore radio via Serial, BLE or TCP (WiFi companion
    firmware) and exposes it to remote clients via TCP.
    """

    # Port the MeshCore WiFi companion firmware listens on by default.
    DEFAULT_RADIO_TCP_PORT = 5000

    # Upper bound on opening a TCP connection to the radio; without it an
    # unreachable host waits out the OS connect timeout (minutes).
    RADIO_TCP_CONNECT_TIMEOUT = 10.0

    # TCP keepalive for the radio link, so a radio that drops off WiFi
    # without closing the socket is noticed even when no client is sending:
    # first probe after this many idle seconds, then every interval, giving
    # up after count unanswered probes.
    RADIO_TCP_KEEPALIVE_IDLE = 30
    RADIO_TCP_KEEPALIVE_INTERVAL = 10
    RADIO_TCP_KEEPALIVE_COUNT = 3

    # Upper bound on waiting for a previous radio connection to close
    # before a reconnect attempt goes ahead anyway.
    RADIO_DISPOSE_TIMEOUT = 15.0

    # How long to wait for the radio to answer a command (or to send the
    # next frame of a multi-frame reply) before giving up on it.
    RESPONSE_TIMEOUT = 10.0

    # Upper bound on messages pulled from the radio in one drain; the
    # firmware's own offline queue is much smaller than this.
    MAX_DRAIN_MESSAGES = 256

    # Messages kept per client before the oldest are dropped, so a client
    # that never syncs cannot grow the proxy's memory without bound.
    MAX_CLIENT_MESSAGES = 512

    def __init__(
        self,
        serial_port: Optional[str] = None,
        ble_address: Optional[str] = None,
        baud_rate: int = 115200,
        ble_pin: str = "123456",
        tcp_radio_host: Optional[str] = None,
        tcp_radio_port: Optional[int] = None,
        tcp_host: str = "0.0.0.0",
        tcp_port: int = 5000,
        event_log_level: EventLogLevel = EventLogLevel.OFF,
        event_log_json: bool = False,
        virtualize_channels: bool = False,
    ):
        self.serial_port = serial_port
        self.ble_address = ble_address
        self.baud_rate = baud_rate
        self.ble_pin = ble_pin
        self.tcp_radio_host = tcp_radio_host
        self.tcp_radio_port = tcp_radio_port or self.DEFAULT_RADIO_TCP_PORT
        self.tcp_host = tcp_host
        self.tcp_port = tcp_port
        self.event_log_level = event_log_level
        self.event_log_json = event_log_json
        self.virtualize_channels = virtualize_channels
        self._channel_allocator: Optional[ChannelSlotAllocator] = None
        if virtualize_channels:
            self._channel_allocator = ChannelSlotAllocator()
            logger.info("Channel slot virtualization enabled")

        self._radio_connection: Optional[
            SerialConnection | BLEConnection | TCPConnection
        ] = None
        self._tcp_server: Optional[asyncio.Server] = None
        self._clients: dict[tuple, TCPClient] = {}
        self._is_ble = False
        self._is_running = False
        self._radio_connected = False
        self._command_queue: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._queue_worker_task: Optional[asyncio.Task] = None

        # Reply routing: the radio command awaiting its reply, if any
        self._in_flight: Optional[InFlightCommand] = None
        # Message draining: whether a drain is on the queue already, whether
        # one could not be queued (queue full), and whether the radio may
        # still hold messages the proxy has not pulled
        self._drain_queued = False
        self._drain_deferred = False
        self._radio_may_have_messages = True

    async def _handle_radio_disconnect(self, reason: Optional[str] = None) -> None:
        """Handle radio disconnection."""
        if self._radio_connected:
            self._radio_connected = False
            if reason:
                logger.warning("Radio disconnected: %s", reason)
            else:
                logger.warning("Radio disconnected.")
        # Nothing more will arrive for the command in flight; release it.
        in_flight = self._in_flight
        if in_flight is not None:
            in_flight.done.set()
            in_flight.activity.set()

    def _log_event(
        self,
        direction: str,
        packet_type: int,
        payload: bytes,
    ) -> None:
        """Log a MeshCore event based on configured verbosity."""
        if self.event_log_level == EventLogLevel.OFF:
            return
        if not self.event_log_json and not logger.isEnabledFor(logging.DEBUG):
            return

        # Get human-readable packet type name based on direction
        if direction == "TO_RADIO":
            # Commands going to the radio
            type_name = COMMAND_TYPE_NAMES.get(packet_type, f"CMD_UNKNOWN(0x{packet_type:02x})")
            decoded = decode_command(packet_type, payload)
        else:
            # Responses coming from the radio
            type_name = RESPONSE_TYPE_NAMES.get(packet_type, f"RESP_UNKNOWN(0x{packet_type:02x})")
            decoded = decode_response(packet_type, payload)

        # Format decoded data
        decoded_str = format_decoded(decoded) if decoded else ""

        if self.event_log_json:
            log_data = {
                "direction": direction,
                "packet_type": type_name,
                "packet_type_raw": packet_type,
            }
            if decoded:
                log_data["decoded"] = decoded
            if self.event_log_level == EventLogLevel.VERBOSE:
                log_data["payload_hex"] = payload.hex()
                log_data["payload_len"] = len(payload)
            print(json.dumps(log_data), flush=True)
        else:
            # Readable event lines go through the logger at DEBUG so they
            # carry a [DEBUG] tag and follow --log-level like other log lines.
            # Escape line breaks so one event stays on one log line.
            decoded_str = _escape_line_breaks(decoded_str)
            arrow = "->" if direction == "TO_RADIO" else "<-"
            if self.event_log_level == EventLogLevel.SUMMARY:
                if decoded_str:
                    logger.debug("%s %s: %s", arrow, type_name, decoded_str)
                else:
                    logger.debug("%s %s", arrow, type_name)
            else:  # VERBOSE
                if decoded_str:
                    logger.debug("%s %s: %s", arrow, type_name, decoded_str)
                    logger.debug("   [%d bytes]: %s", len(payload), payload.hex())
                else:
                    logger.debug(
                        "%s %s [%d bytes]: %s", arrow, type_name, len(payload), payload.hex()
                    )

    def _frame_payload(self, payload: bytes) -> bytes:
        """Frame a payload for TCP transmission (0x3e + 2-byte size + payload)."""
        size = len(payload)
        return b"\x3e" + size.to_bytes(2, byteorder="little") + payload

    async def _write_to_client(self, client: TCPClient, payload: bytes) -> bool:
        """Frame and write a payload to one client. Returns False on failure."""
        try:
            client.writer.write(self._frame_payload(payload))
            await client.writer.drain()
            return True
        except Exception as e:
            logger.warning(f"Failed to forward to client {client.addr}: {e}")
            return False

    def _rewrite_for_client(self, addr: tuple, payload: bytes) -> bytes:
        """Rewrite channel indices for a client if virtualization is enabled."""
        if self._channel_allocator:
            return self._channel_allocator.process_incoming(addr, payload)
        return payload

    async def _send_to_client(self, addr: tuple, payload: bytes, rewrite: bool = True) -> None:
        """Send a payload to a single client, dropping it if it has gone."""
        client = self._clients.get(addr)
        if client is None:
            return
        if rewrite:
            payload = self._rewrite_for_client(addr, payload)
        if not await self._write_to_client(client, payload):
            await self._remove_client(addr)

    async def _broadcast(self, payload: bytes) -> None:
        """Send a payload to every connected client."""
        disconnected = []
        for addr, client in list(self._clients.items()):
            if not await self._write_to_client(client, self._rewrite_for_client(addr, payload)):
                disconnected.append(addr)
        for addr in disconnected:
            await self._remove_client(addr)

    async def _handle_radio_rx(self, payload: bytes) -> None:
        """
        Handle a frame from the radio.

        Replies to a command go only to the client that sent it; pushes go to
        every client, except MESSAGES_WAITING, which makes the proxy drain the
        radio's message queue itself.
        """
        if not self._radio_connected or not payload:
            return

        # Log the event
        packet_type = payload[0]
        self._log_event("FROM_RADIO", packet_type, payload)

        in_flight = self._in_flight
        if in_flight is not None and not in_flight.done.is_set() and in_flight.is_reply(payload):
            if in_flight.owner is None:
                in_flight.response = payload
            elif in_flight.owner in self._clients:
                await self._send_to_client(in_flight.owner, payload)
            else:
                logger.debug(
                    f"Dropping reply to disconnected client {in_flight.owner}: "
                    f"0x{packet_type:02x}"
                )
            if in_flight.is_final(payload):
                in_flight.done.set()
            in_flight.activity.set()
            return

        if packet_type == PUSH_MESSAGES_WAITING:
            self._radio_may_have_messages = True
            self._request_drain()
            return

        if packet_type < PUSH_CODE_MIN:
            logger.debug(
                f"Response 0x{packet_type:02x} with no command in flight; "
                "forwarding to all clients"
            )
        await self._broadcast(payload)

    def _request_drain(self) -> None:
        """Queue a drain of the radio's message queue (at most one at a time)."""
        if not self._clients or self._drain_queued:
            # With no clients, messages stay on the radio until one syncs.
            return
        try:
            self._command_queue.put_nowait(QueuedCommand(CommandKind.DRAIN))
            self._drain_queued = True
        except asyncio.QueueFull:
            # Must not block the radio reader; the worker picks this up
            # after its current command.
            self._drain_deferred = True

    async def _send_to_radio(self, payload: bytes) -> None:
        """Send a payload to the radio."""
        if not self._radio_connection:
            logger.error("Radio not connected")
            return

        try:
            # Log the event
            packet_type = payload[0] if payload else 0
            self._log_event("TO_RADIO", packet_type, payload)

            # Each connection type adds its own framing (if any)
            await self._radio_connection.send(payload)
        except Exception as e:
            logger.error(f"Failed to send to radio: {e}")
            await self._handle_radio_disconnect()

    async def _transact(self, owner: Optional[tuple], payload: bytes) -> InFlightCommand:
        """
        Send a command to the radio and wait for its complete reply.

        Reply frames are routed to ``owner`` by _handle_radio_rx as they
        arrive (or kept on the returned object when the proxy is the owner).
        """
        in_flight = InFlightCommand(owner=owner, payload=payload)
        if payload and payload[0] == CMD_REBOOT:
            # The radio reboots without replying.
            await self._send_to_radio(payload)
            return in_flight

        self._in_flight = in_flight
        try:
            await self._send_to_radio(payload)
            while not in_flight.done.is_set():
                in_flight.activity.clear()
                try:
                    await asyncio.wait_for(in_flight.activity.wait(), self.RESPONSE_TIMEOUT)
                except asyncio.TimeoutError:
                    name = COMMAND_TYPE_NAMES.get(in_flight.command, f"0x{in_flight.command:02x}")
                    logger.warning(
                        f"No reply from radio to {name} within {self.RESPONSE_TIMEOUT}s"
                    )
                    break
        finally:
            self._in_flight = None
        return in_flight

    def _fan_out_message(self, payload: bytes) -> set:
        """Append a message drained from the radio to every client's queue."""
        received = set()
        for addr, client in self._clients.items():
            if len(client.messages) >= self.MAX_CLIENT_MESSAGES:
                client.messages.popleft()
                logger.warning(f"Message queue full for client {addr}; dropped oldest message")
            client.messages.append(self._rewrite_for_client(addr, payload))
            received.add(addr)
        return received

    async def _drain_radio(self) -> set:
        """
        Pull every waiting message off the radio into the client queues.

        Returns the clients that were given at least one new message.
        """
        received: set = set()
        sync = bytes([CMD_SYNC_NEXT_MESSAGE])
        for _ in range(self.MAX_DRAIN_MESSAGES):
            if not self._radio_connected:
                break
            reply = (await self._transact(None, sync)).response
            if reply is None:
                break  # timed out or the radio went away
            if reply[0] in MESSAGE_RESPONSE_CODES:
                received |= self._fan_out_message(reply)
                continue
            if reply[0] == RESP_NO_MORE_MSGS:
                self._radio_may_have_messages = False
            else:
                logger.warning(f"Unexpected reply 0x{reply[0]:02x} to message sync")
            break
        return received

    async def _notify_messages_waiting(self, addrs, exclude: Optional[tuple] = None) -> None:
        """Send a MESSAGES_WAITING push to clients that have new messages."""
        for addr in list(addrs):
            if addr != exclude:
                await self._send_to_client(addr, bytes([PUSH_MESSAGES_WAITING]), rewrite=False)

    async def _answer_sync(self, addr: tuple) -> None:
        """Answer a client's CMD_SYNC_NEXT_MESSAGE from its own queue."""
        client = self._clients.get(addr)
        if client is None:
            return
        if not client.messages and self._radio_connected and self._radio_may_have_messages:
            # The radio may hold messages that arrived before this client
            # connected, or before the proxy did: pull them now. Everyone
            # else gets a MESSAGES_WAITING; this client is already syncing.
            received = await self._drain_radio()
            await self._notify_messages_waiting(received, exclude=addr)
        if client.messages:
            await self._send_to_client(addr, client.messages.popleft(), rewrite=False)
        else:
            await self._send_to_client(addr, bytes([RESP_NO_MORE_MSGS]), rewrite=False)

    async def _process_command(self, item: QueuedCommand) -> None:
        """Carry out one item from the command queue."""
        if item.kind == CommandKind.DRAIN:
            self._drain_queued = False
            if self._radio_connected:
                await self._notify_messages_waiting(await self._drain_radio())
            return

        if item.addr is not None and item.addr not in self._clients:
            logger.debug(f"Skipping command from disconnected client {item.addr}")
            return

        if item.kind == CommandKind.SYNC:
            await self._answer_sync(item.addr)
        elif item.kind == CommandKind.LOCAL_REPLY:
            await self._send_to_client(item.addr, item.payload, rewrite=False)
        elif not self._radio_connected:
            logger.warning(
                "Command dropped: radio not connected "
                f"(queue depth: {self._command_queue.qsize()})"
            )
        else:
            logger.debug(f"Sending queued command (queue depth: {self._command_queue.qsize()})")
            await self._transact(item.addr, item.payload)

    async def _run_command_queue(self) -> None:
        """
        Worker that runs queued commands one at a time.

        Each radio command is held until its full reply has arrived (or timed
        out), so every reply can be routed to the client that asked for it.
        """
        while True:
            item = await self._command_queue.get()
            try:
                await self._process_command(item)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Queue worker error: {e}")
            finally:
                self._command_queue.task_done()
            if self._drain_deferred:
                self._drain_deferred = False
                self._request_drain()

    def _parse_tcp_frame(self, client: TCPClient, data: bytes) -> list[bytes]:
        """
        Parse incoming TCP data into complete frames.
        Returns list of complete payloads (without frame headers).
        Uses same framing logic as meshcore_py.
        """
        payloads = []
        offset = 0

        while offset < len(data):
            remaining = data[offset:]

            if not client.frame_started:
                # Need 3-byte header: 0x3c + 2-byte size
                header_needed = 3 - len(client.header)
                if len(remaining) >= header_needed:
                    client.header = client.header + remaining[:header_needed]
                    if client.header[0:1] != b"\x3c":
                        logger.warning(
                            f"Invalid frame header from {client.addr}: "
                            f"expected 0x3c, got 0x{client.header[0]:02x}"
                        )
                        client.header = b""
                        offset += header_needed
                        continue
                    client.frame_started = True
                    client.frame_size = int.from_bytes(client.header[1:], byteorder="little")
                    offset += header_needed
                else:
                    client.header = client.header + remaining
                    break
            else:
                # Accumulate frame data
                frame_needed = client.frame_size - len(client.inframe)
                if len(remaining) >= frame_needed:
                    client.inframe = client.inframe + remaining[:frame_needed]
                    payloads.append(client.inframe)

                    # Reset for next frame
                    client.frame_started = False
                    client.header = b""
                    client.inframe = b""
                    offset += frame_needed
                else:
                    client.inframe = client.inframe + remaining
                    break

        return payloads

    def _queue_item_for(self, addr: tuple, payload: bytes) -> QueuedCommand:
        """Turn a command from a client into a command queue item."""
        if payload and payload[0] == CMD_SYNC_NEXT_MESSAGE:
            return QueuedCommand(CommandKind.SYNC, addr, payload)

        # Apply channel virtualization if enabled
        if self._channel_allocator:
            rewritten = self._channel_allocator.process_outgoing(addr, payload)
            if rewritten is None:
                # The channel is already on the radio: confirm it ourselves.
                logger.debug(f"SET_CHANNEL from {addr} suppressed (dedup hit)")
                return QueuedCommand(CommandKind.LOCAL_REPLY, addr, bytes([RESP_OK]))
            payload = rewritten

        return QueuedCommand(CommandKind.RADIO, addr, payload)

    async def _remove_client(self, addr: tuple) -> None:
        """Remove a client and close its connection."""
        if addr in self._clients:
            client = self._clients.pop(addr)
            if self._channel_allocator:
                self._channel_allocator.remove_client(addr)
            try:
                client.writer.close()
                await client.writer.wait_closed()
            except Exception:
                pass
            logger.info(f"Client disconnected: {addr}")

    async def _handle_tcp_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Handle a TCP client connection."""
        addr = writer.get_extra_info("peername")
        logger.info(f"Client connected: {addr}")

        client = TCPClient(reader=reader, writer=writer, addr=addr)
        self._clients[addr] = client

        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break

                # Parse frames from the TCP data
                payloads = self._parse_tcp_frame(client, data)

                # Enqueue each complete payload for serialized sending
                for payload in payloads:
                    await self._command_queue.put(self._queue_item_for(addr, payload))
                    logger.debug(
                        f"Command enqueued from {addr} "
                        f"(queue depth: {self._command_queue.qsize()})"
                    )

        except asyncio.CancelledError:
            pass
        except ConnectionResetError:
            logger.debug(f"Client {addr} connection reset")
        except Exception as e:
            logger.error(f"Error handling client {addr}: {e}")
        finally:
            await self._remove_client(addr)

    async def _dispose_radio_connection(self) -> None:
        """
        Close the current radio connection, if any, and forget it.

        A transport can report a disconnect (for example ``ble_write_timeout``)
        while its underlying link is still up. If that connection is not closed
        before a new one is made, its notification handler keeps delivering
        every radio event alongside the new connection's (duplicated events,
        one extra copy per reconnect) and, with BLE on Linux, the BleakClient
        keeps its system D-Bus connection open until the per-user limit is hit.
        """
        connection = self._radio_connection
        if connection is None:
            return
        # Forget the connection first: the reader and disconnect callbacks it
        # was given check identity against self._radio_connection, so anything
        # it still delivers from here on is ignored.
        self._radio_connection = None
        try:
            await asyncio.wait_for(connection.disconnect(), timeout=self.RADIO_DISPOSE_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"Error closing previous radio connection: {e!r}")

    async def _connect_radio(self) -> None:
        """Connect to the MeshCore radio."""
        # Never leave an earlier connection alive behind a new one (#23).
        await self._dispose_radio_connection()

        is_tcp = False

        if self.serial_port:
            logger.info(f"Connecting to radio via serial: {self.serial_port}")
            self._radio_connection = SerialConnection(
                self.serial_port,
                self.baud_rate,
            )
            self._is_ble = False
        elif self.ble_address:
            logger.info(f"Connecting to radio via BLE: {self.ble_address}")
            self._radio_connection = BLEConnection(
                address=self.ble_address,
                pin=self.ble_pin if self.ble_pin else None,
            )
            self._is_ble = True
        elif self.tcp_radio_host:
            logger.info(f"Connecting to radio via TCP: {self._radio_tcp_target()}")
            self._radio_connection = TCPConnection(self.tcp_radio_host, self.tcp_radio_port)
            self._is_ble = False
            is_tcp = True
        else:
            raise ValueError("No connection method specified")

        connection = self._radio_connection

        # Callbacks are bound to this connection: once it has been replaced or
        # disposed, late data and disconnect reports from it are dropped.
        class ReaderAdapter:
            def __init__(self, proxy: "MeshCoreProxy"):
                self._proxy = proxy

            async def handle_rx(self, data: bytes) -> None:
                if self._proxy._radio_connection is not connection:
                    return
                await self._proxy._handle_radio_rx(data)

        async def on_disconnect(reason: str | None = None) -> None:
            if self._radio_connection is not connection:
                return
            await self._handle_radio_disconnect(reason)

        connection.set_reader(ReaderAdapter(self))

        # Serial, BLE and TCP connections all use set_disconnect_callback
        connection.set_disconnect_callback(on_disconnect)

        # Connect
        try:
            if is_tcp:
                result = await asyncio.wait_for(
                    connection.connect(), timeout=self.RADIO_TCP_CONNECT_TIMEOUT
                )
                self._enable_tcp_keepalive(connection)
            else:
                result = await connection.connect()
            if result is None:
                raise ConnectionError("Failed to connect to radio")
        except BaseException:
            # Release whatever the failed attempt opened before retrying.
            await self._dispose_radio_connection()
            raise

        logger.info(f"Connected to radio: {result}")
        # Messages may have queued up on the radio while we were away.
        self._radio_may_have_messages = True
        self._radio_connected = True

    def _radio_tcp_target(self) -> str:
        host = self.tcp_radio_host or ""
        if ":" in host:  # IPv6 literal
            host = f"[{host}]"
        return f"{host}:{self.tcp_radio_port}"

    def _enable_tcp_keepalive(self, connection: "TCPConnection") -> None:
        """Turn on TCP keepalive for the radio socket, where supported."""
        transport = getattr(connection, "transport", None)
        sock = transport.get_extra_info("socket") if transport else None
        if sock is None:
            return
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            for name, value in (
                ("TCP_KEEPIDLE", self.RADIO_TCP_KEEPALIVE_IDLE),
                ("TCP_KEEPINTVL", self.RADIO_TCP_KEEPALIVE_INTERVAL),
                ("TCP_KEEPCNT", self.RADIO_TCP_KEEPALIVE_COUNT),
            ):
                option = getattr(socket, name, None)
                if option is not None:
                    sock.setsockopt(socket.IPPROTO_TCP, option, value)
        except OSError as e:
            logger.debug(f"Could not enable TCP keepalive on radio link: {e}")

    async def _start_tcp_server(self) -> None:
        """Start the TCP server."""
        self._tcp_server = await asyncio.start_server(
            self._handle_tcp_client,
            self.tcp_host,
            self.tcp_port,
        )
        addrs = ", ".join(str(sock.getsockname()) for sock in self._tcp_server.sockets)
        logger.info(f"TCP server listening on {addrs}")

    async def run(self) -> None:
        """Run the proxy."""
        self._is_running = True
        if self.serial_port:
            conn_type, conn_target = "serial", self.serial_port
        elif self.ble_address:
            conn_type, conn_target = "BLE", self.ble_address
        else:
            conn_type, conn_target = "TCP", self._radio_tcp_target()
        logger.info(f"Starting MeshCore Proxy ({conn_type}: {conn_target})...")

        await self._start_tcp_server()
        self._queue_worker_task = asyncio.create_task(self._run_command_queue())

        reconnect_delay = 5  # Initial delay in seconds
        max_delay = 300  # 5 minutes

        try:
            while self._is_running:
                if not self._radio_connected:
                    try:
                        await self._connect_radio()
                        reconnect_delay = 5  # Reset delay on successful connection
                    except Exception as e:
                        logger.error(f"Failed to connect to radio: {e}. Retrying in {reconnect_delay}s...")
                        await asyncio.sleep(reconnect_delay)
                        reconnect_delay = min(reconnect_delay * 2, max_delay)
                else:
                    # Radio is connected, just wait
                    await asyncio.sleep(1)
        except asyncio.CancelledError:
            logger.info("Run cancelled, stopping...")
        finally:
            # Clean shutdown
            await self.stop()
            logger.info("Proxy run loop stopped.")

    async def stop(self) -> None:
        """Stop the proxy."""
        if not self._is_running:
            return

        logger.info("Stopping MeshCore Proxy...")
        self._is_running = False

        # Cancel queue worker
        if self._queue_worker_task:
            self._queue_worker_task.cancel()
            try:
                await self._queue_worker_task
            except asyncio.CancelledError:
                pass

        # Discard remaining queued commands
        remaining = 0
        while not self._command_queue.empty():
            try:
                self._command_queue.get_nowait()
                self._command_queue.task_done()
                remaining += 1
            except asyncio.QueueEmpty:
                break
        if remaining:
            logger.warning(f"Discarded {remaining} queued commands on shutdown")

        # Close all clients
        for addr in list(self._clients.keys()):
            await self._remove_client(addr)

        # Stop TCP server
        if self._tcp_server:
            self._tcp_server.close()
            await self._tcp_server.wait_closed()

        # Disconnect radio (also when it already reported a disconnect: the
        # transport may still hold a link or a D-Bus connection)
        self._radio_connected = False
        await self._dispose_radio_connection()
