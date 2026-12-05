#!/usr/bin/env python3
"""winbox — 일회용 Windows 샌드박스를 SSH 너머에서 쓰는 MCP 서버 (stdlib only, Python 3.9+).

Windows 호스트에서 실행된다. MCP 클라이언트는 보통 이렇게 붙는다:
    ssh -T user@host py -3 C:\\Users\\user\\winbox-mcp\\winbox.py

호스트↔샌드박스 통신은 공유 폴더 우편함(mail\\req → mail\\res) 하나뿐이라
네트워크를 끈 샌드박스(network=off)에서도 똑같이 동작한다.
WINBOX_LOCAL=1 이면 샌드박스 대신 호스트에서 에이전트를 직접 띄운다(배선 시험용).
"""
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from xml.sax.saxutils import escape

VERSION = "0.2.2"
HERE = Path(__file__).resolve().parent
GUEST_TOOLS = HERE / "guest"
RUNS = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "winbox" / "runs"
TASK = "winbox-launch"
LOCK = RUNS.parent / "lock.json"  # 호스트 전역: 샌드박스는 한 대뿐이라 SSH 접속(=winbox 프로세스)끼리 줄을 선다


class BoxError(Exception):
    pass


def wsb_xml(tools, mail, inbox, network="on", memory_mb=4096):
    """Windows Sandbox 설정(.wsb). 클립보드·마이크·카메라·프린터 차단이 기본."""
    def mf(host, guest, ro):
        return ("<MappedFolder><HostFolder>%s</HostFolder><SandboxFolder>%s</SandboxFolder>"
                "<ReadOnly>%s</ReadOnly></MappedFolder>" % (escape(str(host)), guest, "true" if ro else "false"))
    return (
        "<Configuration>"
        "<Networking>%s</Networking>" % ("Disable" if network == "off" else "Default")
        + "<MemoryInMB>%d</MemoryInMB>" % int(memory_mb)
        + "<ClipboardRedirection>Disable</ClipboardRedirection><AudioInput>Disable</AudioInput>"
        "<VideoInput>Disable</VideoInput><PrinterRedirection>Disable</PrinterRedirection>"
        "<MappedFolders>"
        + mf(tools, r"C:\winbox\tools", True) + mf(mail, r"C:\winbox\mail", False) + mf(inbox, r"C:\winbox\in", True)
        + "</MappedFolders>"
        "<LogonCommand><Command>powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden "
        r"-File C:\winbox\tools\agent.ps1</Command></LogonCommand>"
        "</Configuration>"
    )


def diff(a, b):
    """스냅샷 두 개(섹션 → {키: 값})를 섹션별 added/removed/changed로 비교."""
    out = {}
    for sec in sorted(set(a) | set(b)):
        x, y = a.get(sec) or {}, b.get(sec) or {}
        out[sec] = {
            "added": sorted(k for k in y if k not in x),
            "removed": sorted(k for k in x if k not in y),
            "changed": sorted(k for k in y if k in x and x[k] != y[k]),
        }
    return out


def diff_summary(d, cap=40):
    lines = []
    for sec, kinds in d.items():
        n = {k: len(v) for k, v in kinds.items()}
        if not any(n.values()):
            continue
        lines.append("[%s] +%d -%d ~%d" % (sec, n["added"], n["removed"], n["changed"]))
        for kind, sign in (("added", "+"), ("removed", "-"), ("changed", "~")):
            for k in kinds[kind][:cap]:
                lines.append("  %s %s" % (sign, k))
            if n[kind] > cap:
                lines.append("  %s … %d개 더" % (sign, n[kind] - cap))
    return "\n".join(lines) or "변화 없음"


def _alive(pid):
    if os.name == "nt":  # os.kill(pid, 0)은 Windows에서 프로세스를 죽인다 → tasklist로 확인
        out = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/NH", "/FO", "CSV"],
                             capture_output=True, text=True, errors="replace").stdout
        return '"%d"' % pid in out
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def holder():
    """잠금을 쥔 살아 있는 winbox 정보, 없으면 None(빈 잠금·주인 죽은 잠금 포함)."""
    try:
        h = json.loads(LOCK.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):  # 방금 만들어져 아직 쓰는 중일 수 있다
        try:
            return {"owner": "?", "pid": -1} if time.time() - LOCK.stat().st_mtime < 10 else None
        except OSError:
            return None
    return h if _alive(int(h.get("pid", -1))) else None


