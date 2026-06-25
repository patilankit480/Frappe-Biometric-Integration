#!/usr/bin/env python3
"""
ZKTeco Unified Fetcher - Auto-Discovery & Attendance Retrieval
A single-file solution to discover devices on the network and fetch their attendance data
without manual configuration.
"""

from zk import ZK, const
import sys
import os
import socket
from datetime import datetime, timedelta
import platform
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading
import requests
import json
import time
import logging
import hashlib
from logging.handlers import TimedRotatingFileHandler

CACHE_FILE = ".discovery_cache.json"
DEDUP_CACHE_FILE = ".dedup_cache.json"
PENDING_FILE = "pending.json"

def _setup_sync_loggers(log_dir):
    """Return (success_logger, error_logger) with midnight-rotating file handlers (30 days)."""
    os.makedirs(log_dir, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

    def _make(name, filename):
        logger = logging.getLogger(name)
        if not logger.handlers:
            h = TimedRotatingFileHandler(
                os.path.join(log_dir, filename),
                when="midnight",
                backupCount=30,
                encoding="utf-8",
            )
            h.setFormatter(fmt)
            logger.addHandler(h)
            logger.setLevel(logging.INFO)
        return logger

    return _make("sync.success", "success.log"), _make("sync.error", "error.log")

class UnifiedBiometricFetcher:
    def __init__(self, port=4370, timeout=1.0, password=0, no_push=False):
        self.port = port
        self.timeout = timeout
        self.password = password
        self.no_push = no_push
        self.found_devices = []
        self.print_lock = threading.Lock()
        self.config = self.load_full_config()
        # Honor DEVICE_PORT from config.env (was previously ignored).
        try:
            self.port = int(self.config.get('DEVICE_PORT') or self.port)
        except (TypeError, ValueError):
            pass
        if self.port != 4370:
            print(f"[!] DEVICE_PORT={self.port} — ZK biometric protocol expects 4370. "
                  f"Set DEVICE_PORT=4370 if attendance sync fails.")
        self.shift_sync_cache = {}  # Fallback cache for Shift Type sync timestamps
        self.device_registry = {}   # Primary: devices registered in ERPNext, keyed by serial_number
        self.discovery_cache = self.load_discovery_cache()
        self._dedup_cache = self._load_dedup_cache()
        self.session = requests.Session()
        if self.config.get('API_KEY') and self.config.get('API_SECRET'):
            self.session.headers.update({
                "Authorization": f"token {self.config['API_KEY']}:{self.config['API_SECRET']}",
                "Content-Type": "application/json",
                "Accept": "application/json"
            })
            # Enforce HTTPS — refuse to send credentials over plain HTTP
            site = self.config.get('FRAPPE_SITE', '')
            if site and not site.startswith('https://'):
                raise ValueError(
                    f"FRAPPE_SITE must use https:// (got: {site!r}). "
                    "Refusing to send API credentials over insecure transport."
                )
            # Increase connection pool size for concurrent pushes (HTTPS only)
            adapter = requests.adapters.HTTPAdapter(pool_connections=20, pool_maxsize=20)
            self.session.mount("https://", adapter)
        # Load device registry from ERPNext — replaces SHIFT_DEVICE_MAP in config.env
        self.device_registry = self._load_device_registry()

    def _load_device_registry(self):
        """
        Fetches all Active Biometric Device Registration records from ERPNext.
        Returns a dict keyed by serial_number for O(1) lookup during sync.
        Falls back to empty dict if ERPNext is unreachable (tool still works via SHIFT_DEVICE_MAP).
        """
        site = self.config.get('FRAPPE_SITE')
        if not site or not self.config.get('API_KEY'):
            return {}
        try:
            url = f"{site.rstrip('/')}/api/method/tb_hotel_core.tb_hotel_core.api.biometric.get_active_devices"
            response = self.session.get(url, timeout=10)
            if response.status_code == 200:
                devices = response.json().get("message", [])
                registry = {}
                for d in devices:
                    sn = d.get("serial_number") or d.get("name")
                    if sn:
                        registry[sn] = d
                print(f"[*] Loaded {len(registry)} device(s) from ERPNext registry.")
                return registry
            else:
                print(f"[!] ERPNext device registry returned HTTP {response.status_code}. Using config.env fallback.")
        except Exception as e:
            print(f"[!] Could not load ERPNext device registry: {e}. Using config.env fallback.")
        return {}

    def update_device_sync_status(self, serial_number, timestamp, error=None):
        """
        Updates last_sync and sync_error on the Biometric Device Registration record in ERPNext.
        Called after each successful device sync. Replaces the Shift Type update.
        """
        site = self.config.get('FRAPPE_SITE')
        if not site:
            return False
        try:
            url = f"{site.rstrip('/')}/api/method/tb_hotel_core.tb_hotel_core.api.biometric.update_sync_status"
            payload = {
                "serial_number": serial_number,
                "last_sync": str(timestamp),
                "error": error or ""
            }
            response = self.session.post(url, json=payload, timeout=10)
            if response.status_code == 200:
                print(f"[*] Updated last_sync for device {serial_number} → {timestamp}")
                return True
            else:
                print(f"[!] Failed to update device sync status: HTTP {response.status_code}")
        except Exception as e:
            print(f"[!] Error updating device sync status: {e}")
        return False

    LAST_SYNC_FILE = "last_sync.json"

    def _get_local_last_sync(self, device_sn):
        """Read last_sync timestamp for device from local last_sync.json."""
        try:
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), self.LAST_SYNC_FILE)
            if os.path.exists(path):
                with open(path) as f:
                    data = json.load(f)
                raw = data.get(device_sn)
                if raw:
                    return datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
        except Exception:
            pass
        return None

    def _set_local_last_sync(self, device_sn, timestamp):
        """Write last_sync timestamp for device to local last_sync.json."""
        try:
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), self.LAST_SYNC_FILE)
            data = {}
            if os.path.exists(path):
                with open(path) as f:
                    data = json.load(f)
            data[device_sn] = str(timestamp)
            with open(path, 'w') as f:
                json.dump(data, f, indent=2)
            print(f"[*] Saved last_sync for {device_sn} → {timestamp}")
        except Exception as e:
            print(f"[!] Could not save last_sync.json: {e}")

    # ── Dedup cache (local, no Frappe query needed) ──────────────────────────
    def _dedup_key(self, device_sn, user_id, timestamp):
        raw = f"{device_sn}|{user_id}|{timestamp}"
        return hashlib.sha1(raw.encode()).hexdigest()

    def _load_dedup_cache(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), DEDUP_CACHE_FILE)
        try:
            if os.path.exists(path):
                with open(path) as f:
                    return set(json.load(f))
        except Exception:
            pass
        return set()

    def _save_dedup_cache(self, cache):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), DEDUP_CACHE_FILE)
        try:
            # Prune to last 100k entries to prevent unbounded growth
            entries = list(cache)[-100_000:]
            with open(path, 'w') as f:
                json.dump(entries, f)
        except Exception:
            pass

    def _is_duplicate(self, device_sn, user_id, timestamp):
        return self._dedup_key(device_sn, user_id, timestamp) in self._dedup_cache

    def _mark_pushed(self, device_sn, user_id, timestamp):
        self._dedup_cache.add(self._dedup_key(device_sn, user_id, timestamp))

    # ── Pending retry queue ───────────────────────────────────────────────────
    def _load_pending(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), PENDING_FILE)
        try:
            if os.path.exists(path):
                with open(path) as f:
                    return json.load(f)
        except Exception:
            pass
        return {}

    def _save_pending(self, pending):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), PENDING_FILE)
        try:
            with open(path, 'w') as f:
                json.dump(pending, f, indent=2)
        except Exception:
            pass

    def _add_pending(self, device_sn, att, name=""):
        pending = self._load_pending()
        key = self._dedup_key(device_sn, att.user_id, att.timestamp)
        if key not in pending:
            pending[key] = {
                "device_sn": device_sn,
                "user_id": str(att.user_id),
                "timestamp": str(att.timestamp),
                "status": att.status,
                "name": name,
                "attempts": 0,
            }
            self._save_pending(pending)

    def _retry_pending(self):
        """Retry all pending records. Remove successes, increment attempt count."""
        pending = self._load_pending()
        if not pending:
            return
        print(f"[*] Retrying {len(pending)} pending record(s)...")
        resolved = []
        for key, rec in pending.items():
            if rec.get("attempts", 0) >= 10:
                resolved.append(key)  # Give up after 10 attempts
                continue

            class _FakeAtt:
                pass

            fake = _FakeAtt()
            fake.user_id = rec["user_id"]
            fake.timestamp = datetime.strptime(rec["timestamp"], "%Y-%m-%d %H:%M:%S")
            fake.status = rec.get("status", 1)

            success, msg = self.push_to_frappe_fallback(fake, rec["device_sn"], "retry")
            rec["attempts"] = rec.get("attempts", 0) + 1
            if success:
                self._mark_pushed(rec["device_sn"], rec["user_id"], fake.timestamp)
                resolved.append(key)
                print(f"    [+] Retry OK: {rec['name']} @ {rec['timestamp']}")
            else:
                print(f"    [-] Retry fail ({rec['attempts']}/10): {rec['name']} — {msg}")
        for key in resolved:
            pending.pop(key, None)
        self._save_pending(pending)
        if resolved:
            print(f"[*] Resolved {len(resolved)} pending record(s).")

    # ── Logging ───────────────────────────────────────────────────────────────
    def _log_push(self, success, att, device_sn, msg="", name=""):
        """Write one structured line to logs/success.log or logs/error.log."""
        try:
            log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
            success_log, error_log = _setup_sync_loggers(log_dir)
            line = f"device={device_sn} | user={att.user_id} | name={name} | punch={att.timestamp} | status={att.status}"
            if success:
                success_log.info(line)
            else:
                error_log.error(line + f" | reason={msg}")
        except Exception:
            pass

    def _get_employee_from_registry(self, sn, user_id):
        """
        Looks up the ERPNext Employee ID for a given ZK device user_id by checking
        the Employee Device Mapping child table stored in device_registry.
        Returns employee name string, or None if not mapped.
        """
        mappings = self.device_registry.get(sn, {}).get("employee_mappings", [])
        user_id_str = str(user_id)
        for m in mappings:
            if str(m.get("attendance_device_id", "")) == user_id_str:
                return m.get("employee")
        return None

    def push_checkin_with_known_employee(self, att, device_sn, device_id, employee_id):
        """
        Creates an Employee Checkin record directly using a known employee ID.
        Used when the registry path resolves the employee — no Employee doctype
        field lookup is performed at all.
        """
        site = self.config.get('FRAPPE_SITE')
        if not site:
            return False, "Config Missing (Site)"

        in_values = [0, 3, 4]
        out_values = [1, 2, 5]
        if att.status in in_values:
            log_type = "IN"
        elif att.status in out_values:
            log_type = "OUT"
        else:
            log_type = ""

        device_id_str = f"{device_id} (SN:{device_sn})" if device_id and device_id != "N/A" else device_sn

        payload = {
            "employee": employee_id,
            "log_type": log_type,
            "time": str(att.timestamp),
            "device_id": device_id_str,
            "plugin_name": "ZK-Biometric-Tool"
        }

        try:
            url = f"{site.rstrip('/')}/api/resource/Employee Checkin"
            response = self.session.post(url, json=payload, timeout=10)
            if response.status_code in [200, 201]:
                # PATCH time to ensure device punch time is saved
                try:
                    msg = response.json().get("data") or response.json().get("message", {})
                    doc_name = msg.get("name") if isinstance(msg, dict) else (msg if isinstance(msg, str) else None)
                    if doc_name:
                        self.session.put(
                            f"{site.rstrip('/')}/api/resource/Employee Checkin/{doc_name}",
                            json={"time": str(att.timestamp)},
                            timeout=10
                        )
                except Exception:
                    pass
                return True, "Success"
            err_msg = f"HTTP {response.status_code}"
            try:
                server_msgs = response.json().get('_server_messages', '[]')
                if isinstance(server_msgs, str):
                    msgs = json.loads(server_msgs)
                    err_msg = msgs[0].get('message', err_msg) if msgs else err_msg
            except Exception:
                pass
            return False, err_msg
        except Exception as e:
            return False, str(e)[:30]

    def get_local_subnets(self):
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
        # Cached subnets from previous successful discoveries
        for subnet in self.discovery_cache.get('subnets', []):
            if subnet:
                subnets.add(subnet)
        for entry in self.config.get('EXTRA_SUBNETS', '').split(','):
            entry = entry.strip().rstrip('.')
            if entry:
                subnets.add(entry)
        if not subnets:
            subnets = {"192.168.100", "192.168.0"}
        # Expand each /24 base to its full /16 when SCAN_PREFIX=16, so a device
        # that DHCPs into any subnet of the LAN is still enumerated.
        if str(self.config.get('SCAN_PREFIX', '24')).strip() == '16':
            expanded = set()
            for s in subnets:
                octs = s.split('.')
                if len(octs) >= 2:
                    base = '.'.join(octs[:2])
                    expanded.update(f"{base}.{i}" for i in range(256))
                else:
                    expanded.add(s)
            subnets = expanded
            print(f"[*] SCAN_PREFIX=16: scanning {len(subnets)} subnets (~{len(subnets)*254} hosts). This takes a few minutes.")
        else:
            print(f"[*] Detected subnets to scan: {', '.join(sorted(subnets))}")
        return list(subnets)

    def check_port(self, ip, port):
        """
        ZK liveness check. Tries TCP first (instant RST on dead hosts = fast
        negatives), then a UDP CMD_CONNECT probe. ZK devices are UDP-native and
        frequently have TCP disabled, so a TCP-only check silently misses a
        working device — that is the classic 'on the network but not discovered'
        failure.
        """
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(1.0)
                if s.connect_ex((ip, port)) == 0:
                    return True
        except Exception:
            pass
        try:
            from zk_discover import zk_probe
            return zk_probe(ip, port, timeout=0.8)
        except Exception:
            return False

    def load_full_config(self):
        """Loads all configuration from config.env"""
        config = {
            'DEVICE_IP': None,
            'FRAPPE_SITE': None,
            'API_KEY': None,
            'API_SECRET': None,
            'SHIFT_TYPE': None,
            'SHIFT_DEVICE_MAP': {},
            'USER_MAP': {},
            'EXTRA_SUBNETS': ''
        }
        try:
            env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.env")
            if os.path.exists(env_path):
                with open(env_path, 'r') as f:
                    for line in f:
                        line = line.strip()
                        if not line or line.startswith("#"):
                            continue
                        if "=" in line:
                            key, val = line.split("=", 1)
                            key = key.strip()
                            val = val.strip().strip('"').strip("'")
                            if key == 'USER_MAP' or key == 'SHIFT_DEVICE_MAP':
                                try:
                                    config[key] = json.loads(val)
                                except json.JSONDecodeError as e:
                                    print(f"[!] WARNING: Failed to parse {key} as JSON: {e}")
                                    print(f"[!] Check config.env for trailing commas or invalid syntax in {key}")
                            else:
                                config[key] = val
        except Exception as e:
            print(f"[!] Error loading config: {e}")
        return config

    def load_config_ip(self):
        """Backward compatibility for discovery logic"""
        return self.config.get('DEVICE_IP')

    def get_shifts_for_device(self, device_sn, device_id=None):
        """Returns ALL shift types mapped to a device SN or Device ID, or [default shift type]"""
        mapping = self.config.get('SHIFT_DEVICE_MAP', {})
        device_id_str = str(device_id) if device_id is not None else None
        matched = []
        for shift_name, identifiers in mapping.items():
            if device_sn in identifiers or (device_id_str and device_id_str in identifiers):
                matched.append(shift_name)
        if matched:
            return matched
        default = self.config.get('SHIFT_TYPE')
        return [default] if default else []

    def push_to_frappe(self, att, device_sn, device_id):
        """Pushes a single attendance record to Frappe using the standard HRMS method"""
        site = self.config.get('FRAPPE_SITE')
        api_key = self.config.get('API_KEY')
        api_secret = self.config.get('API_SECRET')

        if not site or not api_key or not api_secret:
            return False, "Config Missing (Site/Keys)"

        # Mapping ZK Punch Types to ERPNext IN/OUT
        # 0: Check-In, 1: Check-Out, 4: OT-In, 5: OT-Out
        # We'll follow the reference script logic
        in_values = [0, 3, 4]
        out_values = [1, 2, 5]
        
        if att.status in in_values:
            log_type = "IN"
        elif att.status in out_values:
            log_type = "OUT"
        else:
            # If log type is not recognized or machine returns empty/None
            log_type = ""

        # Combine Machine ID and Serial Number as requested
        device_id_str = f"{device_id} (SN:{device_sn})" if device_id and device_id != "N/A" else device_sn

        # Standard HRMS payload
        payload = {
            "employee_field_value": str(att.user_id),
            "timestamp": str(att.timestamp),
            "device_id": device_id_str,
            "log_type": log_type
        }


        # Try hrms prefix first (v14+), then erpnext (v13-)
        methods = [
            "hrms.hr.doctype.employee_checkin.employee_checkin.add_log_based_on_employee_field",
            "erpnext.hr.doctype.employee_checkin.employee_checkin.add_log_based_on_employee_field"
        ]

        last_err = "Unknown Error"
        for method in methods:
            try:
                url = f"{site.rstrip('/')}/api/method/{method}"
                response = self.session.post(url, json=payload, timeout=10)
                
                if response.status_code == 200:
                    return True, "Success"
                
                if response.status_code == 404:
                    continue # Try next method
                
                # If it's a 403 or 500, we might want to see the error message
                try:
                    error_data = response.json()
                    if '_server_messages' in error_data:
                        msgs = json.loads(error_data['_server_messages'])
                        last_err = msgs[0].get('message', f"HTTP {response.status_code}")
                    else:
                        last_err = f"HTTP {response.status_code}"
                except:
                    last_err = f"HTTP {response.status_code}"
                    
            except Exception as e:
                last_err = str(e)
                continue

        # If all methods fail or return errors, try fallback
        return self.push_to_frappe_fallback(att, device_sn, device_id)

    def push_to_frappe_fallback(self, att, device_sn, device_id):
        """Looks up Employee by attendance_device_id then POSTs Employee Checkin directly."""
        site = self.config.get('FRAPPE_SITE')
        fieldname = self.config.get('FRAPPE_EMPLOYEE_FIELD', 'attendance_device_id')

        in_values = [0, 3, 4]
        out_values = [1, 2, 5]
        if att.status in in_values:
            log_type = "IN"
        elif att.status in out_values:
            log_type = "OUT"
        else:
            log_type = ""

        try:
            # 1. Lookup employee
            res_lookup = self.session.get(
                f"{site.rstrip('/')}/api/resource/Employee",
                params={
                    "filters": json.dumps([[fieldname, "=", str(att.user_id)]]),
                    "fields": json.dumps(["name"])
                },
                timeout=10
            )
            if res_lookup.status_code != 200:
                return False, f"Lookup HTTP {res_lookup.status_code}"
            data = res_lookup.json().get("data", [])
            if not data:
                return False, f"Not Found: {fieldname}={att.user_id}"
            employee_id = data[0]["name"]

            # 2. POST Employee Checkin with device punch timestamp
            device_id_str = f"{device_id} (SN:{device_sn})" if device_id and device_id != "N/A" else device_sn
            checkin_payload = {
                "employee": employee_id,
                "log_type": log_type,
                "time": str(att.timestamp),
                "device_id": device_id_str,
                "plugin_name": "ZK-Biometric-Tool"
            }
            res_checkin = self.session.post(
                f"{site.rstrip('/')}/api/resource/Employee Checkin",
                json=checkin_payload,
                timeout=10
            )
            if res_checkin.status_code in [200, 201]:
                # PATCH time to ensure device punch time is saved
                # (some HRMS validate hooks override time with now() on insert)
                try:
                    msg = res_checkin.json().get("data") or res_checkin.json().get("message", {})
                    doc_name = msg.get("name") if isinstance(msg, dict) else (msg if isinstance(msg, str) else None)
                    if doc_name:
                        self.session.put(
                            f"{site.rstrip('/')}/api/resource/Employee Checkin/{doc_name}",
                            json={"time": str(att.timestamp)},
                            timeout=10
                        )
                except Exception:
                    pass
                return True, "Success"

            if res_checkin.status_code == 417:
                return False, "Duplicate checkin (already exists in Frappe)"
            err_msg = f"HTTP {res_checkin.status_code}"
            try:
                server_msgs = res_checkin.json().get('_server_messages', '[]')
                if isinstance(server_msgs, str):
                    msgs = json.loads(server_msgs)
                    err_msg = msgs[0].get('message', err_msg) if msgs else err_msg
            except Exception:
                pass
            return False, err_msg[:40]

        except Exception as e:
            return False, str(e)[:40]

    def get_last_sync_from_erpnext(self, shift_type):
        """Fetches the last_sync_of_checkin from the specified Shift Type in ERPNext"""
        site = self.config.get('FRAPPE_SITE')
        if not site:
            return None
        
        # Check local run cache first
        if shift_type in self.shift_sync_cache:
            return self.shift_sync_cache[shift_type]
        
        try:
            url = f"{site.rstrip('/')}/api/resource/Shift Type/{shift_type}"
            response = self.session.get(url, timeout=10)
            if response.status_code == 200:
                data = response.json().get("data", {})
                last_sync = data.get("last_sync_of_checkin")
                if last_sync:
                    try:
                        dt = datetime.strptime(last_sync.split('.')[0], "%Y-%m-%d %H:%M:%S")
                        self.shift_sync_cache[shift_type] = dt
                        return dt
                    except:
                        return None
            return None
        except Exception as e:
            print(f"[!] Error fetching last sync from ERPNext: {e}")
            return None

    def update_last_sync_in_erpnext(self, shift_type, timestamp):
        """Updates the last_sync_of_checkin field in ERPNext for the specified Shift Type"""
        site = self.config.get('FRAPPE_SITE')
        if not site or not timestamp:
            return False
            
        try:
            url = f"{site.rstrip('/')}/api/resource/Shift Type/{shift_type}"
            payload = {"last_sync_of_checkin": str(timestamp)}
            response = self.session.put(url, json=payload, timeout=10)
            if response.status_code == 200:
                print(f"[*] Updated last_sync_of_checkin for {shift_type} to {timestamp}")
                return True
            else:
                print(f"[!] Failed to update Shift Type sync: HTTP {response.status_code}")
                return False
        except Exception as e:
            print(f"[!] Error updating last sync in ERPNext: {e}")
            return False

    def load_discovery_cache(self):
        """Loads previously found IPs to speed up recurring runs"""
        try:
            env_dir = os.path.dirname(os.path.abspath(__file__))
            cache_path = os.path.join(env_dir, CACHE_FILE)
            if os.path.exists(cache_path):
                with open(cache_path, 'r') as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        # Migrate old format
                        return {'ips': data, 'subnets': list(set(".".join(ip.split(".")[:3]) for ip in data))}
                    return data
        except:
            pass
        return {'ips': [], 'subnets': []}

    def save_discovery_cache(self, ips):
        """Saves current active IPs to cache"""
        try:
            env_dir = os.path.dirname(os.path.abspath(__file__))
            cache_path = os.path.join(env_dir, CACHE_FILE)
            # Merge new subnets with previously known ones so subnets persist
            # even if a device is temporarily offline
            existing = self.discovery_cache.get('subnets', [])
            new_subnets = [".".join(ip.split(".")[:3]) for ip in ips]
            merged_subnets = list(set(existing + new_subnets))
            data = {'ips': list(set(ips)), 'subnets': merged_subnets}
            with open(cache_path, 'w') as f:
                json.dump(data, f)
        except:
            pass

    def discover_and_fetch(self, subnets, date_filter):
        """Scans the network and fetches data immediately using concurrency"""
        configured_ip = self.load_config_ip()
        found_ips = []
        
        # 1. Try Configured IP
        if configured_ip:
            print(f"[*] Checking priority IP from config: {configured_ip}...")
            if self.check_port(configured_ip, self.port):
                found_ips.append(configured_ip)

        # 2. UDP broadcast discovery (ZK-native, cross-subnet, zero-config)
        if not found_ips:
            try:
                from zk_discover import broadcast_discover
                print("[*] Broadcasting ZK discovery probe (finds devices on any subnet of this LAN)...")
                bcast_ips = broadcast_discover(port=self.port, timeout=2.0)
                if bcast_ips:
                    print(f"[+] Broadcast found {len(bcast_ips)} device(s): {', '.join(bcast_ips)}")
                    found_ips.extend(bcast_ips)
            except Exception as e:
                print(f"[!] Broadcast discovery skipped: {e}")

        # 3. Try Discovery Cache
        cache_ips = self.discovery_cache.get('ips', [])
        if not found_ips and cache_ips:
            print(f"[*] Checking {len(cache_ips)} previously discovered devices...")
            with ThreadPoolExecutor(max_workers=min(len(cache_ips), 50)) as executor:
                future_to_ip = {executor.submit(self.check_port, ip, self.port): ip for ip in cache_ips if ip != configured_ip}
                for future in as_completed(future_to_ip):
                    if future.result():
                        found_ips.append(future_to_ip[future])
            
            if found_ips:
                print(f"[+] Found {len(found_ips)} devices via cache.")

        # 3. Full Network Scan (Only if no devices found or explicitly requested)
        if not found_ips:
            print(f"[*] Cache empty or no devices found. Starting full auto-discovery on subnets: {', '.join(subnets)}...")
            all_ips = []
            for subnet in subnets:
                for i in range(1, 255):
                    all_ips.append(f"{subnet}.{i}")

            # Use ThreadPoolExecutor for fast scanning; scale up for /16 sweeps
            max_workers = 256 if len(all_ips) > 5000 else 100
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                future_to_ip = {executor.submit(self.check_port, ip, self.port): ip for ip in all_ips}
                scanned_count = 0
                for future in as_completed(future_to_ip):
                    ip = future_to_ip[future]
                    scanned_count += 1
                    if scanned_count % 50 == 0:
                        sys.stdout.write(".")
                        sys.stdout.flush()
                    try:
                        if future.result():
                            found_ips.append(ip)
                            print(f"\n[+] Found active biometric device at {ip}")
                    except Exception: pass
            print("\n[*] Scan complete.")

        if not found_ips:
            return 0, 0, None

        # Save successful IPs to cache for next run
        self.save_discovery_cache(found_ips)

        print(f"[*] Processing {len(found_ips)} device(s)...")
        
        success_count = 0
        shift_max_ts = {}  # {shift_name: max_latest_timestamp} — one entry per shift

        with ThreadPoolExecutor(max_workers=min(len(found_ips), 5)) as executor:
            future_to_fetch = {executor.submit(self.fetch_data_from_device, ip, date_filter, cmd_args=getattr(self, '_current_args', None)): ip for ip in found_ips}
            for future in as_completed(future_to_fetch):
                success, latest_ts, dev_shifts = future.result()
                if success:
                    success_count += 1
                    if latest_ts and dev_shifts:
                        for shift in dev_shifts:
                            if shift not in shift_max_ts or latest_ts > shift_max_ts[shift]:
                                shift_max_ts[shift] = latest_ts

        # Retry pending records from previous runs (employee may now be mapped)
        if not getattr(self, 'no_push', True):
            self._retry_pending()

        # Persist dedup cache after all devices processed
        self._save_dedup_cache(self._dedup_cache)

        return len(found_ips), success_count, shift_max_ts

    def fetch_data_from_device(self, ip, date_filter=None, cmd_args=None):
        """Connects to a single device and retrieves all details"""
        zk = ZK(ip, port=self.port, timeout=5, password=self.password, force_udp=False, ommit_ping=True)
        conn = None
        
        output = []
        output.append(f"\n{'='*60}")
        output.append(f"DEVICE PROFILE: {ip}")
        output.append(f"{'='*60}")
        
        try:
            conn = zk.connect()
            conn.disable_device()
            
            # 1. Get Identifiers (SN and Device ID)
            try: 
                sn = conn.get_serialnumber()
            except: 
                try: sn = conn.get_sn()
                except: sn = "N/A"

            # Fetch Device ID (Machine Number)
            device_id = "N/A"
            try:
                cmd_res = conn._ZK__send_command(const.CMD_OPTIONS_RRQ, b'DeviceID\x00', 1024)
                if cmd_res.get('status'):
                    device_id = conn._ZK__data.split(b'=', 1)[-1].split(b'\x00')[0].decode()
            except:
                pass
            
            # 2. Determine actual date filter.
            #    Priority: local (last_sync.json) → registry (ERPNext) → legacy (Shift Type)
            actual_filter = date_filter
            is_explicit_date = cmd_args and (cmd_args.today or cmd_args.all or cmd_args.yesterday)
            sync_mode = self.config.get('SYNC_MODE', '').strip().lower()
            using_local = sync_mode == 'local'
            using_registry = (not using_local) and (sn in self.device_registry)
            device_shifts = []

            if not is_explicit_date:
                if using_local:
                    # LOCAL MODE — last_sync stored in last_sync.json per device SN
                    local_ts = self._get_local_last_sync(sn)
                    if local_ts:
                        actual_filter = local_ts
                        print(f"[*] [{sn}] Incremental sync from last_sync.json: {actual_filter}")
                    else:
                        actual_filter = None
                        print(f"[!] [{sn}] No last_sync in last_sync.json. Fetching ALL records.")
                elif using_registry:
                    # REGISTRY PATH — use last_sync from Biometric Device Registration
                    last_sync_str = self.device_registry[sn].get("last_sync")
                    if last_sync_str:
                        try:
                            actual_filter = datetime.strptime(last_sync_str.split('.')[0], "%Y-%m-%d %H:%M:%S")
                            print(f"[*] [{sn}] Using device registry last_sync: {actual_filter}")
                        except ValueError:
                            actual_filter = None
                    else:
                        actual_filter = None
                        print(f"[!] [{sn}] Device has never been synced. Fetching ALL records.")
                else:
                    # LEGACY FALLBACK — use earliest last_sync_of_checkin from Shift Types
                    device_shifts = self.get_shifts_for_device(sn, device_id)
                    if device_shifts:
                        earliest_sync = None
                        for shift in device_shifts:
                            ts = self.get_last_sync_from_erpnext(shift)
                            if ts is not None:
                                if earliest_sync is None or ts < earliest_sync:
                                    earliest_sync = ts
                        if earliest_sync is not None:
                            actual_filter = earliest_sync
                            print(f"[*] [{sn}] [legacy] Using earliest last_sync across {len(device_shifts)} shift(s): {earliest_sync}")
                        else:
                            actual_filter = None
                            print(f"[!] [{sn}] [legacy] No last_sync found. Fetching ALL records.")
                    else:
                        device_shifts = []
            
            # 3. Fetch Attendance (Main payload)
            attendance = conn.get_attendance()

            # Drop corrupt future-dated records (e.g. device clock glitch → 2033).
            # These would otherwise always pass the incremental filter and get
            # re-pushed to Frappe on every run.
            now = datetime.now()
            corrupt = [att for att in attendance if att.timestamp > now]
            if corrupt:
                attendance = [att for att in attendance if att.timestamp <= now]
                print(f"[!] Skipped {len(corrupt)} future-dated (corrupt) record(s) on {ip}.")

            if actual_filter:
                if isinstance(actual_filter, datetime):
                    attendance = [att for att in attendance if att.timestamp > actual_filter]
                else:
                    attendance = [att for att in attendance if att.timestamp.date() == actual_filter]
            
            # 4. ONLY if new records found, fetch metadata (Additional info)
            latest_timestamp = None  # Initialize before block so return always has a value
            if attendance:
                # Fetch Device Info
                info = {'SN': sn, 'Device ID': device_id}
                try: info['Name'] = conn.get_device_name()
                except: info['Name'] = "N/A"
                try: info['Firmware'] = conn.get_firmware_version()
                except: info['Firmware'] = "N/A"
                try: info['Platform'] = conn.get_platform()
                except: info['Platform'] = "N/A"
                try: info['MAC'] = conn.get_mac()
                except: info['MAC'] = "N/A"

                output.append(f"[*] Found {len(attendance)} new records. Fetching metadata for {ip}...")
                for k, v in info.items():
                    output.append(f"    - {k:<10}: {v}")

                # Fetch Users (Only if needed for display)
                users = conn.get_users()
                user_map = {u.user_id: u.name for u in users}
                
                output.append("\n    " + "-"*75)
                header = f"    {'User ID':<10} | {'Name':<25} | {'Timestamp':<25} | {'Status'}"
                if not self.no_push:
                    header += " | Frappe Push"
                output.append(header)
                output.append("    " + "-"*75)

                for att in attendance:
                    u_name = user_map.get(att.user_id, "Unknown")
                    in_values = [0, 3, 4]
                    out_values = [1, 2, 5]
                    if att.status in in_values:
                        status_label = "IN"
                    elif att.status in out_values:
                        status_label = "OUT"
                    else:
                        status_label = ""
                    row = f"    {att.user_id:<10} | {u_name[:25]:<25} | {str(att.timestamp):<25} | {status_label:<8}"
                    
                    if not self.no_push:
                        # Skip if already pushed (local dedup — no Frappe query)
                        if self._is_duplicate(sn, att.user_id, att.timestamp):
                            push_status = "Skip: cached"
                            row += f" | {push_status}"
                            output.append(row)
                            continue

                        if using_local:
                            success, msg = self.push_to_frappe_fallback(att, sn, device_id)
                        elif using_registry:
                            employee_id = self._get_employee_from_registry(sn, att.user_id)
                            if employee_id:
                                success, msg = self.push_checkin_with_known_employee(
                                    att, sn, device_id, employee_id
                                )
                            else:
                                success, msg = False, "Not in mapping table"
                        else:
                            success, msg = self.push_to_frappe(att, sn, device_id)

                        if success:
                            push_status = "OK"
                            self._mark_pushed(sn, att.user_id, att.timestamp)
                            if not latest_timestamp or att.timestamp > latest_timestamp:
                                latest_timestamp = att.timestamp
                        elif "Duplicate checkin" in msg:
                            # Already in Frappe — treat as success for dedup purposes
                            push_status = "Skip: duplicate"
                            self._mark_pushed(sn, att.user_id, att.timestamp)
                            if not latest_timestamp or att.timestamp > latest_timestamp:
                                latest_timestamp = att.timestamp
                        elif "Not Found" in msg:
                            # Employee not mapped — queue for retry
                            push_status = f"Pending: {msg[:15]}..."
                            self._add_pending(sn, att, name=u_name)
                            self._log_push(False, att, sn, msg, name=u_name)
                        else:
                            push_status = f"Fail: {msg[:15]}..."
                            self._log_push(False, att, sn, msg, name=u_name)

                        if success:
                            self._log_push(True, att, sn, msg, name=u_name)
                        row += f" | {push_status}"
                    output.append(row)
                
                output.append("    " + "-"*75)

            # Thread-safe printing
            if output:
                with self.print_lock:
                    print("\n".join(output))

            # Post-push sync update
            # last_sync = latest REAL punch timestamp actually pushed. This lives
            # in the same clock domain as the incremental filter (att.timestamp),
            # so it can never skip or duplicate records. Future-dated/corrupt
            # records were already dropped above, so latest_timestamp can never be
            # poisoned (e.g. a 2033 glitch can no longer reach this value).
            if not self.no_push and latest_timestamp:
                if using_local:
                    # LOCAL PATH — persist watermark to last_sync.json
                    self._set_local_last_sync(sn, latest_timestamp)
                    return True, latest_timestamp, []
                elif using_registry:
                    # PRIMARY PATH — update Biometric Device Registration record
                    self.update_device_sync_status(sn, latest_timestamp)
                    return True, latest_timestamp, []
                # LEGACY PATH — return device_shifts so main() updates Shift Type(s)
            return True, latest_timestamp, device_shifts if not using_registry else []

        except Exception as e:
            with self.print_lock:
                print(f"[!] Error processing {ip}: {e}")
            return False, None, []
        finally:
            if conn:
                try: conn.enable_device()
                except: pass
                conn.disconnect()

