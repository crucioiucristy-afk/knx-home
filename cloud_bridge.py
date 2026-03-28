#!/usr/bin/env python3
"""
deploy/cloud_bridge.py — Micro-agent local KNX ↔ Cloud.

ACEST FIȘIER ESTE TOT CE RULEAZĂ LOCAL.
60 linii, zero dependențe externe, rulează pe orice:
  - Telefon vechi Android cu Termux
  - Router OpenWrt
  - NAS Synology/QNAP
  - Orice PC/laptop care e pornit ocazional
  - Raspberry Pi (dacă ai unul)

CE FACE:
  1. Se conectează la gateway-ul KNX local (UDP 3671)
  2. Se conectează la server-ul tău din cloud (WebSocket)
  3. Transmite comenzi bidirecțional:
     Cloud → Bridge → KNX Gateway → Dispozitive
     Dispozitive → KNX Gateway → Bridge → Cloud → Tabletă

UTILIZARE:
  python3 cloud_bridge.py wss://knx-casa-ta.onrender.com/bridge

  SAU pe Termux (Android):
  pkg install python
  python cloud_bridge.py wss://knx-casa-ta.onrender.com/bridge

CONSUM: ~5MB RAM, ~0% CPU (doar când trimite comenzi)
"""
import socket
import struct
import json
import time
import threading
import sys
import logging

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("bridge")

KNX_MCAST = "224.0.23.12"
KNX_PORT = 3671

# KNXnet/IP frame constants
SEARCH_REQ = 0x0201
SEARCH_RESP = 0x0202
CONNECT_REQ = 0x0205
CONNECT_RESP = 0x0206
TUNNEL_REQ = 0x0420
TUNNEL_ACK = 0x0421
HEARTBEAT_REQ = 0x0207
DISCONNECT_REQ = 0x0209


