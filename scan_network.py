import socket
import sys

def check_port(ip, port, timeout=0.5):
    """
    ZK liveness check: TCP connect, then a UDP CMD_CONNECT probe. ZK devices are
    UDP-native and often have TCP disabled, so a TCP-only check misses working
    devices.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            if s.connect_ex((ip, port)) == 0:
                return True
    except Exception:
        pass
    try:
        from zk_discover import zk_probe
        return zk_probe(ip, port, timeout=0.8)
    except Exception:
        return False

def get_all_subnets():
    subnets = set()
    try:
        import psutil
        for iface, addrs in psutil.net_if_addrs().items():
            for addr in addrs:
                if addr.family == socket.AF_INET and not addr.address.startswith("127."):
                    subnets.add(".".join(addr.address.split(".")[:3]))
    except ImportError:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            subnets.add(".".join(s.getsockname()[0].split(".")[:3]))
            s.close()
        except Exception:
            pass
    # Load EXTRA_SUBNETS and SCAN_PREFIX from config.env
    scan_prefix = "24"
    try:
        import os
        env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.env")
        if os.path.exists(env_path):
            with open(env_path) as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("EXTRA_SUBNETS="):
                        val = line.split("=", 1)[1].strip().strip('"').strip("'")
                        for entry in val.split(','):
                            entry = entry.strip().rstrip('.')
                            if entry:
                                subnets.add(entry)
                    elif line.startswith("SCAN_PREFIX="):
                        scan_prefix = line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    if not subnets:
        subnets = {"192.168.1", "192.168.0"}
    # Expand each /24 base to its full /16 when SCAN_PREFIX=16.
    if scan_prefix == "16":
        expanded = set()
        for s in subnets:
            octs = s.split('.')
            if len(octs) >= 2:
                base = '.'.join(octs[:2])
                expanded.update(f"{base}.{i}" for i in range(256))
            else:
                expanded.add(s)
        subnets = expanded
    return list(subnets)

def main():
    ZK_PORT = 4370
    found = set()

    # 1. ZK-native UDP broadcast — finds devices on any IP of the same L2 LAN
    #    instantly, regardless of DHCP-assigned address.
    try:
        from zk_discover import broadcast_discover
        print("[*] Broadcasting ZK discovery probe...")
        for ip in broadcast_discover(port=ZK_PORT, timeout=2.0):
            print(f"[+] Found device at {ip} (broadcast)")
            found.add(ip)
    except Exception as e:
        print(f"[!] Broadcast skipped: {e}")

    # 2. Threaded UDP/TCP sweep of every candidate subnet — enumerates the
    #    current device IP even when broadcast is blocked (routed subnet).
    subnets = get_all_subnets()
    print(f"[*] Scanning subnets: {', '.join(sorted(subnets))}")
    print(f"[*] Looking for ZKTeco devices on port {ZK_PORT}...")

    from concurrent.futures import ThreadPoolExecutor
    all_ips = [f"{subnet}.{i}" for subnet in subnets for i in range(1, 255)]
    if len(all_ips) > 5000:
        print(f"[*] Sweeping {len(all_ips)} hosts — this takes a few minutes...")
    workers = 256 if len(all_ips) > 5000 else 100
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        results = ex.map(lambda ip: (ip, check_port(ip, ZK_PORT)), all_ips)
        for ip, ok in results:
            done += 1
            if done % 2000 == 0:
                print(f"    ...{done}/{len(all_ips)} scanned")
            if ok and ip not in found:
                print(f"[+] Found device at {ip}")
                found.add(ip)

    found_devices = sorted(found)
    print("\n" + "="*50)
    print(f"{'Detected ZKTeco Device IP':<25} | {'Port'}")
    print("-" * 50)
    if not found_devices:
        print(f"No devices found on port {ZK_PORT}.")
        print("[!] If devices are on a different subnet, set EXTRA_SUBNETS in config.env")
    else:
        for ip in found_devices:
            print(f"{ip:<25} | {ZK_PORT}")
    print("="*50)
    print(f"[*] Scan complete. Found {len(found_devices)} device(s).")

def tcp_open(ip, port, timeout=0.6):
    """Plain TCP connect check (no ZK UDP probe)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            return s.connect_ex((ip, port)) == 0
    except Exception:
        return False


