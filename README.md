# ZK Biometric Discovery Tool

A professional utility for automatically discovering ZKTeco biometric devices on a local network, fetching attendance records, and syncing them to Frappe/ERPNext with correct punch timestamps.

## Features

- **Zero-Config Discovery**: ZKTeco-native UDP broadcast finds devices on any IP subnet — no IP configuration needed.
- **Multi-Interface Scanning**: Auto-detects every network interface and caches subnets where devices are found.
- **Incremental Sync**: Two sync modes — `local` (last_sync.json per device) or `registry` (ERPNext Biometric Device Registration).
- **Dedup Protection**: Local SHA-256 cache prevents duplicate Employee Checkins without extra Frappe permissions.
- **Retry Queue**: Records that fail due to unmapped employees are stored in `pending.json` and retried automatically on the next run.
- **Structured Logging**: `logs/success.log` and `logs/error.log` with midnight rotation, 30-day retention.
- **Multi-OS Support**: Windows, Linux, macOS.

---

## Quick Start

### 1. Configure credentials

```bash
cp config.env.example config.env
chmod 600 config.env   # restrict read access
```

Edit `config.env` and fill in your values. **Never commit `config.env`** — it is gitignored.

### 2. Install dependencies

```bash
pip3 install -r requirements.txt
```

### 3. Run

```bash
# Sync attendance to ERPNext
python3 fetch_attendance_all.py

# Dry run — discover devices and show records without pushing
python3 fetch_attendance_all.py --no-push
```

---

## Configuration (`config.env`)

Copy `config.env.example` to `config.env` and fill in your values.

| Variable | Required | Description |
|---|---|---|
| `FRAPPE_SITE` | Yes | ERPNext URL — **must be `https://`** |
| `API_KEY` | Yes | Frappe API key (User → API Access) |
| `API_SECRET` | Yes | Frappe API secret |
| `SYNC_MODE` | Yes | `local` or `registry` (see below) |
| `FRAPPE_EMPLOYEE_FIELD` | local mode only | ERPNext Employee field that stores the biometric user ID (default: `attendance_device_id`) |
| `DEVICE_PORT` | No | ZKTeco port (default: `4370`) |
| `EXTRA_SUBNETS` | No | Extra subnets to scan (e.g. `192.168.1,10.0.0`) |
| `SCAN_PREFIX` | No | `24` (default, fast) or `16` (full /16, slow) |

### Sync Modes

#### `SYNC_MODE=local` (recommended for most setups)

- Uses `last_sync.json` to track the last pushed punch timestamp per device.
- Pushes via direct `Employee Checkin` POST — looks up employee by `FRAPPE_EMPLOYEE_FIELD`.
- **Frappe setup required**: Each employee must have their biometric user ID set in the `attendance_device_id` field (or whichever field `FRAPPE_EMPLOYEE_FIELD` points to).
- **Frappe permission required**: The API user's role must have **permlevel 0** write access to the `time` field on Employee Checkin (`Customize Form → Employee Checkin → time → Permlevel: 0`).

#### `SYNC_MODE=registry`

- Create ERPNext **Biometric Device Registration** doctype to manage devices and employee mappings.
- Last sync timestamp is stored in the ERPNext record (no local `last_sync.json` needed).

---

## Employee Mapping Setup (local mode)

1. In ERPNext, open **HR → Employee** for each employee.
2. Find the **Attendance Device ID** field (or the field matching `FRAPPE_EMPLOYEE_FIELD`).
3. Enter the employee's biometric user ID (shown in the tool output as `User ID`).
4. Save.

Employees without this field set will appear as `Pending: Not Found` in the tool output and be queued in `pending.json` for automatic retry once mapped.

---

## Frappe Permission Requirements

The API user must have:

| Permission | Where to set |
|---|---|
| Read/Write on **Employee Checkin** | Role → Permissions |
| **Permlevel 0** on `time` field | Customize Form → Employee Checkin → `time` → Permlevel: 0 |
| Read on **Employee** (for field lookup) | Role → Permissions |

Without permlevel 0 on `time`, Frappe silently ignores the punch timestamp and stores the server's current time instead.

---

## Logs

| File | Contents |
|---|---|
| `logs/success.log` | Successfully pushed records |
| `logs/error.log` | Failed pushes with reason |

Both rotate at midnight, keeping 30 days. Format:
```
2026-06-25 10:41:46 | device=CJOU231160072 | user=120 | name=Ankitpatil | punch=2026-06-24 19:24:37 | status=1
```

Common error reasons:
- `Duplicate checkin (already exists in Frappe)` — already pushed, safely skipped
- `Not Found: attendance_device_id=X` — employee not mapped in ERPNext (queued for retry)

---

## Automation (every 30 minutes)

### Linux / macOS

```bash
crontab -e
```
Add:
```bash
*/30 * * * * flock -n /tmp/zk_biometric.lock -c "cd /path/to/tool && python3 fetch_attendance_all.py >> /dev/null 2>&1"
```

### Windows (Task Scheduler)

1. Create Basic Task → name: `ZK_Biometric_Sync`
2. Trigger: Daily, repeat every 30 minutes, indefinitely
3. Action: Start `run_sync.bat`
4. Settings tab → "If task is already running" → **Do not start a new instance**

---

## Discovery

How device discovery works on each run:

1. ZKTeco-native **UDP broadcast probe** — finds any ZK device on the LAN regardless of subnet.
2. **Previously cached IPs** (`.discovery_cache.json`).
3. **Threaded subnet sweep** — TCP then ZK UDP `CMD_CONNECT` per host (fallback).

If devices are on a different subnet and broadcast is blocked, add their subnet to `EXTRA_SUBNETS` or assign the PC a second IP in the device's subnet:

```bash
# Linux
sudo ip addr add 192.168.1.250/24 dev eth0
# Windows (admin)
netsh interface ipv4 add address "Ethernet" 192.168.1.250 255.255.255.0
```

---

## Camera / NVR Discovery

```bash
python3 fetch_attendance_all.py --cameras
```

Runs ONVIF WS-Discovery + TCP sweep of camera ports (`554`, `8000`, `37777`, `8899`). Prints `rtsp://` URLs for found devices. Cameras and biometric terminals are scanned independently.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| No devices found | Run `python3 zk_discover.py` to diagnose |
| Wrong time in Employee Checkin | Set `time` field permlevel=0 in Frappe (see Frappe Permission Requirements) |
| `Not Found` for an employee | Set `attendance_device_id` in their ERPNext Employee record |
| `Duplicate checkin` errors | Already pushed — safely ignored, not a real error |
| `FRAPPE_SITE must use https://` | Config has `http://` URL — change to `https://` |

---

## Security

- `config.env` is **gitignored** — credentials are never committed.
- HTTPS is **enforced** in code — the tool refuses to start if `FRAPPE_SITE` uses `http://`.
- Dedup cache uses SHA-256 hashing.
- `config.env` should have `chmod 600` permissions.

---

*This tool is intended for authorized use in hotel/enterprise attendance management systems.*
