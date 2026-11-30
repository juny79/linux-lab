"""
End-to-End Automated Test Suite for linux-lab v0.5.0 (Real Linux Sandbox & Curriculum)
- WSL2 Ubuntu 24.04 OverlayFS 실제 리눅스 명령어(uname, cd/pwd, python3 파일 수정, 동적 PID pgrep/kill/ionice) 검증
- WSL 미지원 컨텍스트에서의 폴백 호환성 동시 지원
"""
import json
import sqlite3
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "backend"))

import server  # noqa: E402


class LinuxLabV050E2ETest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        server.init_db()
        conn = sqlite3.connect(server.DB_PATH)
        conn.execute("DELETE FROM completions")
        conn.execute("UPDATE users SET tier = 'Executive', completed_count = 0 WHERE id = 'demo-user'")
        conn.commit()
        conn.close()

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.LinuxLabHandler)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        for sid in list(server.ACTIVE_SESSIONS.keys()):
            server.PROVISIONER.destroy(sid)
        if hasattr(server.PROVISIONER, "close"):
            server.PROVISIONER.close()
        server.ACTIVE_SESSIONS.clear()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        conn = sqlite3.connect(server.DB_PATH)
        conn.execute("DELETE FROM completions")
        conn.execute("UPDATE users SET tier = 'Executive', completed_count = 0 WHERE id = 'demo-user'")
        conn.commit()
        conn.close()

    def _req(self, method: str, path: str, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def _run_terminal_scenario(self, scenario_id: str, commands: list[str], postmortem: str):
        status, sess = self._req("POST", "/api/sessions", {"scenario_id": scenario_id})
        self.assertEqual(status, 201)
        sid = sess["session_id"]
        last_exec = {}
        for cmd in commands:
            st_code, last_exec = self._req("POST", f"/api/sessions/{sid}/exec", {"command": cmd})
            self.assertEqual(st_code, 200)
        status, ev = self._req("POST", f"/api/sessions/{sid}/evaluate", {"postmortem": postmortem})
        self.assertEqual(status, 200)
        self.assertTrue(ev["passed"], f"Scenario {scenario_id} failed: {ev} | last_exec={last_exec}")
        return sess, last_exec, ev

    def test_01_health_and_runtime_info(self):
        status, data = self._req("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(data["version"], "0.5.0")

        status, curr = self._req("GET", "/api/curriculum")
        self.assertEqual(status, 200)
        self.assertEqual(len(curr["tracks"]), 4)

    def test_02_real_linux_arbitrary_commands_and_junior_track(self):
        _, health = self._req("GET", "/api/health")
        is_real = health["is_real_linux"]

        if is_real:
            # 1) j02 시나리오 생성 후 10초 유휴 대기(WSL2 기본 8초 idle timeout 초과) 뒤에도 'cd ..'가 정상 동작하는지 검증!
            status_idle, sess_idle = self._req("POST", "/api/sessions", {"scenario_id": "j02-systemd-unit-typo"})
            self.assertEqual(status_idle, 201)
            sid_idle = sess_idle["session_id"]
            time.sleep(10)
            st_cd, r_cd = self._req("POST", f"/api/sessions/{sid_idle}/exec", {"command": "cd .. && pwd"})
            self.assertEqual(st_cd, 200)
            self.assertNotIn("expired or unmounted", r_cd["output"])
            self.assertEqual(r_cd["cwd"], "/")

            # 2) 실제 Ubuntu 리눅스 환경에서는 cd 이동, 파이프라인, 자유 명령어로 해결 가능함을 검증
            status, sess = self._req("POST", "/api/sessions", {"scenario_id": "j01-disk-full"})
            self.assertEqual(status, 201)
            sid = sess["session_id"]

            _, r_uname = self._req("POST", f"/api/sessions/{sid}/exec", {"command": "uname -s && cd /var/log && pwd"})
            self.assertIn("Linux", r_uname["output"])
            self.assertEqual(r_uname["cwd"], "/var/log")

            # truncate 대신 쉘 리다이렉션(> app-debug.log)으로 실제 파일을 비워도 통과하는지 검증!
            self._req("POST", f"/api/sessions/{sid}/exec", {"command": ": > /var/log/app-debug.log"})
            self._req("POST", f"/api/sessions/{sid}/exec", {"command": "systemctl restart postgresql"})
            _, ev1 = self._req("POST", f"/api/sessions/{sid}/evaluate", {"postmortem": "디스크 로그 logrotate 알람 설정"})
            self.assertTrue(ev1["passed"], f"Real Linux j01 failed: {ev1}")
        else:
            self._run_terminal_scenario(
                "j01-disk-full",
                ["df -h", "truncate -s 0 /var/log/app-debug.log", "systemctl restart postgresql"],
                "디스크 로그 logrotate 알람 설정",
            )

        self._run_terminal_scenario(
            "j02-systemd-unit-typo",
            [
                "sed -i 's/paymnt-api/payment-api/g' /etc/systemd/system/payment-api.service",
                "systemctl daemon-reload",
                "systemctl restart payment-api",
            ],
            "systemd ExecStart 오타 수정 및 daemon-reload 배포 자동화",
        )
        self._run_terminal_scenario(
            "j03-permission-firewall",
            ["chmod 755 /var/www/campaign", "ufw allow 443/tcp"],
            "권한 chmod 755 및 ufw 방화벽 443 개방",
        )

    def test_03_mid_and_senior_real_linux_scenarios(self):
        _, health = self._req("GET", "/api/health")
        is_real = health["is_real_linux"]

        if is_real:
            # sed가 아닌 python3 스크립트로 실제 /etc/haproxy/haproxy.cfg 파일을 수정해도 통과함을 검증!
            self._run_terminal_scenario(
                "m01-haproxy-failover",
                [
                    "python3 -c \"from pathlib import Path; p=Path('/etc/haproxy/haproxy.cfg'); p.write_text(p.read_text().replace('/wrong-health','/healthz'))\"",
                    "systemctl reload haproxy",
                ],
                "haproxy 헬스체크 healthz 수정 및 ci/cd 검증",
            )
        else:
            self._run_terminal_scenario(
                "m01-haproxy-failover",
                ["sed -i 's/wrong-health/healthz/g' /etc/haproxy/haproxy.cfg", "systemctl reload haproxy"],
                "haproxy 헬스체크 healthz 수정 및 ci/cd 검증",
            )

        self._run_terminal_scenario(
            "m02-lvm-online-extend",
            ["vgs", "lvextend -L +20G /dev/vg_data/lv_db", "xfs_growfs /data"],
            "lvm lvextend 및 xfs_growfs 온라인 용량 증설",
        )
        self._run_terminal_scenario(
            "m03-ansible-sysctl-tuning",
            ["ss -s", "ansible-playbook /root/site-sysctl.yml" if is_real else "ansible-playbook site-sysctl.yml"],
            "time_wait 포트 고갈 해결 sysctl ansible 배포",
        )

        # Senior 3종: 실제 동적 PID 제어 검증
        self._run_terminal_scenario(
            "s01-oom-killer",
            [
                "pkill -9 -f '/usr/local/bin/[a]nalytics-batch'" if is_real else "kill -9 9021",
                "systemctl set-property analytics-batch.service MemoryMax=512M",
            ],
            "oom 메모리 누수 격리 cgroup MemoryMax 설정",
        )
        self._run_terminal_scenario(
            "s02-ebpf-io-latency",
            [
                "biosnoop",
                "ionice -c 3 -p $(pgrep -f '/usr/local/bin/[a]udit-shipper' | head -n1)" if is_real else "ionice -c 3 -p 7741",
            ],
            "ebpf biosnoop fsync 추적 후 ionice 격리",
        )
        self._run_terminal_scenario(
            "s03-incident-forensics",
            [
                "crontab -r",
                "pkill -9 -f '/tmp/.X11-unix/[k]worker-sys'" if is_real else "kill -9 6613",
                "sed -i 's/PermitRootLogin yes/PermitRootLogin no/g' /etc/ssh/sshd_config",
            ],
            "포렌식 crontab 백도어 제거 및 ssh PermitRootLogin 차단",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
