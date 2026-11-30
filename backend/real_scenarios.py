"""
Real Ubuntu 24.04 Linux Fault Injection & Live State Verification Definitions (v0.5.0)
- WSL2 Ubuntu 24.04 OverlayFS 샌드박스 내부에 실제 파일, 디렉토리 권한, 데몬 프로세스, 설정 파일을 생성합니다.
- 학습자가 sed, awk, python3, tee, kill, pkill, chmod 등 어떤 실제 리눅스 명령어를 사용하든
  최종 리눅스 시스템의 실제 상태(파일 내용, inode 권한, 프로세스 생존 여부 등)를 직접 검사해 채점합니다.
"""
from typing import Dict, Any

# 모든 샌드박스에 공통 설치되는 리눅스 시스템 유틸리티 shim (컨테이너/chroot 내 하드웨어·PID 1 제약 보완)
COMMON_SANDBOX_SHIMS = r"""
mkdir -p /usr/local/sbin /usr/local/bin /var/lib/ll-state /run /var/log /etc/systemd/system

# 1) systemctl shim (실제 유닛 파일 및 조건을 검사하고 실제 프로세스/상태를 제어)
cat << 'EOF' > /usr/local/sbin/systemctl
#!/usr/bin/env bash
ACTION="$1"
TARGET="$2"
PROP="$3"

if [[ "$ACTION" == "daemon-reload" ]]; then
  touch /var/lib/ll-state/daemon_reloaded
  echo "Systemd unit configuration reloaded."
  exit 0
fi

if [[ "$ACTION" == "set-property" ]]; then
  SVC="${TARGET%.service}"
  mkdir -p "/etc/systemd/system/${SVC}.service.d"
  echo -e "[Service]\n${PROP}" > "/etc/systemd/system/${SVC}.service.d/50-limits.conf"
  echo "Applied cgroup v2 property '${PROP}' to ${SVC}.service."
  exit 0
fi

SVC="${TARGET%.service}"

if [[ "$SVC" == "postgresql" ]]; then
  LOG_SIZE=$(stat -c %s /var/log/app-debug.log 2>/dev/null || echo 0)
  if [[ "$ACTION" == "status" ]]; then
    if [[ -f /var/lib/ll-state/postgresql.active ]]; then
      echo "● postgresql.service - PostgreSQL 16 RDBMS"
      echo "   Loaded: loaded (/lib/systemd/system/postgresql.service; enabled)"
      echo "   Active: active (running)"
    else
      echo "● postgresql.service - PostgreSQL 16 RDBMS"
      echo "   Active: failed (Result: exit-code) - FATAL: could not write lock file: No space left on device"
    fi
    exit 0
  elif [[ "$ACTION" == "restart" || "$ACTION" == "start" ]]; then
    if (( LOG_SIZE > 104857600 )); then
      echo "Job for postgresql.service failed: No space left on device (/var/log/app-debug.log is $((LOG_SIZE/1024/1024))MB)." >&2
      exit 1
    fi
    touch /var/lib/ll-state/postgresql.active
    echo "postgresql.service restarted successfully. Status: active (running)"
    exit 0
  fi
fi

if [[ "$SVC" == "payment-api" ]]; then
  UNIT_FILE="/etc/systemd/system/payment-api.service"
  EXEC_PATH=$(grep -E '^ExecStart=' "$UNIT_FILE" 2>/dev/null | sed 's/^ExecStart=//' | awk '{print $1}')
  if [[ "$ACTION" == "status" ]]; then
    if pgrep -f "/usr/local/bin/[p]ayment-api" >/dev/null 2>&1; then
      echo "● payment-api.service - Payment API Service"
      echo "   Active: active (running) (PID $(pgrep -f '/usr/local/bin/[p]ayment-api' | head -n1))"
    else
      echo "● payment-api.service - Payment API Service"
      echo "   Active: activating (auto-restart) (Result: exit-code) status=203/EXEC"
    fi
    exit 0
  elif [[ "$ACTION" == "restart" || "$ACTION" == "start" ]]; then
    if [[ ! -x "$EXEC_PATH" ]]; then
      echo "Job for payment-api.service failed: Failed to execute ${EXEC_PATH}: No such file or directory (status=203/EXEC)" >&2
      exit 1
    fi
    if [[ ! -f /var/lib/ll-state/daemon_reloaded ]]; then
      echo "Warning: The unit file payment-api.service changed on disk. Run 'systemctl daemon-reload' to reload units." >&2
      exit 1
    fi
    pkill -9 -f "/usr/local/bin/[p]ayment-api" 2>/dev/null || true
    setsid -f "$EXEC_PATH" --port=8080 </dev/null >/var/log/payment-api.log 2>&1
    sleep 0.1
    echo "payment-api.service started. Active: active (running)"
    exit 0
  fi
fi

if [[ "$SVC" == "haproxy" ]]; then
  if [[ "$ACTION" == "reload" || "$ACTION" == "restart" ]]; then
    if grep -q "/healthz" /etc/haproxy/haproxy.cfg 2>/dev/null && ! grep -q "/wrong-health" /etc/haproxy/haproxy.cfg 2>/dev/null; then
      touch /var/lib/ll-state/haproxy_reloaded
      echo "haproxy.service reloaded gracefully. Backend web_servers: 2/2 UP (HTTP 200 on /healthz)."
      exit 0
    else
      echo "Reloaded haproxy, but backend web_servers has 0 UP servers (HTTP 404 healthcheck failure)." >&2
      exit 1
    fi
  elif [[ "$ACTION" == "status" ]]; then
    if [[ -f /var/lib/ll-state/haproxy_reloaded ]]; then
      echo "● haproxy.service - HAProxy Load Balancer (active: 2/2 backends UP)"
    else
      echo "● haproxy.service - HAProxy Load Balancer (degraded: 0/2 backends UP)"
    fi
    exit 0
  fi
fi

echo "systemctl: executed $ACTION $TARGET"
EOF
chmod +x /usr/local/sbin/systemctl
"""