def acquire(owner, wait_s=0):
    """잠금 획득. 주인이 죽은 잠금은 넘겨받고 True(=남은 샌드박스 치워야 함)를 돌려준다."""
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    t0, stale = time.time(), False
    while True:
        try:
            fd = os.open(str(LOCK), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            h = holder()
            if h is None:  # ponytail: 주인 없는 잠금 회수에 아주 짧은 경합 창이 있음, 필요하면 OS 뮤텍스로
                stale = True
                try:
                    LOCK.unlink()
                except OSError:
                    pass
                continue
            if time.time() - t0 >= wait_s:
                raise BoxError("다른 에이전트가 사용 중: %s (pid %s, %s부터). wait_s를 주면 줄을 선다"
                               % (h.get("owner"), h.get("pid"), h.get("since", "?")))
            time.sleep(2)
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"owner": owner, "pid": os.getpid(), "since": time.strftime("%Y-%m-%d %H:%M:%S")}, f, ensure_ascii=False)
        return stale


def release():
    try:
        if json.loads(LOCK.read_text(encoding="utf-8")).get("pid") == os.getpid():
            LOCK.unlink()
    except (OSError, ValueError):
        pass


def _sandbox_running():
    # 창(WindowsSandbox*.exe)만 보면 안 된다: 창을 닫아도 VM(vmmemWindowsSandbox)은 몇 초~수십 초 더 살아 있고,
    # 그 사이 새 샌드박스를 띄우면 "너무 많은 세션이 설정되어 있습니다" 창이 뜨며 부팅이 안 된다(실측).
    out = subprocess.run(["tasklist", "/NH", "/FO", "CSV"], capture_output=True, text=True, errors="replace").stdout
    return any(l.lower().startswith(('"windowssandbox', '"vmmemwindowssandbox')) for l in out.splitlines())


def _sandbox_vms(hcsdiag_list):
    return re.findall(r"^(\S{36})\s*\n\s*VM,\s*Running,.*WindowsSandbox\s*$", hcsdiag_list, re.M)


def _kill_sandbox(wait_s=90):
    subprocess.run(["taskkill", "/F", "/IM", "WindowsSandbox*"], capture_output=True)
    subprocess.run(["schtasks", "/Delete", "/TN", TASK, "/F"], capture_output=True)
    # 창만 죽이면 VM이 계속 산다(실측: 주인 잃은 VM이 몇 분째 3GB 점유). VM은 hcsdiag(관리자)로 직접 끈다.
    # ponytail: 관리자 아닌 SSH면 hcsdiag가 실패 → 아래 대기 후 start가 "이미 떠 있음"으로 알린다
    for vid in _sandbox_vms(subprocess.run(["hcsdiag", "list"], capture_output=True, text=True, errors="replace").stdout):
        subprocess.run(["hcsdiag", "kill", vid], capture_output=True)
    t0 = time.time()
    while _sandbox_running() and time.time() - t0 < wait_s:  # VM이 완전히 내려갈 때까지
        time.sleep(1)