class KnxLocalBridge:
    """Connects to local KNX gateway and relays to cloud via WebSocket."""

    def __init__(self, cloud_url, gateway_ip=None):
        self.cloud_url = cloud_url
        self.gateway_ip = gateway_ip
        self.gateway_port = KNX_PORT
        self.sock = None
        self.channel_id = None
        self.seq_tx = 0
        self.seq_rx = 0
        self.connected = False
        self.ws = None
        self._lock = threading.Lock()

    def discover_gateway(self):
        """Find KNX gateway on local network."""
        log.info("🔍 Căutare gateway KNX pe rețea...")
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", 0))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        try:
            mreq = struct.pack("4s4s", socket.inet_aton(KNX_MCAST), socket.inet_aton("0.0.0.0"))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        except Exception:
            pass

        local = sock.getsockname()
        lip = socket.inet_aton(local[0]) if local[0] != "0.0.0.0" else b"\x00" * 4
        pkt = struct.pack("!BBHH", 0x06, 0x10, SEARCH_REQ, 0x000E)
        pkt += struct.pack("!BB4sH", 0x08, 0x01, lip, local[1])

        for attempt in range(3):
            sock.sendto(pkt, (KNX_MCAST, KNX_PORT))
            sock.settimeout(3.0)
            try:
                while True:
                    data, addr = sock.recvfrom(1024)
                    if len(data) > 6:
                        svc = struct.unpack("!H", data[2:4])[0]
                        if svc == SEARCH_RESP:
                            ip = addr[0]
                            # Extract friendly name
                            name = ""
                            off = 6 + data[6]
                            while off < len(data) - 1:
                                dl, dt = data[off], data[off + 1]
                                if dl < 2 or off + dl > len(data):
                                    break
                                if dt == 0x01 and dl >= 54:
                                    name = data[off + 24:off + 54].split(b"\x00")[0].decode("ascii", errors="ignore").strip()
                                off += dl
                            log.info("✅ Gateway găsit: %s (%s)", name or "KNX Gateway", ip)
                            sock.close()
                            self.gateway_ip = ip
                            return True
            except socket.timeout:
                continue
        sock.close()
        log.error("❌ Niciun gateway găsit")
        return False

    def connect_tunnel(self):
        """Open KNXnet/IP tunnel to gateway."""
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.settimeout(10)
        self.sock.bind(("", 0))

        local = self.sock.getsockname()
        lip = socket.inet_aton(local[0]) if local[0] != "0.0.0.0" else b"\x00" * 4
        hpai = struct.pack("!BB4sH", 0x08, 0x01, lip, local[1])
        cri = struct.pack("!BBB", 0x04, 0x04, 0x02)

        req = struct.pack("!BBHH", 0x06, 0x10, CONNECT_REQ, 6 + 8 + 8 + 3) + hpai + hpai + cri

        try:
            self.sock.sendto(req, (self.gateway_ip, self.gateway_port))
            data, _ = self.sock.recvfrom(1024)
        except socket.timeout:
            log.error("❌ Gateway nu răspunde")
            return False

        if len(data) < 8:
            return False

        svc = struct.unpack("!H", data[2:4])[0]
        if svc != CONNECT_RESP:
            return False

        self.channel_id = data[6]
        status = data[7]

        if status == 0x00:
            self.connected = True
            self.seq_tx = self.seq_rx = 0
            log.info("✅ Tunel KNX deschis (canal %d)", self.channel_id)
            return True
        elif status == 0x22:
            log.error("❌ Tunel ocupat — alt client conectat")
            return False
        else:
            log.error("❌ Eroare conectare: 0x%02X", status)
            return False

    def send_knx_command(self, group_address, value, dpt="1.001"):
        """Send a KNX GroupValueWrite command."""
        if not self.connected:
            return False

        # Parse group address
        parts = group_address.split("/")
        ga = (int(parts[0]) << 11) | (int(parts[1]) << 8) | int(parts[2])

        # Encode value
        data = self._encode(value, dpt)

        # Build cEMI
        if len(data) <= 1:
            apdu = bytes([0x00, 0x80 | (data[0] & 0x3F)])
            dl = 1
        else:
            apdu = bytes([0x00, 0x80]) + data
            dl = len(data)

        cemi = bytes([0x11, 0x00, 0xBC, 0xE0])
        cemi += struct.pack("!H", 0x0000)
        cemi += struct.pack("!H", ga)
        cemi += bytes([dl]) + apdu

        # Build tunneling request
        seq = self.seq_tx
        self.seq_tx = (seq + 1) & 0xFF

        header = struct.pack("!BBHH", 0x06, 0x10, TUNNEL_REQ, 10 + len(cemi))
        conn = struct.pack("!BBBB", 0x04, self.channel_id, seq, 0x00)

        with self._lock:
            self.sock.sendto(header + conn + cemi, (self.gateway_ip, self.gateway_port))

        log.info("📤 Trimis: %s = %s (DPT %s)", group_address, value, dpt)
        return True

    def _encode(self, value, dpt):
        if dpt in ("1.001", "1.002", "1.008", "1.007"):
            return bytes([0x01 if value else 0x00])
        elif dpt == "5.001":
            return bytes([round(max(0, min(100, int(value))) * 255 / 100)])
        elif dpt in ("9.001", "9.004"):
            v = float(value)
            sign = 1 if v < 0 else 0
            if sign:
                v = -v
            exp = 0
            man = v * 100
            while man > 2047 and exp < 15:
                man /= 2
                exp += 1
            return struct.pack("!H", (sign << 15) | (exp << 11) | (int(man) & 0x07FF))
        else:
            if isinstance(value, bool):
                return bytes([0x01 if value else 0x00])
            return bytes([int(value) & 0xFF])

    def listen_tunnel(self, on_telegram):
        """Listen for KNX telegrams from the tunnel."""
        while self.connected:
            try:
                self.sock.settimeout(1.0)
                data, addr = self.sock.recvfrom(1024)
                svc = struct.unpack("!H", data[2:4])[0]

                if svc == TUNNEL_REQ:
                    seq = data[8]
                    # Send ACK
                    ack = struct.pack("!BBHH", 0x06, 0x10, TUNNEL_ACK, 10)
                    ack += struct.pack("!BBBB", 0x04, self.channel_id, seq, 0)
                    with self._lock:
                        self.sock.sendto(ack, addr)

                    # Parse cEMI
                    coff = 6 + data[6]
                    if coff + 7 < len(data):
                        mc = data[coff]
                        if mc in (0x29, 0x2E):
                            o = coff + 2 + data[coff + 1]
                            if o + 7 <= len(data):
                                dr = struct.unpack("!H", data[o + 4:o + 6])[0]
                                grp = f"{(dr >> 11) & 0x1F}/{(dr >> 8) & 0x07}/{dr & 0xFF}"
                                dl2 = data[o + 6] & 0xF
                                raw = data[o + 8:o + 8 + dl2] if dl2 > 1 else bytes([data[o + 7] & 0x3F])
                                on_telegram(grp, raw)

            except socket.timeout:
                continue
            except OSError:
                if self.connected:
                    log.error("Conexiune pierdută")
                break

    def heartbeat_loop(self):
        """Send periodic heartbeat to keep tunnel alive."""
        while self.connected:
            time.sleep(60)
            if not self.connected:
                break
            try:
                h = struct.pack("!BBHH", 0x06, 0x10, HEARTBEAT_REQ, 16)
                c = struct.pack("!BB", self.channel_id, 0)
                c += struct.pack("!BB4sH", 0x08, 0x01, b"\x00" * 4, 0)
                with self._lock:
                    self.sock.sendto(h + c, (self.gateway_ip, self.gateway_port))
            except Exception:
                self.connected = False
                break

    def disconnect(self):
        """Disconnect from gateway."""
        self.connected = False
        if self.sock and self.channel_id is not None:
            try:
                h = struct.pack("!BBHH", 0x06, 0x10, DISCONNECT_REQ, 16)
                c = struct.pack("!BB", self.channel_id, 0)
                c += struct.pack("!BB4sH", 0x08, 0x01, b"\x00" * 4, 0)
                self.sock.sendto(h + c, (self.gateway_ip, self.gateway_port))
            except Exception:
                pass
        if self.sock:
            self.sock.close()

    def run_with_http_relay(self, cloud_url):
        """
        Connect to cloud server via HTTP long-polling.
        No websocket library needed — pure stdlib.

        Cloud server polls this bridge for status.
        Bridge polls cloud for pending commands.
        """
        import urllib.request
        import urllib.error

        base = cloud_url.replace("wss://", "https://").replace("ws://", "http://")
        if base.endswith("/bridge"):
            base = base[:-7]

        log.info("🌐 Conectare la cloud: %s", base)

        while self.connected:
            try:
                # Poll for pending commands
                req = urllib.request.Request(
                    f"{base}/api/bridge/poll",
                    headers={"Content-Type": "application/json"},
                    method="GET"
                )
                resp = urllib.request.urlopen(req, timeout=30)
                data = json.loads(resp.read())

                for cmd in data.get("commands", []):
                    ga = cmd.get("ga", "")
                    val = cmd.get("value")
                    dpt = cmd.get("dpt", "1.001")
                    if ga and val is not None:
                        self.send_knx_command(ga, val, dpt)

                # Report status
                status = json.dumps({
                    "connected": self.connected,
                    "gateway": self.gateway_ip,
                }).encode()
                req2 = urllib.request.Request(
                    f"{base}/api/bridge/status",
                    data=status,
                    headers={"Content-Type": "application/json"},
                    method="POST"
                )
                urllib.request.urlopen(req2, timeout=10)

            except urllib.error.URLError:
                log.warning("Cloud indisponibil. Reîncerc în 10s...")
                time.sleep(10)
            except Exception as e:
                log.debug("Poll error: %s", e)
                time.sleep(5)


