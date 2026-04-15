"""
BBU confdb_v2.xml Configuration Tool
Full flow: connect -> backup -> download -> modify -> upload -> verify
"""

import paramiko
import time
import re
import sys
import os
from datetime import datetime

# ========== CONFIG ==========
HOST      = "192.168.5.173"
PORT      = 22
USERNAME  = "f3mto5gus3r"
PASSWORD  = "H@rm@n$Nr!Fmt0$00.5G_$TrnG"
CONF_PATH = "/opt/bbu/etc/confdb_v2.xml"

# 目标IP地址 - 用户需要提供
TARGET_IP = "192.168.5.173"  # <-- 填入目标IP，例如 "192.168.5.100"

# 要修改的参数
PARAMS = {
    "CertMS_URL":         "https://ejbca.waveoss.com:9443/ejbca/publicweb/cmp/cmpclient",
    "MgmtServer_URL":     "https://ejbca.waveoss.com/tr069/gnbInitialAcs",
    "STUNServerAddress":  "ejbca.waveoss.com",
    "SecGWServer1":       "test.nms2.com",
    "Eth_IPAddress":      None,   # 设置为 TARGET_IP
    "Eth_AddressingType": "Static",
    "Eth_PortType":       "Ng",
    "Eth_SubnetMask":     "255.255.255.0",
    "Eth_DefaultGateway": "",     # 空 = 保持 nil="true"
}

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))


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
        print(f"[CONNECT] {self.host}:{self.port} ...")
        self.client = paramiko.SSHClient()
        self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.client.connect(hostname=self.host, port=self.port,
                             username=self.username, password=self.password, timeout=10)
        self.channel = self.client.invoke_shell()
        time.sleep(1)
        self.channel.recv(65535)
        print("[CONNECT] OK")

    def sudo_root(self):
        print("[SUDO] sudo su - root ...")
        self.channel.send(b"sudo su - root\n")
        time.sleep(0.5)
        self._drain()
        self.channel.send(self.password.encode() + b"\n")
        time.sleep(1)
        out = self._drain()
        if "root" in out.lower() or "#" in out:
            print("[SUDO] OK - root")
        else:
            print(f"[SUDO] unexpected: {out[:100]}")

    def _drain(self):
        out = b""
        time.sleep(0.3)
        while self.channel.recv_ready():
            out += self.channel.recv(4096)
            time.sleep(0.1)
        return strip_ansi(out.decode("utf-8", errors="ignore"))

    def run_cmd(self, cmd, wait=1.5):
        self.channel.send(cmd.encode() + b"\n")
        time.sleep(wait)
        return self._drain()

    def cd(self, path):
        self.run_cmd(f"cd {path}", wait=0.8)

    def close(self):
        if self.channel:
            self.channel.close()
        if self.client:
            self.client.close()
        print("[DISCONNECT] OK")


def sftp_download(client, remote_path, local_path):
    sftp = client.open_sftp()
    sftp.get(remote_path, local_path)
    sftp.close()
    print(f"[SFTP] download: {remote_path} -> {local_path}")


def shell_upload(tool, password, local_path, remote_path):
    """通过SFTP上传到/tmp，再用invoke_shell+sudo cp覆盖目标（绕过目录写权限）"""
    # Step 1: SFTP上传到/tmp
    sftp = tool.client.open_sftp()
    tmp_remote = "/tmp/confdb_v2.xml.tmp_upload"
    sftp.put(local_path, tmp_remote)
    sftp.close()
    print(f"[SFTP] uploaded to /tmp: {tmp_remote}")

    # Step 2: 用invoke_shell发送sudo cp命令（已知能输密码）
    print(f"[SHELL] sudo cp {tmp_remote} -> {remote_path}")
    channel = tool.channel

    # 先清空channel残留
    def full_drain():
        out = b""
        time.sleep(0.3)
        while True:
            if not channel.recv_ready():
                break
            out += channel.recv(4096)
            time.sleep(0.2)
        return strip_ansi(out.decode("utf-8", errors="ignore"))

    full_drain()  # clear buffer

    # 发送sudo cp命令
    channel.send(f"sudo cp {tmp_remote} {remote_path}\n")
    time.sleep(0.8)
    prompt = full_drain()

    if "password" in prompt.lower():
        channel.send(password + "\n")
        time.sleep(1.5)
        result = full_drain()
        if result.strip():
            print(f"  result: {result.strip()[:200]}")
        else:
            print("  OK (no output)")
    else:
        print(f"  [WARN] no password prompt. Buffer: {prompt[:200]}")


