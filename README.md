# ZK Biometric Discovery Tool

A professional utility for automatically discovering and identifying ZKTeco biometric devices within a local network. It handles discovery, identity retrieval, and attendance fetching in one pass.

##  Features
- **Zero-Config Discovery**: ZKTeco-native UDP broadcast finds devices on **any IP subnet of the LAN** — no need to know or configure the device's IP range, even when the PC and devices are on different subnets (e.g. PC on `192.168.23.x`, device on `192.168.1.x`).
- **Multi-Interface Scanning**: Auto-detects every network interface on the PC and remembers subnets where devices were found.
- **Multi-OS Support**: Optimized for Windows, Linux, and macOS.
- **ERP Integration**: Pushes attendance logs to Frappe/ERPNext.
- **Advanced Syncing**: Supports mapping specific devices to individual Shift Types for independent synchronization.

### How discovery works
On each run the tool tries, in order:
1. A configured/priority IP (if set).
2. **UDP broadcast probe** — one packet, finds any ZK device sharing the LAN's broadcast domain regardless of IP subnet.
3. Previously discovered IPs/subnets (cached in `.discovery_cache.json`).
4. A threaded sweep of every detected + cached + configured subnet (fallback). Each host is probed **TCP first, then a ZK UDP `CMD_CONNECT` packet** — ZK terminals are UDP-native and often have TCP disabled, so a TCP-only check silently misses working devices.

Subnets where devices are found are saved automatically, so later runs locate them instantly.

## 💻 OS-Specific Setup & Usage

Select your operating system below for tailored instructions.

---

### 🪟 Windows (Command Prompt / PowerShell)

1.  **Prerequisites**:
    - Python 3.7+ installed.
    - Network access to biometric devices (Wi-Fi or LAN).
2.  **Download/Clone**: Extract the project to a folder (e.g., `C:\zk-tool`).
3.  **Open Terminal**: Open **Command Prompt** or **PowerShell**.
4.  **Navigate**: `cd C:\zk-tool`
5.  **Install Dependencies**:
    ```cmd
    pip install -r requirements.txt
    ```
6.  **Run the Tool**:
    ```cmd
    # Discover devices and view logs
    python fetch_attendance_all.py
    ```

---

### 🐧 Linux (Ubuntu/Debian)

1.  **Prerequisites**:
    - Network access to biometric devices (Wi-Fi or LAN).
2.  **Install Python & Pip**:
    ```bash
    sudo apt update && sudo apt install python3 python3-pip
    ```
3.  **Navigate to Project**: `cd path/to/zk-biometric-discovery-tool`
4.  **Install Dependencies**:
    ```bash
    pip3 install -r requirements.txt
    ```
5.  **Run the Tool**:
    ```bash
    # Discover devices and view logs
    python3 fetch_attendance_all.py
    ```

---

### 🍎 macOS

1.  **Prerequisites**:
    - Network access to biometric devices (Wi-Fi or LAN).
2.  **Automated Setup**:
    ```bash
    chmod +x setup_mac.sh && ./setup_mac.sh
    ```