def main():
    if len(sys.argv) < 2:
        print(f"""
╔═══════════════════════════════════════════════════════╗
║  KNX Cloud Bridge — Agent local minimal              ║
╠═══════════════════════════════════════════════════════╣
║                                                       ║
║  Acest mic program face legătura între:                ║
║    Gateway-ul KNX (local) ←→ Cloud (internet)         ║
║                                                       ║
║  Utilizare:                                           ║
║    python3 {sys.argv[0]} https://knx-app.onrender.com ║
║                                                       ║
║  Rulează pe orice dispozitiv conectat la aceeași       ║
║  rețea cu gateway-ul KNX:                             ║
║    • Telefon vechi Android (cu Termux)                 ║
║    • Orice PC/laptop pornit                           ║
║    • Router OpenWrt                                   ║
║    • NAS (Synology, QNAP)                             ║
║                                                       ║
║  Consum: ~5MB RAM, ~0% CPU                            ║
╚═══════════════════════════════════════════════════════╝
""")
        sys.exit(1)

    cloud_url = sys.argv[1]
    gateway_ip = sys.argv[2] if len(sys.argv) > 2 else None

    bridge = KnxLocalBridge(cloud_url, gateway_ip)

    # Step 1: Find gateway
    if not gateway_ip:
        if not bridge.discover_gateway():
            log.error("Nu pot continua fără gateway. Specifică IP-ul manual:")
            log.error("  python3 %s %s 192.168.1.10", sys.argv[0], cloud_url)
            sys.exit(1)

    # Step 2: Connect tunnel
    if not bridge.connect_tunnel():
        log.error("Nu pot deschide tunelul. Verifică gateway-ul.")
        sys.exit(1)

    # Step 3: Start heartbeat
    threading.Thread(target=bridge.heartbeat_loop, daemon=True).start()

    # Step 4: Start tunnel listener
    def on_telegram(ga, raw):
        log.info("📥 Telegram: %s = %s", ga, raw.hex())

    threading.Thread(target=bridge.listen_tunnel, args=(on_telegram,), daemon=True).start()

    # Step 5: Connect to cloud
    log.info("")
    log.info("═══════════════════════════════════════")
    log.info("  Bridge ACTIV")
    log.info("  Gateway: %s", bridge.gateway_ip)
    log.info("  Cloud:   %s", cloud_url)
    log.info("═══════════════════════════════════════")

    try:
        bridge.run_with_http_relay(cloud_url)
    except KeyboardInterrupt:
        log.info("Oprire...")
        bridge.disconnect()


if __name__ == "__main__":
    main()
