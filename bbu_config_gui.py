#!/usr/bin/env python3
"""
BBU confdb_v2.xml Configuration Tool - GUI
Tkinter-based graphical interface
"""

import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox, filedialog
import threading
import re
import os
import sys
import paramiko
import time
from datetime import datetime

# ============================================================
# CONFIG (can be overridden in GUI)
# ============================================================
HOST      = "192.168.5.173"
PORT      = 22
USERNAME  = "f3mto5gus3r"
PASSWORD  = "H@rm@n$Nr!Fmt0$00.5G_$TrnG"
CONF_PATH = "/opt/bbu/etc/confdb_v2.xml"
TOOL_DIR  = os.path.dirname(os.path.abspath(__file__))

# Fixed params (these are set by the tool, not user configurable)
FIXED_PARAMS = {
    "CertMS_URL":         "https://ejbca.waveoss.com:9443/ejbca/publicweb/cmp/cmpclient",
    "MgmtServer_URL":     "https://ejbca.waveoss.com/tr069/gnbInitialAcs",
    "STUNServerAddress":  "ejbca.waveoss.com",
    "SecGWServer1":       "test.nms2.com",
}

# Default values for Ethernet IPv4Address.2
DEFAULT_PARAMS = {
    "AddressingType": "Static",
    "PortType":       "Ng",
    "SubnetMask":     "255.255.255.0",
    "DefaultGateway": "xsi:nil",
}


# ============================================================
# SSH / SFTP Logic
# ============================================================

def strip_ansi(text):
    return re.sub(r'\x1b\[[0-9;]*m', '', text)


class BBUTool:
    def __init__(self, host, port, username, password):
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.client = None
        self.channel = None

    def connect(self):
        self.client = paramiko.SSHClient()
        self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.client.connect(
            hostname=self.host, port=self.port,
            username=self.username, password=self.password, timeout=10
        )
        self.channel = self.client.invoke_shell()
        time.sleep(1)
        self.channel.recv(65535)

    def _drain(self):
        out = b""
        time.sleep(0.3)
        while self.channel.recv_ready():
            out += self.channel.recv(4096)
            time.sleep(0.1)
        return strip_ansi(out.decode("utf-8", errors="ignore"))

    def shell_exec(self, cmd, wait=1.5):
        self.channel.send(cmd.encode() + b"\n")
        time.sleep(wait)
        return self._drain()

    def sudo_cp(self, src, dst):
        """Use invoke_shell to run sudo cp"""
        channel = self.channel
        # drain first
        self._drain()
        channel.send(f"sudo cp {src} {dst}\n")
        time.sleep(0.8)
        out = self._drain()
        if "password" in out.lower():
            channel.send(self.password + "\n")
            time.sleep(1.5)
            return self._drain()
        return out

    def close(self):
        if self.channel:
            self.channel.close()
        if self.client:
            self.client.close()


def sftp_download(client, remote, local):
    sftp = client.open_sftp()
    sftp.get(remote, local)
    sftp.close()


def sftp_upload_tmp(client, local, remote_tmp):
    sftp = client.open_sftp()
    sftp.put(local, remote_tmp)
    sftp.close()


# ============================================================
# XML Modification
# ============================================================