3.  **Manual Setup** (if automated fails):
    - Install [Homebrew](https://brew.sh/).
    - `brew install python`
    - `pip3 install -r requirements.txt`
4.  **Run the Tool**:
    ```bash
    # Discover devices and view logs
    python3 fetch_attendance_all.py
    ```

---

## ⚙️ Configuration (`config.env`)

Before running the tool in production mode, edit `config.env` to connect to your ERP and configure device mappings.

### Basic ERP Config
- `FRAPPE_SITE`: Your ERP URL (e.g., `https://your-erp.com`).
- `API_KEY` & `API_SECRET`: Your User API keys.

### Network / Discovery Config
- `DEVICE_PORT`: ZKTeco service port (default `4370`).
- `EXTRA_SUBNETS`: Optional. Comma-separated subnet prefixes to force-scan when broadcast is blocked on the network. Usually **not needed** — broadcast discovery handles cross-subnet automatically. Example:
  ```bash
  EXTRA_SUBNETS=192.168.1,10.0.0
  ```
- `SCAN_PREFIX`: Optional, `24` (default) or `16`. When set to `16`, each `/24` base in `EXTRA_SUBNETS` is expanded to its full `/16` (256 subnets, ~65k hosts) so a device that DHCP-floats into **any** subnet of the LAN is still found. Slower (a few minutes); leave at `24` unless a device keeps changing subnets.

### Advanced Shift-Device Mapping
To support multiple devices or machines running simultaneously, map Serial Numbers or Device IDs (Machine Number) to Shift Types:
```bash
# JSON format: {"Shift Name": ["IDENTIFIER1", "IDENTIFIER2"]}
SHIFT_DEVICE_MAP='{"General Shift": ["Serial Number" or "Device ID"], "Night Shift": ["Serial Number" or "Device ID"]}'
```

---

## ⏰ Automation (Running every 30 mins)

To keep your attendance data synced automatically, you can set up a scheduled task.

### 🐧 Linux & 🍎 macOS (using `cron` + `flock`)

1. **Find your Python path**:
   ```bash
   which python3
   ```
2. **Open crontab**:
   ```bash
   crontab -e
   ```
3. **Add the following line** (Replace `/path/to/tool` with your actual directory):
   ```bash
   */30 * * * * flock -n /tmp/zk_biometric.lock -c "cd /path/to/tool && /usr/bin/python3 fetch_attendance_all.py >> cron_log.txt 2>&1"
   ```
   > [!TIP]
   > `flock -n` ensures that if a previous sync is still running, a new one won't start, preventing duplicate processes.

---

### 🪟 Windows (using Task Scheduler)

1. **Set up Task Scheduler**:
   - Open **Task Scheduler** and click **Create Basic Task**.
   - Name: `ZK_Biometric_Sync`.
   - Trigger: **Daily** -> set any start time -> click Next.
   - Action: **Start a program** -> Browse and select the `run_sync.bat` file in the tool folder.
   - Click **Finish**.

2. **Configure Repeat Interval**:
   - Right-click the new task -> **Properties**.
   - **Triggers** tab -> Select the trigger -> **Edit**.
   - Check **Repeat task every:** and set to `30 minutes`.
   - Set **for a duration of:** to `Indefinitely`.
3. **Ensure Process Safety**:
   - Go to the **Settings** tab.
   - Under "If the task is already running...", select **Do not start a new instance**.

---

## 📷 Camera / NVR Discovery

The tool can also locate IP cameras / NVRs (ZK, Hikvision, Dahua) on the same network — useful for diagnosing whether a CCTV unit is separate from the biometric terminals. It runs **ONVIF WS-Discovery** plus a TCP sweep of camera ports (`554/RTSP`, `8000`, `37777`, `8899/ONVIF`) and prints a ready-to-use `rtsp://` URL for each responder.

```bash
# via the main tool
python3 fetch_attendance_all.py --cameras

# or standalone
python3 scan_network.py --cameras
```

> [!NOTE]
> This is a **separate mode** from biometric discovery — cameras and ZK terminals are scanned independently and never reported as one device.

---

## ❓ Troubleshooting

- **No devices discovered**: Run the standalone discovery probe to diagnose:
  ```bash
  python3 zk_discover.py
  ```
  - **Finds the device** → discovery works; the main tool will use it.
  - **Finds nothing, but PC and device are on different IP ranges** → broadcast may be blocked, or there is no route back from the device's subnet to the PC. Two fixes:
    1. Add the device subnet to `EXTRA_SUBNETS` in `config.env` (works if a route exists).
    2. **Guaranteed fix** — give the PC a second IP in the device's subnet so they share one subnet:
       ```bash
       # Windows (admin):
       netsh interface ipv4 add address "Ethernet" 192.168.1.250 255.255.255.0
       # Linux:
       sudo ip addr add 192.168.1.250/24 dev eth0
       # macOS:
       sudo ifconfig en0 alias 192.168.1.250 255.255.255.0
       ```
- **Connection Timeout**: The device might be busy or the network is unstable. Try running the command again.
- **Multi-Machine Sync**: If running from multiple locations, ensure each machine manages different devices/shifts via `SHIFT_DEVICE_MAP`.
- **Duplicate Processes**: On Linux/macOS, `flock` handles this. On Windows, ensure the Task Scheduler "Do not start a new instance" setting is checked.

---
*Note: This tool is intended for hardware provisioning and discovery.*
