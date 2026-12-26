# MeshCore Proxy

A TCP proxy that enables remote access to a locally-connected MeshCore companion radio.

## Overview

MeshCore Proxy connects to a MeshCore radio via USB Serial, Bluetooth LE or TCP (WiFi companion firmware) and exposes it over TCP, allowing remote clients to interact with the radio as if it were directly connected.

```
┌─────────────────┐  USB/BLE/WiFi    ┌──────────────────┐
│  MeshCore Radio │ ◄──────────────► │  meshcore-proxy  │
│  (Companion FW) │                  │                  │
└─────────────────┘                  │  TCP :5000       │
                                     └────────┬─────────┘
                                              │
              ┌───────────────────────────────┼───────────────────────────────┐
              │                               │                               │
              ▼                               ▼                               ▼
     ┌──────────────┐                ┌──────────────┐                ┌──────────────┐
     │ MeshCore-CLI │                │ Home Assistant│                │ MeshCore App │
     └──────────────┘                └──────────────┘                └──────────────┘
```

**Supported clients:**
- [MeshCore-CLI](https://github.com/fdlamotte/meshcore-cli)
- [Home Assistant MeshCore Integration](https://github.com/awolden/meshcore-ha)
- [MeshCore Apps](https://meshcore.co.uk/apps.html) (via TCP)

## Installation

### From PyPI

```bash
pip install meshcore-proxy
```

### Using pipx (isolated environment)

```bash
pipx install meshcore-proxy
```

### From source

```bash
git clone --recursive https://github.com/rgregg/meshcore-proxy.git
cd meshcore-proxy
pip install -e .
```

### Docker

```bash
# Pull the published image (recommended)
docker pull ghcr.io/rgregg/meshcore-proxy:latest

# Or build locally
docker build -t meshcore-proxy .
```

## Quick Start

### USB Serial

```bash
# Linux
meshcore-proxy --serial /dev/ttyUSB0

# macOS
meshcore-proxy --serial /dev/cu.usbmodem101

# Windows
meshcore-proxy --serial COM3
```

### Bluetooth LE

```bash
# Linux/Windows - use MAC address
meshcore-proxy --ble 12:34:56:78:90:AB

# macOS - use UUID or device name (MAC addresses not supported)
meshcore-proxy --ble 7921236E-065C-0C7B-C04D-7F60E849DC47
meshcore-proxy --ble MeshCore-07BA3987
```

### TCP (WiFi companion firmware)

Radios running MeshCore's WiFi companion firmware accept the companion protocol over TCP, by default on port 5000:

```bash
meshcore-proxy --tcp 192.168.1.50          # radio port defaults to 5000
meshcore-proxy --tcp meshcore.local:5000
meshcore-proxy --tcp [fe80::1234]:5000     # IPv6 addresses go in brackets with a port
```

The WiFi firmware serves **one TCP connection at a time** and drops the current one when another connects. Once the proxy is connected, point every client at the proxy rather than at the radio: a client connecting to the radio directly disconnects the proxy, and the proxy's reconnect then disconnects that client.

### Connect a Client

Once the proxy is running, connect clients to `localhost:5000`:

```bash
meshcore-cli --tcp localhost:5000
```

### Multiple Clients

Several clients (for example the MeshCore app, Home Assistant and a bot) can share one radio at the same time:

- **Every client gets every incoming message.** The radio keeps a single message queue, so the proxy drains it itself when the radio announces new messages, keeps a separate queue for each connected client, and answers each client's message sync from that client's own queue.
- **Replies go only to the client that asked.** Commands are sent to the radio one at a time, and the proxy routes each reply (including multi-frame replies such as the contact list) back to the client that sent the command. Pushes such as adverts and acks still go to every client.
- Messages that arrive while no client is connected stay on the radio until a client syncs.
- A client only sees messages that arrive while it is connected; the proxy does not replay older ones. Messages you send from one client are not shown in the others.

## Usage

```
meshcore-proxy [OPTIONS]

Connection (one required):
  --serial PORT     Serial port path (e.g., /dev/ttyUSB0)
  --ble ADDR        BLE device address (see platform notes below)
  --tcp HOST[:PORT] Radio running WiFi companion firmware (default port: 5000)

Server options:
  --host ADDR       TCP bind address (default: 0.0.0.0)
  --port PORT       TCP port (default: 5000)

Serial options:
  --baud RATE       Serial baud rate (default: 115200)

BLE options:
  --ble-pin PIN     BLE pairing PIN (default: 123456)

Each connection option can also be set with an environment variable: SERIAL_PORT,
BLE_ADDRESS or TCP_RADIO. A connection given on the command line takes precedence.

Logging options:
  --log-level LEVEL Log verbosity (default: info):
                      off, error   Errors only, no event logging
                      warning      Warnings and errors, no event logging
                      info         Normal logging, no event lines (--json events still shown)
                      debug        Debug logging plus event summaries
                      verbose      Debug logging plus full event details with hex payloads
  --json            Output events as JSON lines on stdout (unchanged; shown from info)
```

### BLE Address Format by Platform

| Platform | Address Format | Example |
|----------|---------------|---------|
| **Linux** | MAC address | `12:34:56:78:90:AB` |
| **Windows** | MAC address | `12:34:56:78:90:AB` |
| **macOS** | UUID or device name | `7921236E-065C-0C7B-C04D-7F60E849DC47` or `MeshCore-07BA3987` |

macOS uses Core Bluetooth which does not expose MAC addresses. Use the device UUID (found via BLE scanning tools) or the device name broadcast by the radio.

## Event Logging

The proxy decodes and displays MeshCore protocol events for debugging and monitoring.

The readable event lines (`-> CMD_...` for commands sent to the radio and
`<- ...` for replies from it) are written through the logger at `DEBUG`. They
carry the same timestamp and `[DEBUG]` tag as other log lines and follow
`--log-level`:

| `--log-level` | Readable event lines | `--json` events |
|---------------|----------------------|-----------------|
| `off`, `error`, `warning` | none | none |
| `info` (default) | none | summaries |
| `debug` | summaries | summaries |
| `verbose` | summaries plus hex payloads | summaries plus hex payloads |

> **Changed:** earlier versions printed the readable event lines at the
> default `info` level, with no timestamp or level tag. They now appear only
> at `debug` (summaries) and `verbose` (hex payloads). If you relied on seeing
> them at `info`, for example in the Docker or systemd setups below, use
> `--log-level debug` (or `LOG_LEVEL=debug`). `--json` output is unchanged.

### Summary Mode

Event summaries start at the `debug` level; `info` and above hide them:

```bash
meshcore-proxy --serial /dev/ttyUSB0 --log-level debug
```

```
2026-12-24 18:10:43 [DEBUG] meshcore_proxy.proxy: -> CMD_APPSTART
2026-12-24 18:10:43 [DEBUG] meshcore_proxy.proxy: <- SELF_INFO
2026-12-24 18:10:43 [DEBUG] meshcore_proxy.proxy: -> CMD_DEVICE_QUERY
2026-12-24 18:10:43 [DEBUG] meshcore_proxy.proxy: <- DEVICE_INFO
2026-12-24 18:10:43 [DEBUG] meshcore_proxy.proxy: -> CMD_GET_CONTACTS
2026-12-24 18:10:43 [DEBUG] meshcore_proxy.proxy: <- CONTACT_START
2026-12-24 18:10:43 [DEBUG] meshcore_proxy.proxy: <- CONTACT_END
```

Line breaks inside decoded values are written as `\n`, so each event stays
on one line.

### Verbose Mode

At `verbose`, each event also shows its payload size and hex bytes:

```bash
meshcore-proxy --serial /dev/ttyUSB0 --log-level verbose
```

```
... [DEBUG] meshcore_proxy.proxy: -> CMD_APPSTART [13 bytes]: 01032020202020206d63636c69
... [DEBUG] meshcore_proxy.proxy: <- SELF_INFO [66 bytes]: 05011616bfac8cd412f2e401...
... [DEBUG] meshcore_proxy.proxy: -> CMD_GET_BATTERY [1 bytes]: 14
... [DEBUG] meshcore_proxy.proxy: <- BATTERY [11 bytes]: 0cfc101600000064000000
```

### JSON Mode

```bash
meshcore-proxy --serial /dev/ttyUSB0 --log-level info --json
```

JSON output is unchanged: events are written to stdout as bare JSON lines, one
per event, so they can be piped to a parser. They are not log records, so they
have no timestamp or level tag, and they still appear from the default `info`
level. At `verbose`, each line also has `payload_hex` and `payload_len`.

```json
{"direction": "TO_RADIO", "packet_type": "CMD_APPSTART", "packet_type_raw": 1}
{"direction": "FROM_RADIO", "packet_type": "SELF_INFO", "packet_type_raw": 5}
```

## Running with Docker

### USB Serial

```bash
# Linux
docker run -d \
  --name meshcore-proxy \
  --device=/dev/ttyUSB0 \
  -p 5000:5000 \
  ghcr.io/rgregg/meshcore-proxy:latest \
  --serial /dev/ttyUSB0

# macOS
docker run -d \
  --name meshcore-proxy \
  --device=/dev/cu.usbmodem101 \
  -p 5000:5000 \
  ghcr.io/rgregg/meshcore-proxy:latest \
  --serial /dev/cu.usbmodem101
```

### Bluetooth LE (Linux only)

BLE in Docker requires Linux with BlueZ. It does not work on macOS or Windows Docker.

```bash
# Requires host network and privileges for Bluetooth access
docker run -d \
  --name meshcore-proxy \
  --net=host \
  --privileged \
  -v /var/run/dbus:/var/run/dbus:ro \
  ghcr.io/rgregg/meshcore-proxy:latest \
  --ble 12:34:56:78:90:AB
```

### TCP (WiFi companion firmware)

No device access is needed; the container only needs to reach the radio on the network:

```bash
docker run -d \
  --name meshcore-proxy \
  -p 5000:5000 \
  ghcr.io/rgregg/meshcore-proxy:latest \
  --tcp 192.168.1.50:5000
```

### Docker Compose

```bash
# USB Serial
docker compose --profile serial up -d

# BLE (set address in environment)
BLE_ADDRESS=12:34:56:78:90:AB docker compose --profile ble up -d

# TCP (WiFi companion firmware)
TCP_RADIO=192.168.1.50:5000 docker compose --profile tcp up -d
```

### View Logs

```bash
docker logs -f meshcore-proxy
```

## Running from Source

```bash
# Clone with submodules
git clone --recursive https://github.com/rgregg/meshcore-proxy.git
cd meshcore-proxy

# Or initialize submodules if already cloned
git submodule update --init --recursive

# Run directly
PYTHONPATH=src:meshcore_py/src python3 -m meshcore_proxy.cli \
  --serial /dev/ttyUSB0 --log-level info
```

## Configuration Examples

### Home Assistant Integration

Configure the [MeshCore Home Assistant integration](https://github.com/awolden/meshcore-ha) to connect via TCP:

- **Host:** IP address of machine running the proxy
- **Port:** 5000 (or your custom port)

### Running as a System Service (Linux)

Create `/etc/systemd/system/meshcore-proxy.service`:

```ini
[Unit]
Description=MeshCore Proxy
After=network.target

[Service]
Type=simple
ExecStart=/usr/local/bin/meshcore-proxy --serial /dev/ttyUSB0 --log-level info
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Enable and start:

```bash
sudo systemctl enable meshcore-proxy
sudo systemctl start meshcore-proxy
```

## Troubleshooting

### Permission denied on serial port (Linux)

Add your user to the `dialout` group:

```bash
sudo usermod -aG dialout $USER
# Log out and back in for changes to take effect
```

### Port already in use

Use a different port:

```bash
meshcore-proxy --serial /dev/ttyUSB0 --port 5001
```

### BLE connection fails

- Ensure Bluetooth is enabled and the device is in range
- **macOS**: Use UUID or device name, not MAC address
- **Linux**: You may need `sudo` or add user to `bluetooth` group
- **PIN-protected devices**: Pair at the OS level first (System Preferences on macOS, `bluetoothctl` on Linux), then the proxy will use the existing pairing

### TCP radio keeps disconnecting

- Make sure nothing else connects to the radio directly (an app, meshcore-cli, Home Assistant): the WiFi firmware drops the proxy whenever another client connects. Point those clients at the proxy instead.
- The proxy reconnects on its own, retrying with a growing delay (5 seconds up to 5 minutes) while the radio is unreachable. It enables TCP keepalive on the radio link, so a radio that silently drops off WiFi is noticed within about a minute even when no client is sending.
- If the proxy and the radio run on the same machine (for example a test setup), listen on a different port with `--port`.

### Radio not responding

- Check that the radio is running companion firmware (not repeater/room server)
- Verify the serial port, BLE address or TCP host and port is correct
- Try power cycling the radio

## Requirements

- Python 3.10+
- MeshCore companion radio with USB, BLE or WiFi companion firmware

## Development

### Building from Source

```bash
git clone --recursive https://github.com/rgregg/meshcore-proxy.git
cd meshcore-proxy
pip install -e ".[dev]"
```

### Running Tests

```bash
pytest
```

### Creating a Release

This project uses [setuptools-scm](https://github.com/pypa/setuptools-scm) for automatic versioning based on git tags.

**Version format:** Tags should follow the pattern `vX.Y.Z` or `vX.Y.Z-alpha` (e.g., `v0.4.0`, `v0.4.0-alpha`)

**Release process:**

1. Ensure all changes are committed and pushed
2. Create and push a version tag:
   ```bash
   git tag v0.4.0-alpha
   git push origin v0.4.0-alpha
   ```
3. GitHub Actions will automatically:
   - Build the package with the version from the tag
   - Publish to PyPI
   - Build and publish Docker images to GHCR

**Version resolution:**
- On a tagged commit: uses the exact tag version (e.g., `v0.4.0-alpha` → `0.4.0a0`)
- Between tags: uses a dev version (e.g., `0.4.0a1.dev2` for 2 commits after `v0.4.0-alpha`)

## License

MIT