def modify_xml(content, target_ip):
    modifications = []

    # 1. CertMS.URL
    old = "<URL>http://cmp1.global.mgmt:8081/pkix/</URL>"
    new = f"<URL>{FIXED_PARAMS['CertMS_URL']}</URL>"
    if old in content:
        content = content.replace(old, new, 1)
        modifications.append("[OK] CertMS.URL")
    else:
        modifications.append("[SKIP] CertMS.URL (already updated or not found)")

    # 2. ManagementServer.URL
    old = "<URL>https://nms.harman.global.mgmt:443/tr069/gnbInitialAcs</URL>"
    new = f"<URL>{FIXED_PARAMS['MgmtServer_URL']}</URL>"
    if old in content:
        content = content.replace(old, new, 1)
        modifications.append("[OK] ManagementServer.URL")
    else:
        modifications.append("[SKIP] ManagementServer.URL (already updated or not found)")

    # 3. STUNServerAddress
    old = "<STUNServerAddress>nms.harman.global.mgmt</STUNServerAddress>"
    new = f"<STUNServerAddress>{FIXED_PARAMS['STUNServerAddress']}</STUNServerAddress>"
    if old in content:
        content = content.replace(old, new, 1)
        modifications.append("[OK] STUNServerAddress")
    else:
        modifications.append("[SKIP] STUNServerAddress (already updated or not found)")

    # 4. SecGWServer1
    old = "<SecGWServer1>segw.harman.global.t-mobile.com</SecGWServer1>"
    new = f"<SecGWServer1>{FIXED_PARAMS['SecGWServer1']}</SecGWServer1>"
    if old in content:
        content = content.replace(old, new, 1)
        modifications.append("[OK] SecGWServer1")
    else:
        modifications.append("[SKIP] SecGWServer1 (already updated or not found)")

    # 5. IPv4Address id="2": insert or update in Interface id="1"
    ipv4_2_block = f'''      <IPv4Address id="2">
        <DefaultGateway xsi:nil="true"/>
        <AddressingType>{DEFAULT_PARAMS['AddressingType']}</AddressingType>
        <PortType>{DEFAULT_PARAMS['PortType']}</PortType>
        <SubnetMask>{DEFAULT_PARAMS['SubnetMask']}</SubnetMask>
        <IPAddress>{target_ip}</IPAddress>
      </IPv4Address>'''

    if '<IPv4Address id="2">' in content:
        # Update existing node
        node_pat = re.compile(r'<IPv4Address id="2">.*?</IPv4Address>', re.DOTALL)
        if node_pat.search(content):
            content = node_pat.sub(ipv4_2_block, content, count=1)
            modifications.append(f"[OK] IPv4Address.id=2 updated -> {target_ip}")
    else:
        # Insert after IPv4Address id="1"
        pat = re.compile(
            r'(<Interface id="1">.*?<IPv4Address id="1">.*?</IPv4Address>)(\s*<IPv)',
            re.DOTALL
        )
        m = pat.search(content)
        if m:
            pos = m.end(1)
            content = content[:pos] + '\n' + ipv4_2_block + '\n' + content[pos:]
            modifications.append(f"[OK] IPv4Address.id=2 inserted -> {target_ip}")
        else:
            modifications.append("[SKIP] IPv4Address.id=2 insertion point not found")

    return content, modifications


def verify_xml(content, target_ip):
    results = []
    checks = [
        ("CertMS.URL",                    FIXED_PARAMS["CertMS_URL"]),
        ("ManagementServer.URL",          FIXED_PARAMS["MgmtServer_URL"]),
        ("STUNServerAddress",             FIXED_PARAMS["STUNServerAddress"]),
        ("SecGWServer1",                 FIXED_PARAMS["SecGWServer1"]),
        ("IPv4Address.id=2.IPAddress",   target_ip),
        ("IPv4Address.id=2.AddressingType", "Static"),
        ("IPv4Address.id=2.PortType",     "Ng"),
        ("IPv4Address.id=2.SubnetMask",   "255.255.255.0"),
        ("IPv4Address.id=2.DefaultGateway", "xsi:nil"),
    ]
    all_ok = True
    for name, val in checks:
        found = val in content
        results.append((name, val, found))
        if not found:
            all_ok = False
    return results, all_ok


# ============================================================
# Worker thread
# ============================================================