def onvif_discover(timeout=3.0):
    """
    ONVIF WS-Discovery (UDP multicast 239.255.255.250:3702). Returns set of
    responding camera IPs. Many ZK/Hik/Dahua cameras answer; some SDK-only
    cameras don't, which is why we also TCP-scan camera ports.
    """
    import uuid, re
    msg = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
        'xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" '
        'xmlns:dn="http://www.onvif.org/ver10/network/wsdl">'
        '<e:Header><w:MessageID>uuid:%s</w:MessageID>'
        '<w:To e:mustUnderstand="true">urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>'
        '<w:Action e:mustUnderstand="true">http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action>'
        '</e:Header><e:Body><d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types>'
        '</d:Probe></e:Body></e:Envelope>' % uuid.uuid4()
    )
    found = set()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        s.settimeout(timeout)
        s.sendto(msg.encode(), ("239.255.255.250", 3702))
        while True:
            try:
                _data, addr = s.recvfrom(8192)
            except socket.timeout:
                break
            found.add(addr[0])
    except Exception:
        pass
    finally:
        s.close()
    return found


# Strong camera signals. A host is reported as a camera if any of these is open.
CAMERA_PORTS = {554: "RTSP", 8000: "Hik/ZK-SDK", 37777: "Dahua", 8899: "ONVIF"}


def scan_cameras():
    """Discovers IP cameras / NVRs: ONVIF WS-Discovery + camera-port TCP sweep."""
    from concurrent.futures import ThreadPoolExecutor

    onvif_ips = onvif_discover(timeout=3.0)
    if onvif_ips:
        print(f"[+] ONVIF responders: {', '.join(sorted(onvif_ips))}")
    else:
        print("[*] No ONVIF responders (SDK-only cameras still found by port scan).")

    subnets = get_all_subnets()
    print(f"[*] Scanning subnets for cameras: {', '.join(sorted(subnets))}")
    hosts = [f"{subnet}.{i}" for subnet in subnets for i in range(1, 255)]
    tasks = [(ip, p) for ip in hosts for p in CAMERA_PORTS]
    if len(hosts) > 5000:
        print(f"[*] Sweeping {len(hosts)} hosts — this takes a few minutes...")

    open_ports = {}  # ip -> [port, ...]
    with ThreadPoolExecutor(max_workers=300) as ex:
        for ip, p, ok in ex.map(lambda t: (t[0], t[1], tcp_open(t[0], t[1])), tasks):
            if ok:
                open_ports.setdefault(ip, []).append(p)

    cameras = sorted(set(open_ports) | onvif_ips)
    print("\n" + "=" * 60)
    print(f"{'Camera / NVR IP':<18} | {'Open ports':<28} | RTSP")
    print("-" * 60)
    if not cameras:
        print("No cameras found.")
        print("[!] If on another subnet, add it to EXTRA_SUBNETS in config.env")
    else:
        for ip in cameras:
            ports = open_ports.get(ip, [])
            label = ", ".join(f"{p}/{CAMERA_PORTS[p]}" for p in sorted(ports)) or "ONVIF only"
            rtsp = f"rtsp://{ip}:554/" if 554 in ports else "-"
            print(f"{ip:<18} | {label:<28} | {rtsp}")
    print("=" * 60)
    print(f"[*] Scan complete. Found {len(cameras)} camera(s).")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="ZK network discovery")
    parser.add_argument('--cameras', action='store_true',
                        help='Discover ZK CCTV cameras/NVRs (ONVIF + RTSP/SDK ports) instead of biometric terminals')
    args = parser.parse_args()
    if args.cameras:
        scan_cameras()
    else:
        main()