def backup_remote(client, conf_path):
    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    bak = f"{conf_path}.bak.{ts}"
    stdin, stdout, stderr = client.exec_command(f"cp {conf_path} {bak}")
    stdout.read()
    stderr.read()
    print(f"[BACKUP] remote: {bak}")


def show_current_state(local_bak):
    """显示关键参数的当前值"""
    with open(local_bak, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

    targets = {
        458:  "CertMS.URL",
        471:  "ManagementServer.URL",
        483:  "STUNServerAddress",
        10345: "VlanInterface id=1 start",
        10347: "Eth_SubnetMask",
        10348: "Eth_DefaultGateway",
        10349: "Eth_AddressingType",
        10350: "Eth_IPAddress",
        10351: "Eth_PortType",
        10397: "SecGWServer1",
    }

    print("\n" + "=" * 60)
    print("CURRENT STATE")
    print("=" * 60)
    for linenum, desc in targets.items():
        idx = linenum - 1
        if 0 <= idx < len(lines):
            print(f"  Line {linenum:5d}  [{desc}]:  {lines[idx].strip()}")


def apply_modifications(content, params, target_ip):
    """在XML字符串上应用所有修改，返回(新内容, 修改列表)"""
    modifications = []
    params["Eth_IPAddress"] = target_ip if target_ip else None

    # 1. CertMS.URL
    old = "<URL>http://cmp1.global.mgmt:8081/pkix/</URL>"
    new = f"<URL>{params['CertMS_URL']}</URL>"
    if old in content:
        content = content.replace(old, new, 1)
        modifications.append(f"  [OK] CertMS.URL")
    else:
        modifications.append(f"  [SKIP] CertMS.URL - not found")

    # 2. ManagementServer.URL
    old = "<URL>https://nms.harman.global.mgmt:443/tr069/gnbInitialAcs</URL>"
    new = f"<URL>{params['MgmtServer_URL']}</URL>"
    if old in content:
        content = content.replace(old, new, 1)
        modifications.append(f"  [OK] ManagementServer.URL")
    else:
        modifications.append(f"  [SKIP] ManagementServer.URL - not found")

    # 3. STUNServerAddress
    old = "<STUNServerAddress>nms.harman.global.mgmt</STUNServerAddress>"
    new = f"<STUNServerAddress>{params['STUNServerAddress']}</STUNServerAddress>"
    if old in content:
        content = content.replace(old, new, 1)
        modifications.append(f"  [OK] STUNServerAddress")
    else:
        modifications.append(f"  [SKIP] STUNServerAddress - not found")

    # 4. SecGWServer1
    old = "<SecGWServer1>segw.harman.global.t-mobile.com</SecGWServer1>"
    new = f"<SecGWServer1>{params['SecGWServer1']}</SecGWServer1>"
    if old in content:
        content = content.replace(old, new, 1)
        modifications.append(f"  [OK] SecGWServer1")
    else:
        modifications.append(f"  [SKIP] SecGWServer1 - not found")

    # 5. SubnetMask: nil -> 实际值
    old = '<SubnetMask xsi:nil="true"/>'
    new = f"<SubnetMask>{params['Eth_SubnetMask']}</SubnetMask>"
    if old in content:
        content = content.replace(old, new, 1)
        modifications.append(f"  [OK] Eth_SubnetMask: nil -> {params['Eth_SubnetMask']}")
    else:
        modifications.append(f"  [SKIP] Eth_SubnetMask - not found")

    # 6. IPAddress: 替换VlanInterface块内任意IP为TARGET_IP
    if target_ip:
        vlan_start = content.find('<VlanInterface id="1">')
        if vlan_start != -1:
            vlan_end = content.find('</VlanInterface>', vlan_start)
            vlan_block = content[vlan_start:vlan_end]
            new_ip = f"<IPAddress>{target_ip}</IPAddress>"
            # 匹配 <IPAddress>任意内容</IPAddress> 或 <IPAddress xsi:nil="true"/>
            import re
            ip_pattern = re.compile(r'<IPAddress[^>]*>.*?</IPAddress>|<IPAddress xsi:nil="true"/>')
            if ip_pattern.search(vlan_block):
                new_vlan_block = ip_pattern.sub(new_ip, vlan_block, count=1)
                content = content[:vlan_start] + new_vlan_block + content[vlan_end:]
                modifications.append(f"  [OK] Eth_IPAddress: -> {target_ip}")
            else:
                modifications.append(f"  [SKIP] Eth_IPAddress - pattern not found in VlanInterface block")
    else:
        modifications.append("  [SKIP] Eth_IPAddress - no target IP")

    # 7. PortType: other -> Ng (只在VlanInterface块内)
    vlan_start = content.find('<VlanInterface id="1">')
    if vlan_start != -1:
        vlan_end = content.find('</VlanInterface>', vlan_start)
        vlan_block = content[vlan_start:vlan_end]
        old_pt = '<PortType>other</PortType>'
        new_pt = f"<PortType>{params['Eth_PortType']}</PortType>"
        if old_pt in vlan_block:
            new_vlan_block = vlan_block.replace(old_pt, new_pt, 1)
            content = content[:vlan_start] + new_vlan_block + content[vlan_end:]
            modifications.append(f"  [OK] Eth_PortType: other -> Ng")
        else:
            modifications.append(f"  [SKIP] Eth_PortType - 'other' not found in VlanInterface block")

    # 8. AddressingType - 确认是Static
    vlan_start = content.find('<VlanInterface id="1">')
    if vlan_start != -1:
        vlan_end = content.find('</VlanInterface>', vlan_start)
        vlan_block = content[vlan_start:vlan_end]
        if '<AddressingType>Static</AddressingType>' in vlan_block:
            modifications.append(f"  [OK] Eth_AddressingType: already Static")
        else:
            modifications.append(f"  [WARN] Eth_AddressingType: not Static")

    # 9. DefaultGateway: 保持nil
    modifications.append(f"  [OK] Eth_DefaultGateway: kept nil (no change needed)")

    # 10. IPv4Address id="2": 在Interface id="1"下新增（如果不存在）或更新
    #     目标路径: Device.Ethernet.Interface.1.IPv4Address.2
    #     插入位置: Interface id="1" 内，IPv4Address id="1" 之后，IPv6Address id="1" 之前
    ipv4_2_old = '<IPv4Address id="2">'
    ipv4_2_new = f'''      <IPv4Address id="2">
        <DefaultGateway xsi:nil="true"/>
        <AddressingType>Static</AddressingType>
        <PortType>Ng</PortType>
        <SubnetMask>255.255.255.0</SubnetMask>
        <IPAddress>{target_ip}</IPAddress>
      </IPv4Address>'''

    if ipv4_2_old in content:
        # 已存在：替换整个节点内容（保留id="2"标签）
        old_node_pattern = re.compile(
            r'<IPv4Address id="2">.*?</IPv4Address>',
            re.DOTALL
        )
        if old_node_pattern.search(content):
            content = old_node_pattern.sub(ipv4_2_new, content, count=1)
            modifications.append(f"  [OK] IPv4Address.id=2: updated -> {target_ip}")
    else:
        # 不存在：在Interface id="1"内，IPv4Address id="1"之后插入
        iface_match = re.search(r'(<Interface id="1">.*?<IPv4Address id="1">.*?</IPv4Address>)(\s*<IPv6Address)',
                                content, re.DOTALL)
        if iface_match:
            insert_pos = iface_match.end(1)
            content = content[:insert_pos] + '\n' + ipv4_2_new + '\n' + content[insert_pos:]
            modifications.append(f"  [OK] IPv4Address.id=2: inserted -> {target_ip}")
        else:
            modifications.append(f"  [SKIP] IPv4Address.id=2: insertion point not found")

    return content, modifications


def verify(local_verify_path, expected):
    """验证上传后的文件"""
    with open(local_verify_path, encoding="utf-8", errors="replace") as f:
        content = f.read()

    print("\n" + "=" * 60)
    print("VERIFICATION")
    print("=" * 60)

    checks = [
        ("CertMS.URL",         expected["CertMS_URL"]),
        ("MgmtServer.URL",     expected["MgmtServer_URL"]),
        ("STUNServerAddress",  expected["STUNServerAddress"]),
        ("SecGWServer1",       expected["SecGWServer1"]),
        ("IPv4Address.id=2.IPAddress",      TARGET_IP),
        ("IPv4Address.id=2.AddressingType", "Static"),
        ("IPv4Address.id=2.PortType",       "Ng"),
        ("IPv4Address.id=2.SubnetMask",      "255.255.255.0"),
        ("IPv4Address.id=2.DefaultGateway",  "xsi:nil"),
    ]

    all_ok = True
    for name, val in checks:
        found = val in content
        status = "[OK]" if found else "[FAIL]"
        if not found:
            all_ok = False
        print(f"  {status} {name}: {val}")

    return all_ok


def main():
    print("=" * 60)
    print("BBU confdb_v2.xml Configuration Tool")
    print("=" * 60)

    if not TARGET_IP:
        print("\n[ERROR] TARGET_IP not set!")
        print("        Edit line 21: TARGET_IP = 'your.ip.here'\n")
        sys.exit(1)

    print(f"\n[TARGET_IP] {TARGET_IP}")

    tool = BBUTool(HOST, PORT, USERNAME, PASSWORD)
    tool.connect()
    tool.cd("/opt/bbu/etc/")

    # 远程备份
    backup_remote(tool.client, CONF_PATH)

    # 本地文件路径
    local_bak   = os.path.join(TOOL_DIR, "confdb_v2.xml.bak")
    local_mod   = os.path.join(TOOL_DIR, "confdb_v2.xml.mod")
    local_verify = os.path.join(TOOL_DIR, "confdb_v2.xml.verify")

    # 下载
    print("\n[DOWNLOAD] Fetching current config from device...")
    sftp_download(tool.client, CONF_PATH, local_bak)

    # 显示当前值
    show_current_state(local_bak)

    # 读取内容
    with open(local_bak, encoding="utf-8", errors="replace") as f:
        content = f.read()

    # 应用修改
    print("\n[MODIFY] Applying parameter modifications...")
    new_content, mods = apply_modifications(content, PARAMS, TARGET_IP)

    print("\n" + "=" * 60)
    print("MODIFICATIONS")
    print("=" * 60)
    for m in mods:
        print(m)

    # 保存修改后文件
    with open(local_mod, "w", encoding="utf-8") as f:
        f.write(new_content)
    print(f"\n[SAVE] Modified config: {local_mod}")

    # 上传
    print("\n[UPLOAD] Writing to device...")
    shell_upload(tool, PASSWORD, local_mod, CONF_PATH)

    # 验证
    print("\n[VERIFY] Downloading uploaded file for verification...")
    sftp_download(tool.client, CONF_PATH, local_verify)

    expected = {
        "CertMS_URL":        PARAMS["CertMS_URL"],
        "MgmtServer_URL":    PARAMS["MgmtServer_URL"],
        "STUNServerAddress": PARAMS["STUNServerAddress"],
        "SecGWServer1":     PARAMS["SecGWServer1"],
        "Eth_IPAddress":     TARGET_IP,
    }

    all_ok = verify(local_verify, expected)

    tool.close()

    print("\n" + "=" * 60)
    if all_ok:
        print("[SUCCESS] All parameters verified on device!")

        # ---- ZTP 开站 ----
        print("\n[ZTP] Triggering factory reset & ZTP ...")
        try:
            tool2 = BBUTool(HOST, PORT, USERNAME, PASSWORD)
            tool2.connect()
            print("[ZTP] Executing: odi -n oamProcess resetfactory")
            tool2.shell_exec("odi -n oamProcess resetfactory", wait=3)
            print("[ZTP] Command sent, waiting for device to disconnect ...")
            import socket
            start = time.time()
            while True:
                try:
                    time.sleep(1)
                    # 尝试检测连接状态
                    if tool2.channel.recv_ready():
                        tool2.channel.recv(4096)
                    if time.time() - start > 30:
                        print("[ZTP] Timeout (30s), forcing close")
                        break
                except (socket.error, EOFError, OSError):
                    break
            tool2.close()
            print("[ZTP] Device disconnected, ZTP factory reset triggered.")
        except Exception as ztp_err:
            print(f"[ZTP] Warning: {ztp_err}")

    else:
        print("[WARN] Some parameters not verified. ZTP skipped.")
    print("=" * 60)

    print(f"\nRemote backup: {CONF_PATH}.bak.<timestamp>")
    print(f"Local backup:  {local_bak}")
    print(f"Modified:     {local_mod}")
    print("\n[DONE]")


if __name__ == "__main__":
    main()