def run_configure(log_func, host, user, password, target_ip, ztp_enabled, done_callback):
    """Run the full configure flow in a background thread"""
    def log(msg):
        log_func(msg + "\n")

    try:
        log(f"[CONNECT] {host}:{PORT} ...")
        tool = BBUTool(host, PORT, user, password)
        tool.connect()
        log("[CONNECT] OK")

        # Backup
        log("[BACKUP] Creating remote backup ...")
        ts = datetime.now().strftime("%Y%m%d%H%M%S")
        bak_path = f"{CONF_PATH}.bak.{ts}"
        stdin, stdout, stderr = tool.client.exec_command(f"cp {CONF_PATH} {bak_path}")
        stdout.read(); stderr.read()
        log(f"[BACKUP] {bak_path}")

        # Download
        log("[DOWNLOAD] Downloading current config ...")
        local_bak = os.path.join(TOOL_DIR, "confdb_v2.xml.bak")
        sftp_download(tool.client, CONF_PATH, local_bak)
        log("[DOWNLOAD] OK")

        with open(local_bak, encoding="utf-8", errors="replace") as f:
            content = f.read()
        log(f"[READ] {len(content)} bytes")

        # Modify
        log("[MODIFY] Applying modifications ...")
        new_content, mods = modify_xml(content, target_ip)
        for m in mods:
            log(f"  {m}")

        # Save mod locally
        local_mod = os.path.join(TOOL_DIR, "confdb_v2.xml.mod")
        with open(local_mod, "w", encoding="utf-8") as f:
            f.write(new_content)
        log(f"[SAVE] Modified file saved")

        # Upload to /tmp first
        log("[UPLOAD] Uploading to device ...")
        tmp_remote = "/tmp/confdb_v2.xml.tmp_upload"
        sftp_upload_tmp(tool.client, local_mod, tmp_remote)
        log("[UPLOAD] OK")

        # Copy to target via sudo
        log("[SUDO] Replacing config file ...")
        result = tool.sudo_cp(tmp_remote, CONF_PATH)
        if result.strip():
            log(f"  sudo cp output: {result.strip()[:100]}")
        else:
            log("[SUDO] OK")

        # Verify
        log("[VERIFY] Downloading uploaded file ...")
        local_verify = os.path.join(TOOL_DIR, "confdb_v2.xml.verify")
        sftp_download(tool.client, CONF_PATH, local_verify)
        with open(local_verify, encoding="utf-8", errors="replace") as f:
            verify_content = f.read()

        results, all_ok = verify_xml(verify_content, target_ip)
        log("\n  === Verification ===")
        for name, val, ok in results:
            status = "[OK]" if ok else "[FAIL]"
            log(f"  {status} {name}: {val}")

        tool.close()

        if all_ok:
            log("\n[SUCCESS] All parameters verified on device!")

            # ZTP 开站
            if ztp_enabled:
                log("\n[ZTP] Executing factory reset & ZTP ...")
                try:
                    # 重新连接以执行ZTP（验证后connection可能已关闭）
                    tool2 = BBUTool(host, PORT, user, password)
                    tool2.connect()
                    log("[ZTP] Sending: odi -n oamProcess resetfactory")
                    tool2.shell_exec("odi -n oamProcess resetfactory", wait=3)
                    log("[ZTP] Command sent, waiting for device to disconnect ...")
                    # 等待设备重启/断开
                    import socket
                    start = time.time()
                    while tool2.channel.getpeername()[1] != 0:
                        try:
                            time.sleep(1)
                            if time.time() - start > 30:
                                log("[ZTP] Timeout waiting for disconnect (30s), forcing close")
                                break
                        except (socket.error, EOFError):
                            break
                    tool2.close()
                    log("[ZTP] Device disconnected (factory reset triggered)")
                    done_callback(True, "All parameters verified! ZTP factory reset triggered successfully.")
                except Exception as ztp_err:
                    log(f"[ZTP] Warning: {ztp_err}")
                    done_callback(True, "All parameters verified! ZTP may have been triggered.")
            else:
                done_callback(True, "All parameters verified!")
        else:
            log("\n[WARN] Some parameters not verified.")
            done_callback(False, "Some parameters not verified - check log")

    except Exception as e:
        log(f"\n[ERROR] {type(e).__name__}: {e}")
        done_callback(False, f"Error: {e}")


# ============================================================
# GUI
# ============================================================

