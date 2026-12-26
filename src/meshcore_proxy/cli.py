"""Command-line interface for MeshCore Proxy."""

import argparse
import asyncio
import functools
import ipaddress
import logging
import os
import signal
import sys

from meshcore_proxy.proxy import EventLogLevel, MeshCoreProxy

# Radio connection argument -> environment variable that can supply it
RADIO_ENV_VARS = {"serial": "SERIAL_PORT", "ble": "BLE_ADDRESS", "tcp": "TCP_RADIO"}


def parse_host_port(value: str, default_port: int) -> tuple[str, int]:
    """
    Split ``HOST[:PORT]`` into host and port.

    Accepts hostnames, IPv4 addresses and IPv6 addresses (bracketed when a
    port is given: ``[fe80::1]:5000``; a bare IPv6 address uses the default
    port). Raises ValueError for anything else.
    """
    value = value.strip()
    if not value:
        raise ValueError("empty address")

    port_text: str | None = None
    if value.startswith("["):
        end = value.find("]")
        if end < 0:
            raise ValueError(f"missing ']' in {value!r}")
        host, rest = value[1:end], value[end + 1 :]
        if rest:
            if not rest.startswith(":"):
                raise ValueError(f"unexpected text after ']' in {value!r}")
            port_text = rest[1:]
        ipaddress.IPv6Address(host)  # raises ValueError if not IPv6
    elif value.count(":") > 1:
        host = value  # bare IPv6 address, no port
        ipaddress.IPv6Address(host)
    elif ":" in value:
        host, port_text = value.split(":", 1)
    else:
        host = value

    if not host:
        raise ValueError(f"missing host in {value!r}")
    if port_text is None:
        return host, default_port
    if not port_text.isdigit() or not 0 < int(port_text) < 65536:
        raise ValueError(f"invalid port {port_text!r}")
    return host, int(port_text)


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="TCP proxy for MeshCore companion radios",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Connect via USB serial
  meshcore-proxy --serial /dev/ttyUSB0

  # Connect via BLE
  meshcore-proxy --ble 12:34:56:78:90:AB

  # Connect to a WiFi companion radio over TCP (default radio port 5000)
  meshcore-proxy --tcp 192.168.1.50
  meshcore-proxy --tcp meshcore.local:5000

  # With event logging (event lines appear at debug and verbose, not info)
  meshcore-proxy --serial /dev/ttyUSB0 --log-level debug

  # JSON events for a parser (shown from the default info level)
  meshcore-proxy --serial /dev/ttyUSB0 --json

  # Specify the port clients connect to
  meshcore-proxy --serial /dev/ttyUSB0 --port 5000
        """,
    )

    # Connection type (mutually exclusive)
    # Allow env vars so docker-compose can configure without modifying command
    radio_env = {
        name: os.environ.get(var) for name, var in RADIO_ENV_VARS.items() if os.environ.get(var)
    }
    conn_group = parser.add_mutually_exclusive_group(required=not radio_env)
    conn_group.add_argument(
        "--serial",
        metavar="PORT",
        help="Serial port path (e.g., /dev/ttyUSB0) [env: SERIAL_PORT]",
    )
    conn_group.add_argument(
        "--ble",
        metavar="MAC",
        help="BLE device MAC address (e.g., 12:34:56:78:90:AB) [env: BLE_ADDRESS]",
    )
    conn_group.add_argument(
        "--tcp",
        metavar="HOST[:PORT]",
        help=(
            "Radio running MeshCore WiFi companion firmware, reached over TCP "
            f"(default port {MeshCoreProxy.DEFAULT_RADIO_TCP_PORT}) [env: TCP_RADIO]"
        ),
    )

    # TCP server options
    parser.add_argument(
        "--host",
        default=os.environ.get("TCP_HOST", "0.0.0.0"),
        help="TCP server bind address (default: 0.0.0.0) [env: TCP_HOST]",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("TCP_PORT", "5000")),
        help="TCP server port (default: 5000) [env: TCP_PORT]",
    )

    # Serial options
    parser.add_argument(
        "--baud",
        type=int,
        default=int(os.environ.get("BAUD_RATE", "115200")),
        help="Serial baud rate (default: 115200) [env: BAUD_RATE]",
    )

    # BLE options
    parser.add_argument(
        "--ble-pin",
        default=os.environ.get("BLE_PIN", "123456"),
        help="BLE pairing PIN (default: 123456) [env: BLE_PIN]",
    )

    # Log level: controls both Python logging and event output verbosity
    # off=errors only, error=errors only, warning=warnings+errors,
    # info=normal (default), debug=debug logging + event summaries,
    # verbose=debug + full event details. --json events start at info.
    parser.add_argument(
        "--log-level",
        default=os.environ.get("LOG_LEVEL", "info"),
        choices=["off", "error", "warning", "info", "debug", "verbose"],
        help=(
            "Log verbosity: off, error, warning, info, debug, verbose (default: info). "
            "Readable event lines (-> / <-) are DEBUG log records: summaries at debug, "
            "plus hex payloads at verbose; info and above hide them [env: LOG_LEVEL]"
        ),
    )

    # Output format
    parser.add_argument(
        "--json",
        action="store_true",
        default=os.environ.get("LOG_JSON", "").lower() in ("1", "true", "yes"),
        help=(
            "Output events as JSON lines on stdout instead of log lines; "
            "shown from --log-level info, hex payloads at verbose [env: LOG_JSON]"
        ),
    )

    # Channel virtualization
    parser.add_argument(
        "--virtualize-channels",
        action="store_true",
        default=os.environ.get("VIRTUALIZE_CHANNELS", "").lower() in ("1", "true", "yes"),
        help="Virtualize channel slots for multi-client isolation [env: VIRTUALIZE_CHANNELS]",
    )

    args = parser.parse_args()

    # A connection given on the command line wins over the environment.
    # Otherwise use the env vars, first one set in serial, BLE, TCP order.
    if not any(getattr(args, name) for name in RADIO_ENV_VARS) and radio_env:
        name, value = next(iter(radio_env.items()))
        if len(radio_env) > 1:
            names = ", ".join(RADIO_ENV_VARS[n] for n in radio_env)
            print(
                f"warning: several radio env vars are set ({names}); "
                f"using {RADIO_ENV_VARS[name]}",
                file=sys.stderr,
            )
        setattr(args, name, value)

    args.tcp_host = None
    args.tcp_port = None
    if args.tcp:
        try:
            args.tcp_host, args.tcp_port = parse_host_port(
                args.tcp, MeshCoreProxy.DEFAULT_RADIO_TCP_PORT
            )
        except ValueError as e:
            parser.error(f"invalid --tcp address {args.tcp!r}: {e}")
        if _is_loopback(args.tcp_host) and args.tcp_port == args.port:
            parser.error(
                f"--tcp {args.tcp} points at the proxy's own port {args.port}; "
                "use --port to listen on a different port"
            )

    return args


async def run_with_shutdown(proxy: MeshCoreProxy) -> None:
    """Run the proxy with proper signal handling for graceful shutdown."""
    loop = asyncio.get_running_loop()
    shutdown_event = asyncio.Event()

    def signal_handler(sig):
        """Handle shutdown signals."""
        signame = signal.Signals(sig).name
        logging.info(f"Received {signame}, shutting down gracefully...")
        shutdown_event.set()

    # Register signal handlers for graceful shutdown
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, functools.partial(signal_handler, sig))
    except NotImplementedError:
        logging.warning("Signal handling is not implemented on this platform.")

    # Create the proxy task
    proxy_task = asyncio.create_task(proxy.run())

    # Wait for either the proxy to complete or a shutdown signal
    shutdown_task = asyncio.create_task(shutdown_event.wait())
    done, pending = await asyncio.wait(
        [proxy_task, shutdown_task],
        return_when=asyncio.FIRST_COMPLETED,
    )

    # If shutdown was signaled, cancel the proxy task
    if shutdown_task in done:
        proxy_task.cancel()
        try:
            await proxy_task
        except asyncio.CancelledError:
            pass

    # Cancel any remaining tasks
    for task in pending:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def resolve_log_levels(name: str, json_events: bool = False) -> tuple[int, EventLogLevel]:
    """Map the --log-level choice to a Python log level and event verbosity.

    Readable event lines are logged at DEBUG, so they start at ``debug``;
    ``verbose`` adds the hex payloads. ``--json`` events are machine output
    on stdout, not log lines, so they keep their old levels and start at
    ``info``.
    """
    level = name.lower()
    log_level_map = {
        "off": logging.ERROR,
        "error": logging.ERROR,
        "warning": logging.WARNING,
        "info": logging.INFO,
        "debug": logging.DEBUG,
        "verbose": logging.DEBUG,
    }
    event_level_map = {
        "off": EventLogLevel.OFF,
        "error": EventLogLevel.OFF,
        "warning": EventLogLevel.OFF,
        "info": EventLogLevel.OFF,
        "debug": EventLogLevel.SUMMARY,
        "verbose": EventLogLevel.VERBOSE,
    }
    if json_events and level == "info":
        return log_level_map[level], EventLogLevel.SUMMARY
    return log_level_map[level], event_level_map[level]


def main() -> int:
    """Main entry point."""
    args = parse_args()

    log_level, event_log_level = resolve_log_levels(args.log_level, args.json)

    # force=True: some meshcore versions call logging.basicConfig() on import,
    # which would otherwise make this a no-op and drop the [LEVEL] format.
    logging.basicConfig(
        force=True,
        level=log_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Create proxy
    proxy = MeshCoreProxy(
        serial_port=args.serial,
        ble_address=args.ble,
        baud_rate=args.baud,
        ble_pin=args.ble_pin,
        tcp_radio_host=args.tcp_host,
        tcp_radio_port=args.tcp_port,
        tcp_host=args.host,
        tcp_port=args.port,
        event_log_level=event_log_level,
        event_log_json=args.json,
        virtualize_channels=args.virtualize_channels,
    )

    # Run with signal handling
    try:
        asyncio.run(run_with_shutdown(proxy))
        return 0
    except Exception as e:
        logging.error(f"Fatal error: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