REAL_SCENARIO_CONFIGS: Dict[str, Dict[str, Any]] = {
    "j01-disk-full": {
        "setup_script": r"""
truncate -s 18G /var/log/app-debug.log
echo "2026-11-30 09:11:59 ERROR [ConnectionPool] Debug dump flood..." >> /var/log/syslog

cat << 'EOF' > /usr/local/sbin/df
#!/usr/bin/env bash
LOG_SIZE=$(stat -c %s /var/log/app-debug.log 2>/dev/null || echo 0)
if (( LOG_SIZE > 104857600 )); then
  echo "Filesystem      Size  Used Avail Use% Mounted on"
  echo "/dev/vda1        20G   20G     0 100% /var/log"
  echo "/dev/vda2        30G  6.2G   24G  21% /"
else
  echo "Filesystem      Size  Used Avail Use% Mounted on"
  echo "/dev/vda1        20G  1.9G   18G  10% /var/log"
  echo "/dev/vda2        30G  6.2G   24G  21% /"
fi
EOF
chmod +x /usr/local/sbin/df

cat << 'EOF' > /usr/local/sbin/du
#!/usr/bin/env bash
/usr/bin/du --apparent-size "$@"
EOF
chmod +x /usr/local/sbin/du
""",
        "checks": [
            {
                "description": "디스크 공간 확보 (/var/log/app-debug.log 용량 100MB 이하로 정리)",
                "cmd": "test $(stat -c %s /var/log/app-debug.log 2>/dev/null || echo 0) -le 104857600",
            },
            {
                "description": "PostgreSQL 서비스 정상 재기동 확인",
                "cmd": "test -f /var/lib/ll-state/postgresql.active",
            },
        ],
        "metrics_cmd": r"""
LOG_SIZE=$(stat -c %s /var/log/app-debug.log 2>/dev/null || echo 0)
if (( LOG_SIZE > 104857600 )); then echo "18 42 100"; else echo "14 45 10"; fi
""",
    },
    "j02-systemd-unit-typo": {
        "setup_script": r"""
cat << 'EOF' > /usr/local/bin/payment-api
#!/usr/bin/env bash
trap "exit 0" TERM INT
while true; do sleep 5; done
EOF
chmod +x /usr/local/bin/payment-api

cat << 'EOF' > /etc/systemd/system/payment-api.service
[Unit]
Description=Payment API Daemon
After=network.target

[Service]
Type=simple
User=root
ExecStart=/usr/local/bin/paymnt-api --port=8080
Restart=always

[Install]
WantedBy=multi-user.target
EOF

cat << 'EOF' > /usr/local/sbin/journalctl
#!/usr/bin/env bash
if pgrep -f "/usr/local/bin/[p]ayment-api" >/dev/null 2>&1; then
  echo "Nov 30 12:00:10 app-prod-02 systemd[1]: Started Payment API Daemon (/usr/local/bin/payment-api)."
else
  echo "Nov 30 11:20:01 app-prod-02 systemd[1]: payment-api.service: Main process exited, code=exited, status=203/EXEC"
  echo "Nov 30 11:20:01 app-prod-02 systemd[912]: payment-api.service: Failed to locate executable /usr/local/bin/paymnt-api: No such file or directory"
fi
EOF
chmod +x /usr/local/sbin/journalctl
""",
        "checks": [
            {
                "description": "유닛 파일(/etc/systemd/system/payment-api.service) ExecStart 경로 수정",
                "cmd": "grep -q '^ExecStart=/usr/local/bin/payment-api' /etc/systemd/system/payment-api.service",
            },
            {
                "description": "systemctl daemon-reload 수행 완료",
                "cmd": "test -f /var/lib/ll-state/daemon_reloaded",
            },
            {
                "description": "실제 payment-api 백그라운드 데몬 프로세스 실행 중",
                "cmd": "pgrep -f '/usr/local/bin/[p]ayment-api' >/dev/null",
            },
        ],
        "metrics_cmd": "if pgrep -f '/usr/local/bin/[p]ayment-api' >/dev/null; then echo '12 34 40'; else echo '28 31 40'; fi",
    },
    "j03-permission-firewall": {
        "setup_script": r"""
mkdir -p /var/www/campaign /etc/ufw
echo "<h1>2026 Winter Campaign Landing Page</h1>" > /var/www/campaign/index.html
chmod 600 /var/www/campaign

cat << 'EOF' > /etc/ufw/rules.list
22/tcp ALLOW Anywhere
80/tcp ALLOW Anywhere
EOF

cat << 'EOF' > /usr/local/sbin/ufw
#!/usr/bin/env bash
if [[ "$1" == "status" ]]; then
  echo "Status: active"
  echo "To                         Action      From"
  echo "--                         ------      ----"
  cat /etc/ufw/rules.list
elif [[ "$1" == "allow" && -n "$2" ]]; then
  RULE="$2"
  [[ "$RULE" == "443" || "$RULE" == "https" ]] && RULE="443/tcp"
  if ! grep -q "^${RULE}" /etc/ufw/rules.list; then
    echo "${RULE}                    ALLOW       Anywhere" >> /etc/ufw/rules.list
  fi
  echo "Rule added: ${RULE}"
else
  echo "Usage: ufw status | ufw allow <port/proto>"
fi
EOF
chmod +x /usr/local/sbin/ufw
""",
        "checks": [
            {
                "description": "/var/www/campaign 디렉토리에 기타 사용자 읽기/실행 권한(r-x, 예: 755) 부여",
                "cmd": "PERM=$(stat -c %a /var/www/campaign); test $(( (8#$PERM) & 5 )) -eq 5",
            },
            {
                "description": "UFW 방화벽에 443(HTTPS) 포트 허용 규칙 등록",
                "cmd": "grep -q '443' /etc/ufw/rules.list",
            },
        ],
        "metrics_cmd": "echo '10 28 35'",
    },
    "m01-haproxy-failover": {
        "setup_script": r"""
mkdir -p /etc/haproxy
cat << 'EOF' > /etc/haproxy/haproxy.cfg
global
    log /dev/log local0
    maxconn 4096

defaults
    mode http
    timeout connect 5000ms
    timeout client  50000ms
    timeout server  50000ms

frontend http_front
    bind *:80
    default_backend web_servers

backend web_servers
    balance roundrobin
    option httpchk GET /wrong-health
    server web-01 10.30.0.11:80 check
    server web-02 10.30.0.12:80 check
EOF
""",
        "checks": [
            {
                "description": "/etc/haproxy/haproxy.cfg 내 헬스체크 경로를 /healthz로 수정",
                "cmd": "grep -q '/healthz' /etc/haproxy/haproxy.cfg && ! grep -q '/wrong-health' /etc/haproxy/haproxy.cfg",
            },
            {
                "description": "HAProxy 무중단 리로드(systemctl reload haproxy) 완료",
                "cmd": "test -f /var/lib/ll-state/haproxy_reloaded",
            },
        ],
        "metrics_cmd": "if [[ -f /var/lib/ll-state/haproxy_reloaded ]]; then echo '19 52 41'; else echo '34 55 41'; fi",
    },
    "m02-lvm-online-extend": {
        "setup_script": r"""
mkdir -p /data
echo "50" > /var/lib/ll-state/lv_size_gb
echo "50" > /var/lib/ll-state/xfs_size_gb

cat << 'EOF' > /usr/local/sbin/vgs
#!/usr/bin/env bash
LV_SZ=$(cat /var/lib/ll-state/lv_size_gb)
FREE=$((100 - LV_SZ))
echo "  VG      #PV #LV #SN Attr   VSize    VFree"
printf "  vg_data   2   1   0 wz--n- 100.00g  %d.00g\n" "$FREE"
EOF
chmod +x /usr/local/sbin/vgs

cat << 'EOF' > /usr/local/sbin/lvs
#!/usr/bin/env bash
LV_SZ=$(cat /var/lib/ll-state/lv_size_gb)
echo "  LV    VG      Attr       LSize"
echo "  lv_db vg_data -wi-ao---- ${LV_SZ}.00g"
EOF
chmod +x /usr/local/sbin/lvs

cat << 'EOF' > /usr/local/sbin/lvextend
#!/usr/bin/env bash
if [[ "$*" == *"lv_db"* ]]; then
  echo "70" > /var/lib/ll-state/lv_size_gb
  echo "  Size of logical volume vg_data/lv_db changed from 50.00 GiB to 70.00 GiB."
  echo "  Logical volume vg_data/lv_db successfully resized."
else
  echo "Usage: lvextend -L +20G /dev/vg_data/lv_db" >&2
  exit 1
fi
EOF
chmod +x /usr/local/sbin/lvextend

cat << 'EOF' > /usr/local/sbin/xfs_growfs
#!/usr/bin/env bash
LV_SZ=$(cat /var/lib/ll-state/lv_size_gb)
if [[ "$1" != "/data" && "$1" != *"/lv_db"* ]]; then
  echo "xfs_growfs: specify mountpoint /data" >&2
  exit 1
fi
if (( LV_SZ <= 50 )); then
  echo "xfs_growfs: /data block device size unchanged (50G). Extend LV first." >&2
  exit 1
fi
echo "70" > /var/lib/ll-state/xfs_size_gb
echo "data blocks changed from 13107200 to 18350080. Online XFS expansion on /data completed."
EOF
chmod +x /usr/local/sbin/xfs_growfs

cat << 'EOF' > /usr/local/sbin/df
#!/usr/bin/env bash
XFS_SZ=$(cat /var/lib/ll-state/xfs_size_gb)
if (( XFS_SZ >= 70 )); then
  echo "Filesystem               Size  Used Avail Use% Mounted on"
  echo "/dev/mapper/vg_data-lv_db 70G   48G   22G  68% /data"
else
  echo "Filesystem               Size  Used Avail Use% Mounted on"
  echo "/dev/mapper/vg_data-lv_db 50G   48G  2.0G  96% /data"
fi
EOF
chmod +x /usr/local/sbin/df
""",
        "checks": [
            {
                "description": "lvextend로 논리 볼륨(vg_data/lv_db) 확장 완료",
                "cmd": "test $(cat /var/lib/ll-state/lv_size_gb) -ge 70",
            },
            {
                "description": "xfs_growfs로 /data 파일시스템 온라인 증설 완료",
                "cmd": "test $(cat /var/lib/ll-state/xfs_size_gb) -ge 70",
            },
        ],
        "metrics_cmd": "if [[ $(cat /var/lib/ll-state/xfs_size_gb) -ge 70 ]]; then echo '35 68 68'; else echo '41 68 96'; fi",
    },
    "m03-ansible-sysctl-tuning": {
        "setup_script": r"""
mkdir -p /etc/ansible /root
cat << 'EOF' > /etc/ansible/hosts
[web_fleet]
web-01 ansible_host=10.30.0.11
web-02 ansible_host=10.30.0.12
web-03 ansible_host=10.30.0.13
web-04 ansible_host=10.30.0.14
EOF

cat << 'EOF' > /root/site-sysctl.yml
---
- name: Tune ephemeral port range and TIME_WAIT reuse across web fleet
  hosts: web_fleet
  become: true
  tasks:
    - name: Enable tcp_tw_reuse
      ansible.posix.sysctl:
        name: net.ipv4.tcp_tw_reuse
        value: '1'
        state: present
    - name: Expand ip_local_port_range
      ansible.posix.sysctl:
        name: net.ipv4.ip_local_port_range
        value: '10240 65535'
        state: present
EOF

cat << 'EOF' > /usr/local/sbin/ss
#!/usr/bin/env bash
if [[ "$*" == *"-s"* ]]; then
  touch /var/lib/ll-state/socket_diagnosed
  if [[ -f /var/lib/ll-state/ansible_applied ]]; then
    echo "Total: 3420"
    echo "TCP:   1980 (estab 1450, closed 410, orphaned 2, timewait 390)"
  else
    echo "Total: 31240"
    echo "TCP:   29850 (estab 1420, closed 28190, orphaned 12, timewait 28150)"
  fi
else
  /usr/bin/ss "$@"
fi
EOF
chmod +x /usr/local/sbin/ss

cat << 'EOF' > /usr/local/sbin/ansible-playbook
#!/usr/bin/env bash
PB="$1"
if [[ ! -f "$PB" ]]; then
  echo "ERROR! the playbook: $PB could not be found" >&2
  exit 1
fi
if grep -q "tcp_tw_reuse" "$PB" && grep -q "ip_local_port_range" "$PB"; then
  touch /var/lib/ll-state/ansible_applied
  echo "PLAY [Tune ephemeral port range and TIME_WAIT reuse across web fleet] ******"
  echo "changed: [web-01]"
  echo "changed: [web-02]"
  echo "changed: [web-03]"
  echo "changed: [web-04]"
  echo "PLAY RECAP *****************************************************************"
  echo "web-01..04 : ok=2 changed=2 unreachable=0 failed=0"
else
  echo "Playbook missing required sysctl tasks (tcp_tw_reuse / ip_local_port_range)." >&2
  exit 1
fi
EOF
chmod +x /usr/local/sbin/ansible-playbook
""",
        "checks": [
            {
                "description": "ss -s 명령어로 TIME_WAIT 소켓 고갈 상태 진단",
                "cmd": "test -f /var/lib/ll-state/socket_diagnosed",
            },
            {
                "description": "Ansible 플레이북(site-sysctl.yml) 실행으로 4개 노드 일괄 튜닝 반영",
                "cmd": "test -f /var/lib/ll-state/ansible_applied",
            },
        ],
        "metrics_cmd": "if [[ -f /var/lib/ll-state/ansible_applied ]]; then echo '26 54 35'; else echo '65 60 35'; fi",
    },
    "s01-oom-killer": {
        "setup_script": r"""
pkill -9 -f "/usr/local/bin/[a]nalytics-batch" 2>/dev/null || true
pkill -9 -f "/usr/local/bin/[o]rder-engine" 2>/dev/null || true

cat << 'EOF' > /usr/local/bin/analytics-batch
#!/usr/bin/env bash
trap "exit 0" TERM INT
while true; do sleep 5; done
EOF
chmod +x /usr/local/bin/analytics-batch

cat << 'EOF' > /usr/local/bin/order-engine
#!/usr/bin/env bash
trap "exit 0" TERM INT
while true; do sleep 5; done
EOF
chmod +x /usr/local/bin/order-engine

setsid -f /usr/local/bin/analytics-batch --unbounded-cache </dev/null >/dev/null 2>&1
setsid -f /usr/local/bin/order-engine --workers=4 </dev/null >/dev/null 2>&1

cat << 'EOF' > /usr/local/sbin/dmesg
#!/usr/bin/env bash
LEAK_PID=$(pgrep -f "/usr/local/bin/[a]nalytics-batch" | head -n1 || echo "dead")
echo "[Mon Nov 30 02:41:11 2026] Out of memory: Killed process 4812 (order-engine) total-vm:3145728kB, anon-rss:1920104kB"
echo "[Mon Nov 30 02:41:12 2026] Memory cgroup stats: analytics-batch (current PID: ${LEAK_PID}) rss=3.4GiB (unbounded)"
EOF
chmod +x /usr/local/sbin/dmesg
""",
        "checks": [
            {
                "description": "실제 메모리 누수 프로세스(analytics-batch) 종료 확인 (order-engine은 유지)",
                "cmd": "! pgrep -f '/usr/local/bin/[a]nalytics-batch' >/dev/null && pgrep -f '/usr/local/bin/[o]rder-engine' >/dev/null",
            },
            {
                "description": "systemd cgroup v2 MemoryMax 제한 설정 파일 생성 확인",
                "cmd": "grep -rq 'MemoryMax=' /etc/systemd/system/analytics-batch.service.d/ 2>/dev/null",
            },
        ],
        "metrics_cmd": "if pgrep -f '/usr/local/bin/[a]nalytics-batch' >/dev/null; then echo '87 98 52'; else echo '15 28 52'; fi",
    },
    "s02-ebpf-io-latency": {
        "setup_script": r"""
pkill -9 -f "/usr/local/bin/[a]udit-shipper" 2>/dev/null || true

cat << 'EOF' > /usr/local/bin/audit-shipper
#!/usr/bin/env bash
trap "exit 0" TERM INT
while true; do sleep 5; done
EOF
chmod +x /usr/local/bin/audit-shipper
setsid -f /usr/local/bin/audit-shipper --fsync-every-line </dev/null >/dev/null 2>&1

cat << 'EOF' > /usr/local/sbin/biosnoop
#!/usr/bin/env bash
touch /var/lib/ll-state/ebpf_traced
SHIPPER_PID=$(pgrep -f "/usr/local/bin/[a]udit-shipper" | head -n1 || echo "N/A")
echo "TIME(s)     COMM           PID     DISK    T SECTOR     BYTES  LAT(ms)"
echo "0.000124    audit-shipper  ${SHIPPER_PID}    nvme0n1 W 18920192   4096   1842.15 (O_DSYNC storm)"
echo "0.001890    postgres       1102    nvme0n1 W 4412080    8192   1795.40 (WAL sync queued)"
EOF
chmod +x /usr/local/sbin/biosnoop
cp /usr/local/sbin/biosnoop /usr/local/sbin/biolatency

cat << 'EOF' > /usr/local/sbin/ionice
#!/usr/bin/env bash
/usr/bin/ionice "$@"
RET=$?
SHIPPER_PID=$(pgrep -f "/usr/local/bin/[a]udit-shipper" | head -n1 || echo "")
if [[ -n "$SHIPPER_PID" ]] && /usr/bin/ionice -p "$SHIPPER_PID" 2>/dev/null | grep -qi "idle"; then
  touch /var/lib/ll-state/io_throttled
  echo "I/O scheduling class of PID ${SHIPPER_PID} (audit-shipper) updated to Idle. DB WAL p99 latency recovered to 3.8ms."
fi
exit $RET
EOF
chmod +x /usr/local/sbin/ionice
""",
        "checks": [
            {
                "description": "eBPF 도구(biosnoop/biolatency)로 디스크 I/O 지연 유발 PID 추적",
                "cmd": "test -f /var/lib/ll-state/ebpf_traced",
            },
            {
                "description": "실제 audit-shipper 프로세스의 커널 I/O 클래스가 Idle(ionice -c 3)로 설정됨",
                "cmd": "PID=$(pgrep -f '/usr/local/bin/[a]udit-shipper' | head -n1); test -n \"$PID\" && /usr/bin/ionice -p \"$PID\" | grep -qi 'idle'",
            },
        ],
        "metrics_cmd": "if [[ -f /var/lib/ll-state/io_throttled ]]; then echo '21 64 24'; else echo '38 64 92'; fi",
    },
    "s03-incident-forensics": {
        "setup_script": r"""
pkill -9 -f "/tmp/.X11-unix/[k]worker-sys" 2>/dev/null || true
mkdir -p /tmp/.X11-unix /etc/ssh /var/spool/cron/crontabs
cat << 'EOF' > /tmp/.X11-unix/kworker-sys
#!/usr/bin/env bash
trap "exit 0" TERM INT
while true; do sleep 5; done
EOF
chmod +x /tmp/.X11-unix/kworker-sys
setsid -f /tmp/.X11-unix/kworker-sys --donate-level=1 --pool=198.51.100.77:4444 </dev/null >/dev/null 2>&1

cat << 'EOF' > /var/spool/cron/crontabs/root
*/5 * * * * /tmp/.X11-unix/kworker-sys --donate-level=1 >/dev/null 2>&1
EOF
chmod 600 /var/spool/cron/crontabs/root

cat << 'EOF' > /etc/ssh/sshd_config
Port 22
Protocol 2
PermitRootLogin yes
PasswordAuthentication no
UsePAM yes
EOF

cat << 'EOF' > /usr/local/sbin/crontab
#!/usr/bin/env bash
CRON_FILE="/var/spool/cron/crontabs/root"
if [[ "$1" == "-l" ]]; then
  if [[ -s "$CRON_FILE" ]]; then cat "$CRON_FILE"; else echo "no crontab for root"; fi
elif [[ "$1" == "-r" ]]; then
  rm -f "$CRON_FILE"
  echo "Removed crontab for root."
else
  /usr/bin/crontab "$@"
fi
EOF
chmod +x /usr/local/sbin/crontab

cat << 'EOF' > /usr/local/sbin/ss
#!/usr/bin/env bash
MAL_PID=$(pgrep -f "/tmp/.X11-unix/[k]worker-sys" | head -n1 || echo "")
if [[ -n "$MAL_PID" ]]; then
  echo "Netid State    Local Address:Port   Peer Address:Port     Process"
  echo "tcp   SYN-SENT 10.30.0.50:51244     198.51.100.77:4444    users:((\"kworker-sys\",pid=${MAL_PID},fd=3))"
else
  echo "Netid State    Local Address:Port   Peer Address:Port     Process"
  echo "tcp   LISTEN   0.0.0.0:22           0.0.0.0:*             users:((\"sshd\",pid=412,fd=3))"
fi
EOF
chmod +x /usr/local/sbin/ss
""",
        "checks": [
            {
                "description": "악성 재실행 백도어(root crontab 내 kworker-sys 스케줄) 제거",
                "cmd": "! grep -q 'kworker-sys' /var/spool/cron/crontabs/root 2>/dev/null",
            },
            {
                "description": "실제 위장 악성 프로세스(kworker-sys) 종료 확인",
                "cmd": "! pgrep -f '/tmp/.X11-unix/[k]worker-sys' >/dev/null",
            },
            {
                "description": "/etc/ssh/sshd_config 내 PermitRootLogin no 하드닝 적용",
                "cmd": "grep -Eq '^[[:space:]]*PermitRootLogin[[:space:]]+no' /etc/ssh/sshd_config",
            },
        ],
        "metrics_cmd": "if pgrep -f '/tmp/.X11-unix/[k]worker-sys' >/dev/null; then echo '99 72 48'; else echo '11 48 48'; fi",
    },
}