class BBUGui:
    def __init__(self, root):
        self.root = root
        self.root.title("BBU confdb_v2.xml Config Tool")
        self.root.geometry("820x720")
        self.root.resizable(True, True)
        self.root.rowconfigure(3, weight=1)
        self.root.columnconfigure(0, weight=1)

        self._build_ui()
        self._running = False

    def _build_ui(self):
        frm = ttk.Frame(self.root, padding=12)

        # ---- Title ----
        title = ttk.Label(frm, text="BBU confdb_v2.xml Configuration Tool",
                          font=("Segoe UI", 14, "bold"))
        title.grid(row=0, column=0, columnspan=4, pady=(0, 12), sticky="w")

        # ---- Connection Config ----
        conn_frame = ttk.LabelFrame(frm, text=" Connection Config ", padding=10)
        conn_frame.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, 8))
        conn_frame.columnconfigure(1, weight=1)
        conn_frame.columnconfigure(3, weight=1)

        ttk.Label(conn_frame, text="BBU IP:").grid(row=0, column=0, sticky="w", padx=(0, 5))
        self.host_var = tk.StringVar(value=HOST)
        ttk.Entry(conn_frame, textvariable=self.host_var, width=25).grid(row=0, column=1, sticky="ew", padx=(0, 15))

        ttk.Label(conn_frame, text="SSH User:").grid(row=0, column=2, sticky="w", padx=(0, 5))
        self.user_var = tk.StringVar(value=USERNAME)
        ttk.Entry(conn_frame, textvariable=self.user_var, width=20).grid(row=0, column=3, sticky="ew")

        ttk.Label(conn_frame, text="SSH Password:").grid(row=1, column=0, sticky="w", padx=(0, 5), pady=(8, 0))
        self.pass_var = tk.StringVar(value=PASSWORD)
        ttk.Entry(conn_frame, textvariable=self.pass_var, show="*", width=25).grid(row=1, column=1, sticky="ew", padx=(0, 15), pady=(8, 0))

        ttk.Label(conn_frame, text="Target IP:").grid(row=1, column=2, sticky="w", padx=(0, 5), pady=(8, 0))
        self.target_var = tk.StringVar()
        ttk.Entry(conn_frame, textvariable=self.target_var, width=20).grid(row=1, column=3, sticky="ew", pady=(8, 0))

        # ZTP checkbox row
        self.ztp_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            conn_frame, text="ZTP (odi -n oamProcess resetfactory)",
            variable=self.ztp_var
        ).grid(row=2, column=0, columnspan=4, sticky="w", pady=(6, 0))

        # ---- Params Info ----
        info_frame = ttk.LabelFrame(frm, text=" Fixed Parameters (auto-configured) ", padding=10)
        info_frame.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(0, 8))
        info_frame.columnconfigure(1, weight=1)

        params_info = [
            ("CertMS.URL",                    FIXED_PARAMS["CertMS_URL"]),
            ("ManagementServer.URL",          FIXED_PARAMS["MgmtServer_URL"]),
            ("STUNServerAddress",             FIXED_PARAMS["STUNServerAddress"]),
            ("SecGWServer1",                 FIXED_PARAMS["SecGWServer1"]),
            ("IPv4Address.id=2.AddressingType", DEFAULT_PARAMS["AddressingType"]),
            ("IPv4Address.id=2.PortType",       DEFAULT_PARAMS["PortType"]),
            ("IPv4Address.id=2.SubnetMask",      DEFAULT_PARAMS["SubnetMask"]),
            ("IPv4Address.id=2.DefaultGateway",  "(empty/nil)"),
        ]
        for i, (k, v) in enumerate(params_info):
            ttk.Label(info_frame, text=k + ":", font=("Consolas", 9)).grid(
                row=i // 2, column=(i % 2) * 2, sticky="w", padx=(0, 5), pady=2)
            ttk.Label(info_frame, text=v, font=("Consolas", 9),
                      foreground="#0066cc").grid(
                row=i // 2, column=(i % 2) * 2 + 1, sticky="w", pady=2)

        # ---- Log ----
        log_frame = ttk.LabelFrame(frm, text=" Log ", padding=8)
        log_frame.grid(row=3, column=0, columnspan=4, sticky="nsew", pady=(0, 8))
        log_frame.rowconfigure(0, weight=1)
        log_frame.columnconfigure(0, weight=1)

        self.log_text = scrolledtext.ScrolledText(
            log_frame, font=("Consolas", 9), height=15,
            state="disabled", wrap="word", background="#1e1e1e", foreground="#d4d4d4",
            insertbackground="white"
        )
        self.log_text.grid(row=0, column=0, sticky="nsew")
        # Configure tags for colors
        self.log_text.tag_config("ok",    foreground="#4ec9b0")
        self.log_text.tag_config("skip",  foreground="#808080")
        self.log_text.tag_config("error", foreground="#f14c4c")
        self.log_text.tag_config("info",  foreground="#cccccc")
        self.log_text.tag_config("warn",  foreground="#cca700")
        self.log_text.tag_config("title", foreground="#ffffff", font=("Consolas", 9, "bold"))

        # ---- Buttons ----
        btn_frame = ttk.Frame(frm)
        btn_frame.grid(row=4, column=0, columnspan=4, sticky="ew")

        self.btn_connect = ttk.Button(
            btn_frame, text="Test Connection", command=self._test_connection)
        self.btn_connect.pack(side="left", padx=(0, 8))

        self.btn_run = ttk.Button(
            btn_frame, text="Execute", command=self._run, state="disabled")
        self.btn_run.pack(side="left", padx=(0, 8))

        self.btn_clear = ttk.Button(
            btn_frame, text="Clear Log", command=self._clear_log)
        self.btn_clear.pack(side="left", padx=(0, 8))

        self.status_label = ttk.Label(
            btn_frame, text="Ready", foreground="#808080", font=("", 9, "italic"))
        self.status_label.pack(side="right")

        frm.rowconfigure(3, weight=1)
        frm.columnconfigure(0, weight=1)
        frm.columnconfigure(2, weight=1)
        frm.pack(fill="both", expand=True)

    def _append_log(self, text, tag=None):
        self.log_text.configure(state="normal")
        if tag:
            self.log_text.insert("end", text, tag)
        else:
            self.log_text.insert("end", text)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _get_params(self):
        return (
            self.host_var.get().strip(),
            self.user_var.get().strip(),
            self.pass_var.get(),
            self.target_var.get().strip()
        )

    def _set_running(self, running):
        self._running = running
        self.btn_connect.configure(state="disabled" if running else "normal")
        self.btn_run.configure(state="disabled" if running else "normal")
        self.host_var.set(self.host_var.get())  # refresh
        self.status_label.configure(
            text="Running..." if running else "Ready",
            foreground="#cca700" if running else "#808080"
        )

    def _done(self, success, msg):
        self._set_running(False)
        if success:
            self.status_label.configure(text="SUCCESS", foreground="#4ec9b0")
            messagebox.showinfo("Success", msg)
        else:
            self.status_label.configure(text="ERROR", foreground="#f14c4c")
            messagebox.showwarning("Warning", msg)

    def _test_connection(self):
        host, user, password, target = self._get_params()
        if not host or not user or not password:
            messagebox.showwarning("Missing Info", "Please fill in host, user, and password.")
            return

        self._set_running(True)
        self._append_log(f"[TEST] Connecting to {host} ...\n", "info")

        def do_test():
            try:
                tool = BBUTool(host, PORT, user, password)
                tool.connect()
                out = tool.shell_exec("whoami")
                tool.close()
                self.root.after(0, lambda: self._test_done(True, out.strip()))
            except Exception as ex:
                msg = str(ex)
                self.root.after(0, lambda m=msg: self._test_done(False, m))

        threading.Thread(target=do_test, daemon=True).start()

    def _test_done(self, ok, msg):
        self._set_running(False)
        if ok:
            self._append_log(f"[OK] Connected, whoami -> {msg}\n", "ok")
            self.btn_run.configure(state="normal")
            self.status_label.configure(text="Connected", foreground="#4ec9b0")
        else:
            self._append_log(f"[FAIL] {msg}\n", "error")
            self.btn_run.configure(state="disabled")
            self.status_label.configure(text="Connection Failed", foreground="#f14c4c")

    def _run(self):
        host, user, password, target = self._get_params()
        if not all([host, user, password, target]):
            messagebox.showwarning("Missing Info", "All fields are required, especially Target IP.")
            return

        if not re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$", target):
            messagebox.showwarning("Invalid IP", "Target IP format is invalid.")
            return

        self._append_log("=" * 60 + "\n", "title")
        self._append_log(f"[TARGET] {target}\n", "info")
        self._set_running(True)

        def do_run():
            ztp_on = self.ztp_var.get()
            run_configure(
                lambda msg: self.root.after(0, lambda: self._append_log(msg,
                    "ok" if "[OK]" in msg else
                    "skip" if "[SKIP]" in msg else
                    "error" if "[ERROR]" in msg else
                    "warn" if "[WARN]" in msg else
                    "info")),
                host, user, password, target, ztp_on,
                lambda ok, msg: self.root.after(0, lambda: self._done(ok, msg))
            )

        threading.Thread(target=do_run, daemon=True).start()


# ============================================================
# Main
# ============================================================

if __name__ == "__main__":
    root = tk.Tk()
    BBUGui(root)
    root.mainloop()
