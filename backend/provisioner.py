"""
Lab Provisioner Layer (v0.5.0)
- WSLOverlayLinuxProvisioner: 로컬 Windows WSL2 Ubuntu 24.04 + OverlayFS + Linux Namespace 기반 실제 리눅스 샌드박스
- OnPremFirecrackerProvisioner: 온프레미스 리눅스 베어메탈 KVM + Firecracker MicroVM 어댑터
- LocalSimShellProvisioner: 리눅스 커널 미지원 환경을 위한 선언적 규칙 기반 폴백 시뮬레이터
"""
import atexit
import base64
import copy
import subprocess
from typing import Dict, Any, Tuple, List, Optional

from real_scenarios import COMMON_SANDBOX_SHIMS, REAL_SCENARIO_CONFIGS


class BaseProvisioner:
    def allocate(self, session_id: str, scenario: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError

    def execute_command(self, session_state: Dict[str, Any], command: str) -> Tuple[str, Dict[str, Any]]:
        raise NotImplementedError

    def check_live_state(self, session_state: Dict[str, Any], scenario: Dict[str, Any]) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def destroy(self, session_id: str) -> None:
        raise NotImplementedError


class WSLOverlayLinuxProvisioner(BaseProvisioner):
    """
    WSL2 Ubuntu 24.04 LTS 위에 세션별 독립 OverlayFS(Copy-on-Write)와
    UTS/Network Namespace(unshare)를 마운트하여 100% 실제 리눅스 쉘을 제공하는 프로비저너.
    호스트 WSL2 원본 파일시스템(lowerdir=/)은 읽기 전용으로 보호됩니다.
    """

    def __init__(self, distro: str = "Ubuntu"):
        self.distro = distro
        self._keepalive_proc: Optional[subprocess.Popen] = None
        self._ensure_keepalive()
        atexit.register(self.close)

    def _ensure_keepalive(self) -> None:
        """WSL2가 8초 유휴 타이머로 자동 종료되어 OverlayFS 마운트가 풀리는 현상을 방지합니다."""
        if self._keepalive_proc is not None and self._keepalive_proc.poll() is None:
            return
        try:
            self._keepalive_proc = subprocess.Popen(
                ["wsl.exe", "-d", self.distro, "-u", "root", "--", "bash", "-c", "exec sleep infinity"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            self._keepalive_proc = None

    def close(self) -> None:
        if self._keepalive_proc is not None and self._keepalive_proc.poll() is None:
            self._keepalive_proc.terminate()
            self._keepalive_proc = None

    def _run_wsl_root(self, bash_script: str, timeout: int = 12) -> Tuple[int, str]:
        self._ensure_keepalive()
        normalized = bash_script.replace("\r\n", "\n")
        try:
            proc = subprocess.run(
                ["wsl.exe", "-d", self.distro, "-u", "root", "--", "bash", "-s"],
                input=normalized.encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
            )
            out = proc.stdout.decode("utf-8", errors="replace")
            return proc.returncode, out
        except subprocess.TimeoutExpired:
            return 124, "Command timed out (exceeded sandbox execution time limit)."

    @classmethod
    def is_available(cls, distro: str = "Ubuntu") -> bool:
        try:
            proc = subprocess.run(
                ["wsl.exe", "-d", distro, "-u", "root", "--", "bash", "-c", "echo READY"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=8,
            )
            return proc.returncode == 0 and b"READY" in proc.stdout
        except Exception:
            return False

    def allocate(self, session_id: str, scenario: Dict[str, Any]) -> Dict[str, Any]:
        sid = scenario["id"]
        # C-Level 의사결정 시나리오는 리눅스 VM 마운트 불필요
        if scenario.get("mode") == "decision":
            return {
                "provider": "wsl-overlay-linux",
                "is_real_linux": True,
                "os_info": "Executive Decision Simulator",
                "session_id": session_id,
                "scenario_id": sid,
                "cwd": "/root",
                "hostname": "exec-board",
                "metrics": {},
                "command_history": [],
            }

        hostname = (scenario.get("topology") or [{"hostname": "linux-lab"}])[0]["hostname"]
        cfg = REAL_SCENARIO_CONFIGS.get(sid, {})
        setup_body = COMMON_SANDBOX_SHIMS + "\n" + cfg.get("setup_script", "")
        setup_b64 = base64.b64encode(setup_body.replace("\r\n", "\n").encode("utf-8")).decode("ascii")

        init_script = f"""
set -e
SDIR="/var/lib/linux-lab-sessions/{session_id}"
mkdir -p "$SDIR/upper" "$SDIR/work" "$SDIR/merged"
mount -t overlay overlay -o "lowerdir=/,upperdir=$SDIR/upper,workdir=$SDIR/work" "$SDIR/merged"
mount -t proc proc "$SDIR/merged/proc"
mount --bind /dev "$SDIR/merged/dev"
echo "/root" > "$SDIR/merged/.ll_cwd"

echo "{setup_b64}" | base64 -d > "$SDIR/merged/tmp/.ll_setup.sh"
chmod +x "$SDIR/merged/tmp/.ll_setup.sh"
chroot "$SDIR/merged" /usr/bin/env -i PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" HOME="/root" /bin/bash /tmp/.ll_setup.sh </dev/null >/dev/null 2>&1
rm -f "$SDIR/merged/tmp/.ll_setup.sh"

OS_NAME=$(grep -E '^PRETTY_NAME=' "$SDIR/merged/etc/os-release" | cut -d'"' -f2)
KVER=$(uname -sr)
echo "${{OS_NAME}} (${{KVER}})"
"""
        rc, out = self._run_wsl_root(init_script, timeout=15)
        os_info = out.strip().splitlines()[-1] if rc == 0 and out.strip() else "Ubuntu 24.04 LTS (Real Linux Sandbox)"

        return {
            "provider": "wsl-overlay-linux",
            "is_real_linux": True,
            "os_info": os_info,
            "session_id": session_id,
            "scenario_id": sid,
            "_scenario_ref": scenario,
            "hostname": hostname,
            "cwd": "/root",
            "metrics": copy.deepcopy(scenario.get("metrics", {"cpu": 15, "memory": 30, "disk": 40})),
            "command_history": [],
        }

    def execute_command(self, session_state: Dict[str, Any], command: str) -> Tuple[str, Dict[str, Any]]:
        cmd = command.strip()
        if not cmd:
            return "", session_state

        session_state.setdefault("command_history", []).append(cmd)
        session_id = session_state["session_id"]
        sid = session_state["scenario_id"]
        hostname = session_state.get("hostname", "lab")
        cfg = REAL_SCENARIO_CONFIGS.get(sid, {})
        metrics_cmd = cfg.get("metrics_cmd", "echo '15 35 40'")

        cmd_b64 = base64.b64encode(cmd.encode("utf-8")).decode("ascii")
        m_b64 = base64.b64encode(metrics_cmd.replace("\r\n", "\n").encode("utf-8")).decode("ascii")

        exec_wrapper = f"""
SDIR="/var/lib/linux-lab-sessions/{session_id}"
if [[ ! -d "$SDIR/merged/bin" ]]; then
  if [[ -d "$SDIR/upper" && -d "$SDIR/work" ]]; then
    mkdir -p "$SDIR/merged"
    mount -t overlay overlay -o "lowerdir=/,upperdir=$SDIR/upper,workdir=$SDIR/work" "$SDIR/merged"
    mount -t proc proc "$SDIR/merged/proc" 2>/dev/null || true
    mount --bind /dev "$SDIR/merged/dev" 2>/dev/null || true
  else
    echo "__LL_REALLOCATE__"
    exit 0
  fi
fi

echo "{cmd_b64}" | base64 -d > "$SDIR/merged/tmp/.ll_user_cmd.sh"

cat << 'INNER' > "$SDIR/merged/tmp/.ll_cmd.sh"
#!/usr/bin/env bash
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export HOME="/root"
export TERM="xterm-256color"
cd "$(cat /.ll_cwd 2>/dev/null || echo /root)" 2>/dev/null || cd /root
source /tmp/.ll_user_cmd.sh </dev/null 2>&1
pwd > /.ll_cwd
INNER
chmod +x "$SDIR/merged/tmp/.ll_cmd.sh"

OUT=$(timeout 6s unshare --uts --net /bin/bash -c "hostname '{hostname}'; exec chroot '$SDIR/merged' /bin/bash /tmp/.ll_cmd.sh" 2>&1)
RET=$?
if [[ $RET -eq 124 ]]; then
  OUT="${{OUT}}\n[sandbox] Command timed out after 6s (interactive TUI like top/vi requires batch flags e.g. 'top -bn1')."
fi

CWD_NOW=$(cat "$SDIR/merged/.ll_cwd" 2>/dev/null || echo "/root")
M_SCRIPT=$(echo "{m_b64}" | base64 -d)
METRICS_NOW=$(chroot "$SDIR/merged" /usr/bin/env PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" /bin/bash -c "$M_SCRIPT" 2>/dev/null || echo "15 35 40")

printf "%s\n__LL_META__:%s|%s\n" "$OUT" "$CWD_NOW" "$METRICS_NOW"
"""
        _, raw_out = self._run_wsl_root(exec_wrapper, timeout=10)

        if "__LL_REALLOCATE__" in raw_out and "_scenario_ref" in session_state:
            re_state = self.allocate(session_id, session_state["_scenario_ref"])
            session_state.update(re_state)
            _, raw_out = self._run_wsl_root(exec_wrapper, timeout=10)

        if "__LL_META__:" in raw_out:
            cmd_out, meta_part = raw_out.rsplit("__LL_META__:", 1)
            cmd_out = cmd_out.rstrip("\n")
            meta_line = meta_part.strip().splitlines()[0] if meta_part.strip() else "/root|15 35 40"
            if "|" in meta_line:
                new_cwd, m_vals = meta_line.split("|", 1)
                session_state["cwd"] = new_cwd.strip() or "/root"
                parts = m_vals.strip().split()
                if len(parts) >= 3 and all(p.isdigit() for p in parts[:3]):
                    session_state["metrics"] = {
                        "cpu": int(parts[0]),
                        "memory": int(parts[1]),
                        "disk": int(parts[2]),
                    }
            return cmd_out, session_state

        return raw_out.strip(), session_state

    def check_live_state(self, session_state: Dict[str, Any], scenario: Dict[str, Any]) -> List[Dict[str, Any]]:
        session_id = session_state["session_id"]
        sid = scenario["id"]
        cfg = REAL_SCENARIO_CONFIGS.get(sid, {})
        checks = cfg.get("checks", [])
        if not checks:
            return []

        lines = ['SDIR="/var/lib/linux-lab-sessions/' + session_id + '"']
        for idx, chk in enumerate(checks):
            c_b64 = base64.b64encode(chk["cmd"].encode("utf-8")).decode("ascii")
            lines.append(
                f'C_STR=$(echo "{c_b64}" | base64 -d); '
                f'if chroot "$SDIR/merged" /usr/bin/env PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" /bin/bash -c "$C_STR" >/dev/null 2>&1; '
                f'then echo "CHK_{idx}:1"; else echo "CHK_{idx}:0"; fi'
            )
        _, out = self._run_wsl_root("\n".join(lines), timeout=8)
        res_map = {}
        for line in out.splitlines():
            if line.startswith("CHK_") and ":" in line:
                k, v = line.strip().split(":", 1)
                res_map[k] = v == "1"

        return [
            {"check": chk["description"], "passed": res_map.get(f"CHK_{idx}", False)}
            for idx, chk in enumerate(checks)
        ]

    def destroy(self, session_id: str) -> None:
        cleanup = f"""
SDIR="/var/lib/linux-lab-sessions/{session_id}"
if [[ -d "$SDIR" ]]; then
  fuser -km "$SDIR/merged" >/dev/null 2>&1 || true
  umount -l "$SDIR/merged/dev" 2>/dev/null || true
  umount -l "$SDIR/merged/proc" 2>/dev/null || true
  umount -l "$SDIR/merged" 2>/dev/null || true
  rm -rf "$SDIR"
fi
"""
        self._run_wsl_root(cleanup, timeout=8)


class OnPremFirecrackerProvisioner(BaseProvisioner):
    """온프레미스 베어메탈(KVM + Firecracker) 환경용 프로비저너."""

    def __init__(self, launcher_script: str = "/opt/linux-lab/infra/onprem/firecracker-launcher.sh"):
        self.launcher_script = launcher_script

    def allocate(self, session_id: str, scenario: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "provider": "onprem-firecracker",
            "is_real_linux": True,
            "os_info": "Ubuntu 24.04 MicroVM (Firecracker KVM)",
            "session_id": session_id,
            "scenario_id": scenario["id"],
            "hostname": (scenario.get("topology") or [{"hostname": "lab"}])[0]["hostname"],
            "cwd": "/root",
            "state": copy.deepcopy(scenario.get("initial_state", {})),
            "metrics": copy.deepcopy(scenario.get("metrics", {"cpu": 10, "memory": 20, "disk": 30})),
            "command_rules": scenario.get("command_rules", []),
        }

    def execute_command(self, session_state: Dict[str, Any], command: str) -> Tuple[str, Dict[str, Any]]:
        raise NotImplementedError("On-Prem Firecracker execution requires KVM host environment.")

    def check_live_state(self, session_state: Dict[str, Any], scenario: Dict[str, Any]) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def destroy(self, session_id: str) -> None:
        subprocess.run([self.launcher_script, "destroy", session_id], check=False)


class LocalSimShellProvisioner(BaseProvisioner):
    """WSL2/KVM 미지원 환경을 위한 선언적 command_rules 폴백 시뮬레이터."""

    def allocate(self, session_id: str, scenario: Dict[str, Any]) -> Dict[str, Any]:
        hostname = (scenario.get("topology") or [{"hostname": "lab"}])[0]["hostname"]
        return {
            "provider": "local-sim-shell",
            "is_real_linux": False,
            "os_info": "Declarative Rule Simulator (Fallback Mode)",
            "session_id": session_id,
            "scenario_id": scenario["id"],
            "hostname": hostname,
            "cwd": "/root",
            "state": copy.deepcopy(scenario.get("initial_state", {})),
            "metrics": copy.deepcopy(scenario.get("metrics", {"cpu": 10, "memory": 20, "disk": 30})),
            "command_rules": copy.deepcopy(scenario.get("command_rules", [])),
            "command_history": [],
        }

    @staticmethod
    def _matches_rule(cmd: str, rule: Dict[str, Any], current_state: Dict[str, Any]) -> bool:
        match_all: List[str] = rule.get("match_all", [])
        if match_all and not all(token in cmd for token in match_all):
            return False
        match_any: List[str] = rule.get("match_any", [])
        if match_any and not any(token in cmd for token in match_any):
            return False
        if not match_all and not match_any:
            return False
        for key, expected in rule.get("require_state", {}).items():
            if current_state.get(key) != expected:
                return False
        return True

    def execute_command(self, session_state: Dict[str, Any], command: str) -> Tuple[str, Dict[str, Any]]:
        cmd = command.strip()
        if not cmd:
            return "", session_state
        session_state.setdefault("command_history", []).append(cmd)
        current_state = session_state["state"]
        metrics = session_state["metrics"]
        rules: List[Dict[str, Any]] = session_state.get("command_rules", [])

        if cmd in ("help", "?"):
            sample_tokens = []
            for r in rules:
                sample_tokens.extend(r.get("match_all", [])[:1])
                sample_tokens.extend(r.get("match_any", [])[:1])
            uniq = list(dict.fromkeys(sample_tokens))
            return f"지원 주요 명령어: {', '.join(uniq) if uniq else 'ls, ps, systemctl'}", session_state

        for rule in rules:
            if self._matches_rule(cmd, rule, current_state):
                for k, v in rule.get("set_state", {}).items():
                    current_state[k] = v
                for mk, mv in rule.get("set_metrics", {}).items():
                    metrics[mk] = mv
                return rule.get("output", "OK"), session_state

        return f"bash: executed '{cmd}' (no target state transition)", session_state

    def check_live_state(self, session_state: Dict[str, Any], scenario: Dict[str, Any]) -> List[Dict[str, Any]]:
        st = session_state.get("state", {})
        return [
            {"check": chk["description"], "passed": st.get(chk["key"]) == chk["expected"]}
            for chk in scenario.get("state_checks", [])
        ]

    def destroy(self, session_id: str) -> None:
        return None


def create_default_provisioner() -> BaseProvisioner:
    if WSLOverlayLinuxProvisioner.is_available("Ubuntu"):
        print("[linux-lab] Real Linux Sandbox enabled: WSL2 Ubuntu OverlayFS + Namespace")
        return WSLOverlayLinuxProvisioner("Ubuntu")
    print("[linux-lab] WSL2 Ubuntu unavailable in current context; falling back to LocalSimShellProvisioner")
    return LocalSimShellProvisioner()
