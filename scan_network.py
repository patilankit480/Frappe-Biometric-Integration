import socket
import sys

def check_port(ip, port, timeout=0.5):
    """Checks if a specific TCP port is open on an IP address."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            result = s.connect_ex((ip, port))
            return result == 0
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
    # Load EXTRA_SUBNETS from config.env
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
    except Exception:
        pass
    if not subnets:
        subnets = {"192.168.1", "192.168.0"}
    return list(subnets)

def main():
    ZK_PORT = 4370
    subnets = get_all_subnets()
    print(f"[*] Scanning subnets: {', '.join(sorted(subnets))}")
    print(f"[*] Looking for ZKTeco devices on port {ZK_PORT}...")
    print("[*] Using socket-based scan (no root required)...")

    found_devices = []
    all_ips = [f"{subnet}.{i}" for subnet in subnets for i in range(1, 255)]

    for target_ip in all_ips:
        if check_port(target_ip, ZK_PORT):
            print(f"[+] Found device at {target_ip}")
            found_devices.append(target_ip)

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

if __name__ == "__main__":
    main()
