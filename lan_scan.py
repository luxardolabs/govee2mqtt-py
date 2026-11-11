#!/usr/bin/env python3
"""Quick LAN discovery scan for Govee devices.

No API key or MQTT broker needed — just UDP multicast on the local network.

Sends scan packets via:
  - Multicast 239.255.255.250:4001
  - Subnet broadcast for each network interface
  - Global broadcast 255.255.255.255:4001
Repeats scans every 2s to catch slow responders.
"""

import array
import fcntl
import json
import socket
import struct
import sys
import time

MULTICAST_GROUP = "239.255.255.250"
SCAN_PORT = 4001
LISTEN_PORT = 4002
CMD_PORT = 4003
DEFAULT_TIMEOUT = 10

SCAN_MESSAGE = json.dumps(
    {"msg": {"cmd": "scan", "data": {"account_topic": "reserve"}}}
).encode()

STATUS_MESSAGE = json.dumps({"msg": {"cmd": "devStatus", "data": {}}}).encode()


def get_broadcast_addresses() -> list[str]:
    """Get broadcast addresses for all non-loopback IPv4 interfaces."""
    addrs = []
    try:
        # Use SIOCGIFCONF to list interfaces
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # Get list of interfaces
        max_interfaces = 32
        buf = array.array("B", b"\0" * max_interfaces * 40)
        ifconf = struct.pack(
            "iL", buf.buffer_info()[1] * buf.itemsize, buf.buffer_info()[0]
        )
        result = fcntl.ioctl(sock.fileno(), 0x8912, ifconf)  # SIOCGIFCONF
        size = struct.unpack("iL", result)[0]

        for i in range(0, size, 40):
            iface_name = buf[i : i + 16].tobytes().split(b"\0", 1)[0].decode()
            if iface_name == "lo":
                continue
            # Get broadcast address via SIOCGIFBRDADDR
            try:
                ifreq = struct.pack("256s", iface_name.encode())
                brdaddr = fcntl.ioctl(sock.fileno(), 0x8919, ifreq)  # SIOCGIFBRDADDR
                bcast_ip = socket.inet_ntoa(brdaddr[20:24])
                if bcast_ip != "0.0.0.0":
                    addrs.append(bcast_ip)
            except OSError:
                pass
        sock.close()
    except Exception:
        pass
    return list(set(addrs))


def send_scan_packets(sender: socket.socket) -> list[str]:
    """Send scan to multicast + all broadcast addresses. Returns list of targets."""
    targets = [MULTICAST_GROUP]

    # Add subnet broadcasts
    for bcast in get_broadcast_addresses():
        targets.append(bcast)

    # Add global broadcast
    targets.append("255.255.255.255")

    for target in targets:
        try:
            sender.sendto(SCAN_MESSAGE, (target, SCAN_PORT))
        except OSError:
            pass

    return targets


def format_color(color: dict | None) -> str:
    if not color:
        return "?"
    r, g, b = color.get("r", 0), color.get("g", 0), color.get("b", 0)
    return f"rgb({r},{g},{b})"


def main() -> None:
    timeout = int(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_TIMEOUT

    # Listener on port 4002
    listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    except AttributeError:
        pass
    listener.bind(("0.0.0.0", LISTEN_PORT))

    # Join multicast group
    mreq = struct.pack(
        "4s4s", socket.inet_aton(MULTICAST_GROUP), socket.inet_aton("0.0.0.0")
    )
    listener.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    listener.settimeout(0.5)

    # Sender with broadcast enabled
    sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sender.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    sender.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)

    print(f"Scanning for Govee devices (waiting {timeout}s, repeated scans)...")

    # First scan burst
    targets = send_scan_packets(sender)
    print(f"  Scan targets: {', '.join(targets)}")
    print()

    devices: dict[str, dict] = {}
    deadline = time.monotonic() + timeout
    next_scan = time.monotonic() + 2  # rescan every 2s

    while time.monotonic() < deadline:
        # Resend scan periodically
        if time.monotonic() >= next_scan:
            send_scan_packets(sender)
            next_scan = time.monotonic() + 2

        try:
            data, addr = listener.recvfrom(4096)
        except TimeoutError:
            continue

        try:
            msg = json.loads(data.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue

        response = msg.get("msg", {})
        cmd = response.get("cmd")

        if cmd == "scan":
            info = response.get("data", {})
            device_id = info.get("device", "unknown")
            if device_id not in devices:
                devices[device_id] = info
                sku = info.get("sku", "?")
                ip = info.get("ip", addr[0])
                print(f"  Found: {sku:<8} ID: {device_id}  IP: {ip}")

    if not devices:
        listener.close()
        sender.close()
        print("No devices found.")
        print()
        print("Troubleshooting:")
        print("  1. Enable LAN API in the Govee Home app for each device")
        print("  2. Ensure your machine is on the same subnet as the devices")
        print("  3. Check firewall allows UDP multicast (ports 4001-4003)")
        print("  4. Try: python3 lan_scan.py 15")
        return

    print(f"\n{'=' * 60}")
    print(f"Found {len(devices)} device(s). Querying status...\n")

    for device_id, info in devices.items():
        sku = info.get("sku", "?")
        ip = info.get("ip", "?")

        print(f"  {sku} ({device_id})")
        print(f"    IP: {ip}")

        # Send status request
        sender.sendto(STATUS_MESSAGE, (ip, CMD_PORT))

        # Wait for response on listener
        status_deadline = time.monotonic() + 3
        got_status = False

        while time.monotonic() < status_deadline:
            try:
                data, addr = listener.recvfrom(4096)
            except TimeoutError:
                continue

            try:
                msg = json.loads(data.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue

            response = msg.get("msg", {})
            if response.get("cmd") == "devStatus":
                status = response.get("data", {})
                on_off = "ON" if status.get("onOff") else "OFF"
                brightness = status.get("brightness", "?")
                color = format_color(status.get("color"))
                kelvin = status.get("colorTemInKelvin", 0)
                if kelvin:
                    color_info = f"{color}  ColorTemp: {kelvin}K"
                else:
                    color_info = color
                print(
                    f"    State: {on_off}  Brightness: {brightness}%  Color: {color_info}"
                )
                got_status = True
                break

        if not got_status:
            print("    State: (no response)")
        print()

    listener.close()
    sender.close()


if __name__ == "__main__":
    main()