def main():
    parser = argparse.ArgumentParser(description="Unified ZKTeco Auto-Fetch Tool")
    parser.add_argument('--ip', type=str, help='Directly connect to this IP (skips discovery)')
    parser.add_argument('--today', action='store_true', help='Fetch only today\'s attendance')
    parser.add_argument('--yesterday', action='store_true', help='Fetch only yesterday\'s attendance')
    parser.add_argument('--all', action='store_true', help='Fetch all attendance records')
    parser.add_argument('--no-push', action='store_true', help='Do NOT push data to Frappe (local view only)')
    parser.add_argument('--shift-type', type=str, help='Sync based on this Shift Type in ERPNext')
    parser.add_argument('--cameras', action='store_true', help='Discover ZK CCTV cameras/NVRs (ONVIF + RTSP/SDK ports) and exit')
    args = parser.parse_args()

    if args.cameras:
        from scan_network import scan_cameras
        scan_cameras()
        return

    # Create fetcher first to access config
    fetcher = UnifiedBiometricFetcher(no_push=args.no_push)
    fetcher._current_args = args # Store args for thread pool use
    
    # Determine shift type from arg or config
    shift_type = args.shift_type or fetcher.config.get('SHIFT_TYPE')

    # Determine date filter
    date_filter = None
    if shift_type:
        print(f"[*] Syncing based on Shift Type: {shift_type}")
        date_filter = fetcher.get_last_sync_from_erpnext(shift_type)
        if date_filter:
            print(f"[*] Last Sync Timestamp: {date_filter}")
        else:
            print(f"[!] No previous sync found for {shift_type}. Fetching ALL logs.")
    elif args.yesterday:
        date_filter = (datetime.now() - timedelta(days=1)).date()
        print(f"[*] Filtering for: YESTERDAY ({date_filter})")
    elif args.today:
        date_filter = datetime.now().date()
        print("[*] Filtering for: TODAY")
    elif args.all:
        date_filter = None
        print("[*] Filtering for: ALL RECORDS")
    else:
        # Default to today (fetch everything from midnight to now)
        date_filter = datetime.now().date()
        print(f"[*] Filtering for: TODAY ({date_filter})")
    
    no_push = args.no_push
    if not no_push:
        # Check if config has required keys if we ARE pushing
        if not fetcher.config.get('FRAPPE_SITE') or not fetcher.config.get('API_KEY'):
            print("[!] Warning: Config missing Frappe keys. Defaulting to --no-push mode.")
            no_push = True
    
    # Update fetcher if no_push was changed
    fetcher.no_push = no_push
    
    # 1. Start discovery and immediate fetching
    if args.ip:
        print(f"[*] Using direct IP: {args.ip}")
        total_found = 1
        success, latest_ts, dev_shifts = fetcher.fetch_data_from_device(args.ip, date_filter, cmd_args=args)
        success_count = 1 if success else 0
        shift_max_ts = {}
        if success and latest_ts and dev_shifts:
            for shift in dev_shifts:
                shift_max_ts[shift] = latest_ts
    else:
        subnets = fetcher.get_local_subnets()
        total_found, success_count, shift_max_ts = fetcher.discover_and_fetch(subnets, date_filter)

    if total_found == 0:
        print("\n[!] No devices discovered. Ensure you are on the same network as the devices.")
        return

    # Update each Shift Type with its own max timestamp — prevents backward movement
    if not no_push and shift_max_ts:
        for shift, ts in shift_max_ts.items():
            fetcher.update_last_sync_in_erpnext(shift, ts)

    print(f"\n{'-'*60}")
    print(f"COMPLETE: Processed {success_count} / {total_found} discovered devices.")
    print(f"{'-'*60}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[!] Process cancelled by user.")
        sys.exit(0)