class Box:
    def __init__(self):
        self.run = None
        self.local = bool(os.environ.get("WINBOX_LOCAL"))
        self.owner = os.environ.get("WINBOX_OWNER") or "pid %d" % os.getpid()

    # -- 상태 ---------------------------------------------------------------
    def _need(self):
        if not self.run:
            raise BoxError("실행 중인 샌드박스가 없음 — box_start 먼저")

    def status(self):
        if not self.run:
            h = holder()
            return "꺼짐" + (" — 다른 에이전트 사용 중: %s (pid %s, %s부터)" % (h.get("owner"), h.get("pid"), h.get("since", "?")) if h else "")
        return "실행 중: %s (network=%s, local=%s)" % (self.run, self.network, self.local)

    # -- 기동/종료 -----------------------------------------------------------
    def start(self, network="on", memory_mb=4096, owner=None, wait_s=0, timeout_s=240, _locked=False):
        if self.run:
            raise BoxError("이미 실행 중 (Windows Sandbox는 한 번에 하나): %s" % self.run)
        if network not in ("on", "off"):
            raise BoxError("network는 on|off")
        self.local = bool(os.environ.get("WINBOX_LOCAL"))
        if owner:
            self.owner = owner
        if not _locked:
            if acquire(self.owner, wait_s) and not self.local:
                _kill_sandbox()  # 죽은 winbox가 남긴 샌드박스
        if not self.local and _sandbox_running():
            release()
            raise BoxError("winbox 밖에서 띄운 Windows 샌드박스가 이미 떠 있음 — 그 창을 닫고 다시")
        run = RUNS / time.strftime("%Y%m%d-%H%M%S")
        while run.exists():  # 리셋을 1초 안에 반복해도 폴더가 겹치지 않게
            time.sleep(1)
            run = RUNS / time.strftime("%Y%m%d-%H%M%S")
        self.run, self.network, self.memory_mb = run, network, memory_mb
        try:
            if self.local:  # ponytail: 로컬 모드는 배선 시험용 — 격리 없음, 신뢰하는 명령만
                self.groot = run / "local"
                shutil.copytree(str(GUEST_TOOLS), str(self.groot / "tools"))
                self.mail, self.inbox = self.groot / "mail", self.groot / "in"
            else:
                self.groot = Path(r"C:\winbox")
                self.mail, self.inbox = run / "mail", run / "in"
            for d in (self.mail / "res", self.mail / "out", self.inbox):
                d.mkdir(parents=True, exist_ok=True)
            (self.mail / "req.json").write_text("{}", encoding="utf-8")  # 부팅 전에 있어야 게스트가 내용 변경을 바로 본다
            self.proc = None
            if self.local:
                self.proc = subprocess.Popen(
                    ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                     str(self.groot / "tools" / "agent.ps1"), "-Root", str(self.groot), "-Local"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                wsb = run / "box.wsb"
                wsb.write_text(wsb_xml(GUEST_TOOLS, self.mail, self.inbox, network, memory_mb), encoding="utf-8")
                self._launch_interactive(wsb)
            t0 = time.time()
            while not (self.mail / "ready").exists():
                if time.time() - t0 > timeout_s:
                    raise BoxError("에이전트 준비 신호 없음 (%ds). Windows 샌드박스 기능이 켜져 있고 콘솔에 로그인돼 있는지 확인" % timeout_s)
                time.sleep(1)
        except Exception:
            self.stop(force=True)
            raise
        return "준비 완료 %.0fs: %s" % (time.time() - t0, run)

    @staticmethod
    def _launch_interactive(wsb):
        # SSH 세션엔 데스크톱이 없어 샌드박스 창을 못 띄운다 → 로그인된 콘솔 세션에서 실행되는 작업으로 띄운다.
        exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsSandbox.exe"
        if not exe.exists():
            raise BoxError("WindowsSandbox.exe 없음 — 'Windows 기능 켜기/끄기'에서 Windows 샌드박스를 켜고 재부팅")
        for args in (["/Create", "/TN", TASK, "/TR", "%s %s" % (exe, wsb), "/SC", "ONCE", "/ST", "23:59", "/IT", "/F"],
                     ["/Run", "/TN", TASK]):
            p = subprocess.run(["schtasks"] + args, capture_output=True, text=True, errors="replace")
            if p.returncode:
                raise BoxError("schtasks %s 실패: %s" % (args[0], (p.stderr or p.stdout).strip()))

    def stop(self, force=False, keep_lock=False):
        if not self.run:
            return "이미 꺼짐"
        run = self.run
        try:
            self._send({"op": "stop"})
        except OSError:
            pass
        if self.local:
            p = getattr(self, "proc", None)
            try:
                p and p.wait(15)
            except Exception:
                p.kill()
        else:
            _kill_sandbox()  # 일회용이라 게스트 정상 종료를 기다릴 이유가 없다 — 산출물은 이미 호스트 폴더에 있음
        self.run = None
        if not keep_lock:
            release()
        return "종료. 산출물: %s" % run

    def reset(self, network=None):
        """잠금을 쥔 채 버리고 새로 부팅 — 고치고 다시 깔아 보는 반복용."""
        self._need()
        net, mem = network or self.network, self.memory_mb
        self.stop(keep_lock=True)
        try:
            return self.start(net, mem, _locked=True)
        except Exception:
            release()
            raise

    def trial(self, host_path, command, clean=True, snapshot=True, network=None, timeout_s=600):
        """한 번의 시험: (새 샌드박스) → 스냅샷 pre → 넣기 → 실행 → 스냅샷 post → 비교."""
        log = []
        if not self.run:
            log.append(self.start(network or "on"))
        elif clean:
            log.append(self.reset(network))
        if snapshot:
            log.append(self.snapshot("pre"))
        g = self.copy_in(host_path)
        log.append("넣음: " + g)
        r = self.exec(command.replace("{in}", g), timeout_s)
        log.append("exit=%s timed_out=%s %sms\n--stdout--\n%s\n--stderr--\n%s" % (
            r.get("exit"), r.get("timed_out"), r.get("ms"), (r.get("stdout") or "")[-4000:], (r.get("stderr") or "")[-2000:]))
        if snapshot:
            log.append(self.snapshot("post"))
            log.append(self.diff("pre", "post"))
        return "\n\n".join(log)

    # -- 우편함 --------------------------------------------------------------
    def _send(self, req):
        # 샌드박스 공유폴더는 새 파일 이름을 ~20초 늦게 보여주지만(실측), 이미 있는 파일의 내용 변경은 바로 보인다
        # → 요청은 새 파일이 아니라 req.json 한 개를 덮어써서 보낸다. 게스트는 id가 바뀌면 처리.
        rid = uuid.uuid4().hex[:12]
        (self.mail / "req.json").write_text(json.dumps(dict(req, id=rid), ensure_ascii=False), encoding="utf-8")
        return rid

    def exec(self, command, timeout_s=120):
        self._need()
        rid = self._send({"op": "exec", "command": command, "timeout": int(timeout_s)})
        res = self.mail / "res" / (rid + ".json")
        t0 = time.time()
        while not res.exists():
            if time.time() - t0 > timeout_s + 60:
                raise BoxError("응답 없음 (%ds)" % (timeout_s + 60))
            time.sleep(0.2)
        r = json.loads(res.read_text(encoding="utf-8-sig"))
        res.unlink()
        return r

    def gpath(self, *parts):
        return "\\".join([str(self.groot)] + list(parts))

    # -- 파일 ----------------------------------------------------------------
    def copy_in(self, host_path):
        self._need()
        src = Path(host_path)
        if not src.exists():
            raise BoxError("호스트에 없음: %s" % src)
        dst = self.inbox / src.name
        if dst.is_dir():  # 고친 빌드를 다시 넣을 때 덮어쓰기
            shutil.rmtree(str(dst))
        elif dst.exists():
            dst.unlink()
        (shutil.copytree if src.is_dir() else shutil.copy2)(str(src), str(dst))
        g = self.gpath("in", src.name)
        if not self.local:  # 샌드박스는 새로 넣은 파일을 늦게 본다(실측 ~20초) → 보일 때까지 기다려야 바로 실행해도 안전
            files = [f for f in dst.rglob("*") if f.is_file()] if dst.is_dir() else [dst]
            n, size = len(files), sum(f.stat().st_size for f in files)
            r = self.exec("$p='%s'; $t=Get-Date; do { $f=@(Get-ChildItem -LiteralPath $p -Recurse -File -Force -EA 0); "
                          "if ($f.Count -eq %d -and ($f | Measure Length -Sum).Sum -eq %d) { exit 0 }; Start-Sleep -m 300 } "
                          "while (((Get-Date)-$t).TotalSeconds -lt 90); exit 1" % (g.replace("'", "''"), n, size), 120)
            if r.get("exit"):
                raise BoxError("넣은 파일이 90초 안에 샌드박스에 안 보임: %s" % g)
        return g

    def copy_out(self, guest_path):
        self._need()
        name = guest_path.rstrip("\\").split("\\")[-1]
        r = self.exec("Copy-Item -LiteralPath '%s' -Destination '%s' -Recurse -Force"
                      % (guest_path.replace("'", "''"), self.gpath("mail", "out", name)))
        if r.get("exit"):
            raise BoxError(r.get("stderr") or "복사 실패")
        return str(self.mail / "out" / name)

    def screenshot(self):
        self._need()
        name = "shot-%s.png" % time.strftime("%H%M%S")
        r = self.exec("& '%s' -Out '%s'" % (self.gpath("tools", "screenshot.ps1"), self.gpath("mail", "out", name)), 60)
        f = self.mail / "out" / name
        if not f.exists():
            raise BoxError("캡처 실패: %s" % (r.get("stderr") or r))
        return f

    def snapshot(self, name):
        self._need()
        if not name.replace("-", "").replace("_", "").isalnum():
            raise BoxError("name은 영문·숫자·-_만")
        r = self.exec("& '%s' -Out '%s'" % (self.gpath("tools", "snapshot.ps1"), self.gpath("mail", "out", "snap-%s.json" % name)), 600)
        f = self.mail / "out" / ("snap-%s.json" % name)
        if not f.exists():
            raise BoxError("스냅샷 실패: %s" % (r.get("stderr") or r))
        data = json.loads(f.read_text(encoding="utf-8-sig"))
        return "스냅샷 %s: " % name + ", ".join("%s %d" % (k, len(v or {})) for k, v in data.items())

    def diff(self, before, after):
        self._need()
        load = lambda n: json.loads((self.mail / "out" / ("snap-%s.json" % n)).read_text(encoding="utf-8-sig"))
        d = diff(load(before), load(after))
        f = self.mail / "out" / ("diff-%s-%s.json" % (before, after))
        f.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        return diff_summary(d) + "\n\n전체: %s" % f


# -- MCP (JSON-RPC 2.0, 줄 단위 stdio) ----------------------------------------
def _p(**props):
    return {"type": "object", "properties": props, "required": [k for k, v in props.items() if v.pop("req", False)]}


S = {"type": "string"}
NET = dict(S, enum=["on", "off"])
TOOLS = [
    ("box_start",
     "Boot a fresh, disposable Windows Sandbox VM and take the host-wide sandbox lock; call this first, then box_exec/box_copy_in/"
     "box_snapshot, and box_stop when done (box_trial starts one automatically). Blocks until the in-guest agent is ready "
     "(up to 240 s). Fails if this session already has a sandbox (use box_reset), if another agent holds the lock and wait_s "
     "runs out, or if a sandbox opened outside winbox is running. A lock left by a dead winbox process is taken over and its "
     "leftover sandbox is killed. Returns the boot time and the host run folder.",
     _p(network=dict(NET, default="on", description="'on' = normal networking; 'off' = no network adapter at all (use for running untrusted executables)."),
        memory_mb={"type": "integer", "default": 4096, "minimum": 1, "description": "Sandbox RAM in MB."},
        owner=dict(S, description="Label shown to other agents waiting on the lock (default: WINBOX_OWNER env var or 'pid <n>')."),
        wait_s={"type": "integer", "default": 0, "minimum": 0, "description": "Seconds to wait (polling every 2 s) if another agent holds the sandbox; 0 = fail immediately."})),
    ("box_status",
     "Read-only check of whether this session has a running sandbox (run folder, network mode); if not, reports which other "
     "agent (owner, pid, since) holds the host-wide lock, if any. Use before box_start to see if the sandbox is free.",
     _p()),
    ("box_reset",
     "Discard the current sandbox and boot a clean one while keeping the lock, so no other agent can grab it in between. "
     "Everything inside the old sandbox is lost; its host run folder (outputs, snapshots) is kept. Memory size is reused. "
     "Requires a running sandbox (otherwise use box_start). Use between install attempts; box_trial does this for you when clean=true.",
     _p(network=dict(NET, description="Network mode for the new sandbox: 'on' or 'off'. Default: same as the current sandbox."))),
    ("box_trial",
     "One full install-and-observe iteration in a single call: (start if none is running, or reset if clean=true) -> snapshot 'pre' "
     "-> copy host_path in -> run command -> snapshot 'post' -> diff. Returns exit code, duration, the last 4000 chars of stdout and "
     "2000 of stderr, and the change summary. Overwrites earlier 'pre'/'post' snapshots. Destroys the previous sandbox state when "
     "clean=true. Use box_exec/box_snapshot/box_diff instead for finer control.",
     _p(host_path=dict(S, req=True, description="Absolute path of a file or folder on the Windows host to copy into the sandbox, e.g. C:\\builds\\setup.exe."),
        command=dict(S, req=True, description="PowerShell command to run in the sandbox; '{in}' is replaced with the copied item's guest path, e.g. \"& '{in}' /S\"."),
        clean={"type": "boolean", "default": True, "description": "If a sandbox is already running, reset it to a clean one first (true) or reuse it as-is (false)."},
        snapshot={"type": "boolean", "default": True, "description": "Take 'pre'/'post' snapshots and diff them. Set false to skip (snapshots can take minutes)."},
        network=dict(NET, description="Network mode if a sandbox is booted or reset: 'on' or 'off'. Default: 'on' for a new sandbox, current mode on reset."),
        timeout_s={"type": "integer", "default": 600, "minimum": 1, "description": "Seconds before the command is killed."})),
    ("box_exec",
     "Run a PowerShell command inside the running sandbox and wait for it. Returns JSON with exit, stdout, stderr, timed_out and ms. "
     "Side effects are whatever the command does, confined to the sandbox (it can reach the internet if network='on'). "
     "Requires box_start first. Use box_trial for a full copy-run-diff cycle.",
     _p(command=dict(S, req=True, description="PowerShell script text, e.g. 'Get-ChildItem C:\\winbox\\in'."),
        timeout_s={"type": "integer", "default": 120, "minimum": 1, "description": "Seconds before the command is killed (the call gives up after timeout_s + 60)."})),
    ("box_copy_in",
     "Copy a file or folder from the Windows host into the sandbox at C:\\winbox\\in\\<name> (read-only inside the sandbox) and wait "
     "up to 90 s until the guest can see it. Overwrites a previously copied item with the same name. Returns the guest path to "
     "pass to box_exec. Requires a running sandbox.",
     _p(host_path=dict(S, req=True, description="Absolute path of an existing file or folder on the Windows host, e.g. C:\\builds\\app.msi."))),
    ("box_copy_out",
     "Copy a file or folder from inside the sandbox to the host run folder (<run>\\mail\\out\\<name>), overwriting an existing item of "
     "the same name. Returns the host path. Use before box_stop/box_reset to keep results. Requires a running sandbox.",
     _p(guest_path=dict(S, req=True, description="Absolute Windows path inside the sandbox, e.g. C:\\Users\\WDAGUtilityAccount\\AppData\\Local\\app\\log.txt."))),
    ("box_screenshot",
     "Capture the sandbox desktop and return it as a PNG image plus the host path where it was saved (<run>\\mail\\out\\shot-HHMMSS.png). "
     "Does not change sandbox state. Use to check installer dialogs or GUI state. Requires a running sandbox.",
     _p()),
    ("box_snapshot",
     "Record the sandbox's system state (files, registry, services, scheduled tasks, autoruns, processes, network connections, DNS cache) "
     "under a name, for later comparison with box_diff. Saved as <run>\\mail\\out\\snap-<name>.json; reusing a name overwrites it. "
     "May take several minutes (limit 600 s). Returns per-section item counts. Requires a running sandbox.",
     _p(name=dict(S, req=True, pattern="^[A-Za-z0-9_-]+$", description="Snapshot label: letters, digits, '-' and '_' only, e.g. 'before-install'."))),
    ("box_diff",
     "Compare two snapshots taken with box_snapshot in this sandbox run and list what was added, removed or changed in each section "
     "(up to 40 items per kind shown). Does not touch the sandbox; writes the full diff to <run>\\mail\\out\\diff-<before>-<after>.json "
     "on the host and returns its path.",
     _p(before=dict(S, req=True, description="Name of the earlier snapshot, e.g. 'pre'."),
        after=dict(S, req=True, description="Name of the later snapshot, e.g. 'post'."))),
    ("box_stop",
     "Destroy the sandbox (everything inside it is deleted) and release the host-wide lock. Files already copied out, screenshots, "
     "snapshots and diffs stay in the host run folder, whose path is returned. Safe to call again: returns an 'already off' message. "
     "Also happens automatically when the MCP client disconnects.",
     _p()),
]

# name -> (title, readOnly, destructive, idempotent, openWorld)
ANN = {
    "box_start": ("Start sandbox", False, False, False, True),
    "box_status": ("Sandbox status", True, False, True, False),
    "box_reset": ("Reset sandbox", False, True, False, True),
    "box_trial": ("Install trial (copy, run, diff)", False, True, False, True),
    "box_exec": ("Run PowerShell in sandbox", False, True, False, True),
    "box_copy_in": ("Copy file into sandbox", False, False, True, False),
    "box_copy_out": ("Copy file out of sandbox", False, False, True, False),
    "box_screenshot": ("Screenshot sandbox", True, False, True, False),
    "box_snapshot": ("Snapshot sandbox state", False, False, False, False),
    "box_diff": ("Diff two snapshots", True, False, True, False),
    "box_stop": ("Stop sandbox", False, True, True, False),
}

INSTRUCTIONS = (
    "winbox runs on a Windows host with the Windows Sandbox feature enabled and a logged-in console session; clients usually reach it "
    "over SSH (ssh -T user@host py -3 ...\\winbox.py). There is one shared sandbox per host, guarded by a lock across all agents. "
    "Typical flow: box_status -> box_start (network='off' for untrusted binaries) -> box_copy_in / box_exec / box_snapshot / box_diff "
    "(or box_trial for one copy-run-diff iteration, box_reset between attempts) -> box_copy_out anything to keep -> box_stop. "
    "Tool results are mostly in Korean."
)



def call(box, name, a):
    if name == "box_start":
        return box.start(a.get("network", "on"), a.get("memory_mb", 4096), a.get("owner"), a.get("wait_s", 0))
    if name == "box_status":
        return box.status()
    if name == "box_reset":
        return box.reset(a.get("network"))
    if name == "box_trial":
        return box.trial(a["host_path"], a["command"], a.get("clean", True), a.get("snapshot", True),
                         a.get("network"), a.get("timeout_s", 600))
    if name == "box_exec":
        return box.exec(a["command"], a.get("timeout_s", 120))
    if name == "box_copy_in":
        return box.copy_in(a["host_path"])
    if name == "box_copy_out":
        return box.copy_out(a["guest_path"])
    if name == "box_screenshot":
        f = box.screenshot()
        return [{"type": "image", "mimeType": "image/png", "data": base64.b64encode(f.read_bytes()).decode()},
                {"type": "text", "text": str(f)}]
    if name == "box_snapshot":
        return box.snapshot(a["name"])
    if name == "box_diff":
        return box.diff(a["before"], a["after"])
    if name == "box_stop":
        return box.stop()
    raise BoxError("모르는 도구: %s" % name)


def handle(box, msg):
    m, params = msg.get("method"), msg.get("params") or {}
    if m == "initialize":
        return {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}}, "serverInfo": {"name": "winbox", "version": VERSION},
                "instructions": INSTRUCTIONS}
    if m == "ping":
        return {}
    if m == "tools/list":
        keys = ("title", "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
        return {"tools": [{"name": n, "title": ANN[n][0], "description": d, "inputSchema": s,
                           "annotations": dict(zip(keys, ANN[n]))} for n, d, s in TOOLS]}
    if m == "tools/call":
        try:
            out = call(box, params.get("name"), params.get("arguments") or {})
            if isinstance(out, dict):
                out = json.dumps(out, ensure_ascii=False, indent=1)
            content = out if isinstance(out, list) else [{"type": "text", "text": str(out)}]
            return {"content": content, "isError": False}
        except (BoxError, OSError, KeyError, ValueError) as e:
            return {"content": [{"type": "text", "text": "%s: %s" % (type(e).__name__, e)}], "isError": True}
    raise LookupError(m)


def main():
    for s in (sys.stdin, sys.stdout):
        s.reconfigure(encoding="utf-8")
    box = Box()
    try:
        while True:
            line = sys.stdin.readline()
            if not line:
                break
            if not line.strip():
                continue
            msg = json.loads(line)
            if "id" not in msg:
                continue  # notification
            try:
                resp = {"jsonrpc": "2.0", "id": msg["id"], "result": handle(box, msg)}
            except LookupError as e:
                resp = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "method not found: %s" % e}}
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    finally:
        if box.run:  # 클라이언트가 끊기면 샌드박스도 치운다
            box.stop(force=True)


if __name__ == "__main__":
    main()
