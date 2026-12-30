#!/usr/bin/env python3
"""linbox — 일회용 리눅스 상자(가상머신)를 맥 한 대에서 쓰는 MCP 서버 (stdlib only, Python 3.9+).

맥에서 바로 실행된다(colima 필요):
    python3 /path/to/winbox-mcp/linbox.py

상자는 colima 프로필 하나(lbXXXXXX)이고, 맥 폴더는 하나도 공유하지 않는다. 모든 왕복은 ssh 표준입출력이다.
명령은 권한 없는 box 계정의 systemd 임시 유닛으로 돌고, 네트워크 차단(nft)은 상자의 관리자만 바꿀 수 있다.
"""
import contextlib
import errno
import fcntl
import ipaddress
import json
import os
import posixpath
import queue
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
from pathlib import Path

from winbox import VERSION, BoxError, _p, diff, diff_summary

HOME = Path(os.environ.get("LINBOX_HOME") or Path.home() / ".linbox").expanduser()
PATHS = os.pathsep.join([os.environ.get("PATH", ""), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
SSH = "/usr/bin/ssh"
CAP = 1024 * 1024               # 표준출력·오류 각각
MAX_OUT = 500 * 1024 * 1024     # box_copy_out 총 크기
MAX_FILES = 100000              # box_copy_out 항목 수 (빈 파일 폭탄)
SECTIONS = ("files", "packages", "services", "schedules", "users", "suid", "processes", "listening", "contacted", "blocked")
# 공인 인터넷이 아닌 IPv4 대역 전부
SPECIAL = ("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24",
           "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24",
           "224.0.0.0/4", "240.0.0.0/4")


# -- 실행기 -------------------------------------------------------------------
def _run(argv, stdin=None, timeout=60, cap=CAP, out=None, env=None):
    """argv 실행 → {rc, out, err, timed_out, truncated}. stdin은 None(닫힘)·bytes·파일.
    cap을 넘는 출력은 버리면서 계속 읽는다. out(파일)을 주면 stdout을 거기 쓰고, cap을 넘는 순간 끊는다."""
    tmp = None
    if isinstance(stdin, bytes):
        tmp = tempfile.TemporaryFile()
        tmp.write(stdin)
        tmp.seek(0)
    bufs, cut, timed = (bytearray(), bytearray()), [], False
    # 새 세션: 우리가 죽어도 지우기는 끝까지 가고, 멈출 땐 자식까지 한꺼번에 멈춘다
    try:
        p = subprocess.Popen(argv, stdin=tmp or stdin or subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=env, start_new_session=True)
    finally:
        if tmp:
            tmp.close()

    def kill():
        if p.returncode is None:
            with contextlib.suppress(OSError):
                os.killpg(p.pid, signal.SIGKILL)

    def drain(pipe, buf, f):
        n, room = 0, cap if out is None else CAP
        for chunk in iter(lambda: pipe.read1(65536), b""):
            n += len(chunk)
            if f is None:
                buf += chunk[:max(0, room - len(buf))]
                if n > room and out is None:
                    cut.append(1)
                continue
            try:
                if n <= cap:
                    f.write(chunk)
                    continue
            except OSError:  # 맥 디스크가 찼다
                pass
            cut.append(1)
            return kill()

    ts = [threading.Thread(target=drain, args=a, daemon=True) for a in ((p.stdout, bufs[0], out), (p.stderr, bufs[1], None))]
    try:
        for t in ts:
            t.start()
        try:
            p.wait(timeout)
        except subprocess.TimeoutExpired:
            timed = True
    finally:
        kill()
        p.wait()
    for t in ts:
        t.join(5)  # colima가 남긴 데몬이 파이프를 쥐고 있을 수 있어 끝없이 기다리지 않는다
    return {"rc": p.returncode, "out": bytes(bufs[0]), "err": bytes(bufs[1]), "timed_out": timed, "truncated": bool(cut)}


def _text(b):
    return b.decode("utf-8", "replace")


# -- colima ------------------------------------------------------------------
def _colima_home():
    return os.path.abspath(os.path.expanduser(os.environ.get("COLIMA_HOME") or "~/.colima"))


def _colima(args, home, timeout=60):
    exe = shutil.which(os.environ.get("LINBOX_COLIMA") or "colima", path=PATHS)
    if not exe:
        raise BoxError("colima를 못 찾음 — `brew install colima`로 설치하거나 LINBOX_COLIMA에 실행 파일 위치를 넣는다")
    path = os.pathsep.join([os.path.dirname(os.path.abspath(exe)), PATHS])  # colima가 limactl을 찾게
    return _run([exe] + args, timeout=timeout, env=dict(os.environ, COLIMA_HOME=home, PATH=path))


def start_args(profile, memory_gb, cpus, disk_gb):
    """공유 폴더 0개, 포트 전달 없음, 맥의 docker·ssh 설정을 안 건드리는 조합(실측). 하나도 빼면 안 된다."""
    return ["start", "--profile", profile, "--runtime", "none", "--cpu", str(cpus), "--memory", str(memory_gb), "--disk", str(disk_gb),
            "--vm-type", "vz", "--mount", "none", "--activate=false", "--ssh-config=false", "--port-forwarder", "none"]


def _profiles(home):
    """colima 프로필 이름들. 알아내지 못하면 None."""
    r = _colima(["list", "--json"], home)
    if r["rc"] or r["timed_out"]:
        return None
    try:
        return {json.loads(line)["name"] for line in _text(r["out"]).splitlines() if line.strip()}
    except (ValueError, KeyError, TypeError):
        return None


def _delete(profile, home):
    """지우고, 정말 없어졌는지 목록으로 확인한다."""
    _colima(["delete", "--profile", profile, "--force", "--data"], home, 120)
    names = _profiles(home)
    return names is not None and profile not in names


# -- 자리 (상자 하나 = boxes/<프로필>.json 하나, 주인이 살아 있는 동안 flock을 쥔다) ----
@contextlib.contextmanager
def _registry():
    d = HOME / "boxes"
    HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
    d.mkdir(exist_ok=True)
    with open(str(d / ".lock"), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield d


def _records(d):
    return sorted(p for p in d.glob("lb*.json") if re.fullmatch(r"lb[0-9a-f]{6}", p.stem))


def _lock(path, flags=0):
    """flock을 얻은 fd. 살아 있는 주인이 있으면 None. pid와 달리 재사용 착각이 없다."""
    fd = os.open(str(path), os.O_RDWR | flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        os.close(fd)
        return None


def _sweep(d):
    """주인이 죽은 상자만 지운다. 기록이 없는 프로필(남의 것)은 이름이 비슷해도 보지 않는다."""
    for rec in _records(d):
        try:
            fd = _lock(rec)
        except FileNotFoundError:  # 방금 주인이 정리했다
            continue
        if fd is None:
            continue
        try:
            try:
                home = json.loads(rec.read_text(encoding="utf-8"))["colima_home"]
            except (OSError, ValueError, KeyError, TypeError):  # 쓰다가 죽은 기록
                home = _colima_home()
            if _delete(rec.stem, home):
                with contextlib.suppress(FileNotFoundError):
                    rec.unlink()
        finally:
            os.close(fd)


def claim():
    """남은 상자를 치우고 자리를 잡는다 → (프로필, 기록 파일, 잠금 fd)."""
    limit = int(os.environ.get("LINBOX_MAX") or 2)
    with _registry() as d:
        _sweep(d)
        n = len(_records(d))
        if n >= limit:
            raise BoxError("리눅스 상자가 이미 %d개 (최대 %d, LINBOX_MAX로 조절) — 다른 에이전트가 box_stop 한 뒤 다시" % (n, limit))
        names = _profiles(_colima_home())
        if names is None:
            raise BoxError("colima 프로필 목록을 못 읽음 — 터미널에서 `colima list`가 되는지 확인")
        while True:
            profile = "lb" + uuid.uuid4().hex[:6]  # 짧게: 소켓 경로 길이 제한
            if profile not in names and not (d / (profile + ".json")).exists():
                break
        rec = d / (profile + ".json")
        fd = _lock(rec, os.O_CREAT | os.O_EXCL)
        rec.write_text(json.dumps({"pid": os.getpid(), "colima_home": _colima_home()}), encoding="utf-8")
        return profile, rec, fd


# -- 네트워크 ------------------------------------------------------------------
def host_ips():
    """맥 자신의 주소 중 SPECIAL에 안 들어가는 것(공인 주소를 직접 쓰는 회사·학교망)."""
    r = _run(["/sbin/ifconfig"])
    if r["rc"]:
        raise BoxError("맥의 네트워크 주소를 못 읽음")
    nets = [ipaddress.ip_network(n) for n in SPECIAL]
    ips = {ipaddress.ip_address(x) for x in re.findall(r"\binet (\d+\.\d+\.\d+\.\d+)", _text(r["out"]))}
    return [str(i) for i in sorted(ips) if not any(i in n for n in nets)]


def nft_rules(network, gateway, extra=()):
    """output 규칙. 관리용 ssh는 상태(ct)와 무관하게 출발 포트 22로 허용한다 — 규칙 전에 맺은 연결도 안 끊기게.
    22·68번에서 내보내는 것은 관리자만 할 수 있어 box가 이 구멍을 못 쓴다."""
    gw = str(ipaddress.IPv4Address(gateway))
    log = 'ct state new limit rate 100/second burst 1000 packets log prefix "%s "'
    rules = ['oifname "lo" accept', "ip daddr %s tcp sport 22 accept" % gw]
    if network == "on":
        rules.append('meta skuid { "root", "box" } ' + log % "linbox-try")
    else:
        rules.append("ip daddr %s udp sport 68 udp dport 67 accept" % gw)  # 주소 임대 갱신
        if network == "internet":
            rules += ['ip daddr %s meta skuid "dnsmasq" %s dport 53 accept' % (gw, p) for p in ("udp", "tcp")]
        rules.append('meta skuid "box" ' + log % "linbox-try")
        if network == "internet":
            rules += ["ip daddr { %s } goto deny" % ", ".join(SPECIAL + tuple(extra)), "meta nfproto ipv4 accept"]
        rules.append("goto deny")
    return ("table inet linbox {\n chain deny {\n  meta skuid \"box\" %s\n  reject\n }\n"
            " chain out {\n  type filter hook output priority 0; policy %s;\n  %s\n }\n}\n"
            % (log % "linbox-block", "accept" if network == "on" else "drop", "\n  ".join(rules)))


@contextlib.contextmanager
def beacon():
    """차단 시험용 표적: 맥 127.0.0.1의 임시 포트. 붙으면 표식을 준다 → (포트, 표식)."""
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        s.listen(8)
        s.settimeout(1)
        token = uuid.uuid4().hex

        def serve():
            while True:
                try:
                    c, _ = s.accept()
                except socket.timeout:
                    continue
                except OSError:  # 닫혔다
                    return
                with contextlib.suppress(OSError), c:
                    c.sendall(token.encode())
        threading.Thread(target=serve, daemon=True).start()
        yield s.getsockname()[1], token
    finally:
        s.close()


# -- 상자 안에서 도는 조각 -----------------------------------------------------------
# 스크립트를 stdin으로 받아 돌린다. 길이·따옴표 문제가 없고, 스크립트 자신의 stdin은 비어 있다.
# (systemd는 인자 속 ${X}와 $$를 바꿔치기하므로 이 줄에 넣지 않는다)
SHELL = '__c=$(cat); exec </dev/null; eval -- "$__c"'

# 관리자(root)로 한 번. 마지막에 home=<접속 계정 홈>과 기본 경로를 찍는다.
SETUP = r"""set -e
if awk '$3 ~ /^(virtiofs|9p|fuse\.sshfs)$/ && $2 != "/mnt/lima-rosetta" {f=1} END {exit !f}' /proc/mounts; then
  echo "맥 폴더가 상자에 붙어 있음" >&2; exit 1
fi
useradd -m -s /bin/bash box
chmod 700 /home/box
h=$(getent passwd "$SUDO_USER" | cut -d: -f6)
test -n "$h"
test "$h" != /
chmod 700 "$h"
if mountpoint -q /mnt/lima-cidata; then umount -l /mnt/lima-cidata; fi
if [ -d /mnt/lima-cidata ]; then chmod 700 /mnt/lima-cidata; fi
systemctl stop '*.timer' apt-daily.service apt-daily-upgrade.service unattended-upgrades.service >/dev/null 2>&1 || true
systemctl mask "user@$(id -u box).service" >/dev/null
systemctl mask --now cron.service >/dev/null 2>&1 || true
systemctl mask --now atd.service >/dev/null 2>&1 || true
echo "home=$h"
ip -4 route show default
"""

APT = r"""set -e
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1
apt-get -q -o DPkg::Lock::Timeout=180 update
apt-get -q -y -o DPkg::Lock::Timeout=180 install -- %s
"""

# box 계정으로: 가려야 할 곳이 보이면 LEAK, 표적에 닿으면 "OPEN 표식", 못 닿으면 CLOSED
PROBE = r"""
import os, socket, sys
for p in %r:
    if os.access(p, os.R_OK) or os.access(p, os.X_OK):
        print("LEAK", p)
        sys.exit()
try:
    s = socket.create_connection((%r, %d), 5)
except OSError:
    print("CLOSED")
else:
    try:
        data = s.recv(64)
    except OSError:
        data = b""
    print("OPEN", data.decode("ascii", "replace"))
"""

# 관리자로: 상태를 {섹션: {키: 값}} JSON으로. OWN은 차단 시험이 남긴 기록(linbox 자신의 흔적)
SNAP = r"""
import collections, grp, hashlib, json, os, pwd, re, stat, subprocess, sys
OWN = %r
login = pwd.getpwnam(os.environ["SUDO_USER"])
SKIP = {"/proc", "/sys", "/run", "/dev", "/snap", "/lost+found", "/mnt/lima-cidata", "/var/log", "/var/cache",
        "/var/lib/systemd", "/var/lib/sudo", "/var/lib/dpkg", "/var/lib/apt", "/var/lib/snapd", "/var/lib/cloud",
        "/var/lib/private", "/var/lib/dhcp", login.pw_dir}
# 부르면 떴다가 저절로 꺼지는 것과 임시 유닛
NOISE = re.compile(r"(linbox-|run-|user@|user-runtime-dir@|systemd-(hostnamed|timedated|localed|userdbd|tmpfiles-|coredump@)"
                   r"|packagekit|fwupd|polkit|udisks2)")

def sh(*a):
    return subprocess.run(a, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          check=True).stdout.decode("utf-8", "replace")

def name(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)

files, suid = {}, {}
for top in ("/", "/dev/shm"):
    for d, dirs, names in os.walk(top):
        dirs[:] = [x for x in dirs if os.path.join(d, x) not in SKIP]
        for x in dirs + names:
            p = os.path.join(d, x)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                files[p + "/"] = "dir"
                continue
            files[p] = "%%d|%%d" %% (st.st_size, st.st_mtime)
            if stat.S_ISREG(st.st_mode) and st.st_mode & 0o6000:
                suid[p] = "%%o %%s:%%d" %% (stat.S_IMODE(st.st_mode), name(st.st_uid), st.st_gid)

packages = dict(l.split("\t", 1) for l in sh("dpkg-query", "-W", "-f", "${binary:Package}\t${Version}\n").splitlines() if "\t" in l)

def units(types):
    out = {}
    for l in sh("systemctl", "list-unit-files", "--type=" + types, "--no-legend", "--no-pager").splitlines():
        f = l.split()
        if len(f) > 1 and not NOISE.match(f[0]):
            out[f[0]] = f[1]
    for l in sh("systemctl", "list-units", "--all", "--type=" + types, "--no-legend", "--no-pager", "--plain").splitlines():
        f = l.split()
        if len(f) > 3 and not NOISE.match(f[0]):
            out[f[0]] = "%%s|%%s/%%s" %% (out.get(f[0], "-"), f[2], f[3])
    return out

services = units("service,socket,path")
schedules = units("timer")
for d in ("/etc", "/etc/cron.d", "/etc/cron.hourly", "/etc/cron.daily", "/etc/cron.weekly", "/etc/cron.monthly",
          "/var/spool/cron/crontabs", "/var/spool/cron/atjobs"):
    for x in sorted(os.listdir(d)) if os.path.isdir(d) else ():
        p = os.path.join(d, x)
        if (d != "/etc" or x in ("crontab", "anacrontab")) and os.path.isfile(p):
            with open(p, "rb") as f:
                b = f.read()
            schedules[p] = hashlib.sha256(b).hexdigest()[:16] + "|" + b[:500].decode("utf-8", "replace")

users = {u.pw_name: "%%d:%%d:%%s:%%s" %% (u.pw_uid, u.pw_gid, u.pw_dir, u.pw_shell) for u in pwd.getpwall()}
users.update(("group:" + g.gr_name, "%%d:%%s" %% (g.gr_gid, ",".join(g.gr_mem))) for g in grp.getgrall())

procs = {}
for x in os.listdir("/proc"):
    if x.isdigit():
        try:
            with open("/proc/%%s/status" %% x, encoding="utf-8", errors="replace") as f:
                s = dict(l.rstrip("\n").split(":\t", 1) for l in f if ":\t" in l)
            with open("/proc/%%s/cmdline" %% x, "rb") as f:
                cmd = f.read()
        except OSError:
            continue
        procs[int(x)] = (int(s["PPid"]), int(s["Uid"].split()[0]), s["Name"], cmd)
mine, pid = set(), os.getpid()  # 이 스크립트를 띄운 줄기(sshd → sudo → python)는 뺀다
while pid in procs and pid not in mine:
    mine.add(pid)
    pid = procs[pid][0]
count = collections.Counter(
    "%%s %%s" %% (name(uid), comm) for pid, (_, uid, comm, cmd) in procs.items()
    if cmd and pid not in mine and uid != login.pw_uid and not cmd.startswith(b"sshd: ")
    and not comm.startswith(("(", "systemd-userwor")))

listening = {}
for l in sh("ss", "-H", "-l", "-n", "-t", "-u", "-p").splitlines():
    f = l.split()
    who = re.search(r'users:\(\("([^"]*)"', l)
    who = who.group(1) if who else ""
    if len(f) > 4 and not (who == "dnsmasq" and not f[4].endswith(":53")):  # 묻는 동안 잠깐 여는 포트
        listening["%%s %%s" %% (f[0], f[4])] = who

contacted, blocked = {}, {}  # 값은 기록된 시도 횟수 — 같은 곳에 다시 접속하면 값이 달라져 비교에 나온다
for l in sh("journalctl", "-k", "-b", "-o", "cat", "--no-pager", "-q").splitlines():
    m = re.search(r"linbox-(try|block) .*?\bDST=(\S+) .*?\bPROTO=(\S+)(?:.*?\bDPT=(\d+))?", l)
    if m:
        kind, dst, proto, port = m.groups()
        dst = "[%%s]" %% dst if ":" in dst else dst
        key = "%%s %%s" %% (proto.lower(), dst) + (":" + port if port else "")
        if key != OWN:
            seen = contacted if kind == "try" else blocked
            seen[key] = seen.get(key, 0) + 1

json.dump({"files": files, "packages": packages, "services": services, "schedules": schedules, "users": users, "suid": suid,
           "processes": {k: str(v) for k, v in count.items()}, "listening": listening,
           "contacted": {k: str(v) for k, v in contacted.items()}, "blocked": {k: str(v) for k, v in blocked.items()}}, sys.stdout)
"""


# -- 묶음 (맥 ↔ 상자 tar) ---------------------------------------------------------
def pack(src, name, f):
    """src를 name으로 f에 tar로 담는다. 밖을 가리키는 링크·특수 파일은 빼고 그 목록을 돌려준다.
    링크는 따라가지 않으므로 폴더 밖 내용이 딸려 갈 수 없다."""
    root, skipped = os.path.realpath(src), []

    def keep(m):
        rel = m.name[len(name):].lstrip("/")
        if m.issym():
            t = os.path.realpath(os.path.join(root, rel))
            if os.path.isabs(m.linkname) or not (t + "/").startswith(root.rstrip("/") + "/"):
                skipped.append("%s: 폴더 밖을 가리키는 링크" % rel)
                return None
        elif not (m.isreg() or m.isdir() or m.islnk()):
            skipped.append("%s: 특수 파일" % rel)
            return None
        m.uid = m.gid = 0
        m.uname = m.gname = ""
        m.mode = m.mode & 0o777 | (0o700 if m.isdir() else 0o600)
        return m

    with tarfile.open(fileobj=f, mode="w", format=tarfile.GNU_FORMAT, encoding="utf-8", errors="surrogateescape") as t:
        t.add(root, arcname=name, filter=keep)
    return skipped


def unpack(f, dest, name, limit=MAX_OUT):
    """상자가 준 tar를 빈 폴더 dest에 푼다. 믿지 않는 자료다: name 아래의 보통 파일·폴더만, 새로 만들기만(O_EXCL),
    링크는 만들지 않으므로 따라갈 링크도 없다. 권한은 0644로 고정. 건너뛴 목록을 돌려준다."""
    skipped, total, count = [], 0, 0
    try:
        with tarfile.open(fileobj=f, mode="r:", encoding="utf-8", errors="surrogateescape") as t:
            for m in t:
                count += 1
                parts = [p for p in m.name.split("/") if p not in ("", ".")]
                why = ("절대경로" if m.name.startswith("/") else ".. 경로" if ".." in parts
                       else "요청하지 않은 경로" if parts[:1] != [name]
                       else "심볼릭 링크" if m.issym() else "하드 링크" if m.islnk()
                       else "특수 파일" if not (m.isreg() or m.isdir()) else None)
                if m.size < 0:
                    raise ValueError("음수 크기")
                if not why:
                    total += m.size
                if total > limit or count > MAX_FILES:
                    raise BoxError("너무 큼 — 한 번에 %dMB·%d개까지. 상자 안에서 줄여서 다시" % (limit // 1024 // 1024, MAX_FILES))
                if not why:
                    target = Path(dest).joinpath(*parts)
                    try:
                        (target if m.isdir() else target.parent).mkdir(parents=True, exist_ok=True)
                        if m.isreg():
                            fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
                            with os.fdopen(fd, "wb") as w:
                                shutil.copyfileobj(t.extractfile(m), w)
                    except OSError as e:
                        if e.errno in (errno.ENOSPC, errno.EDQUOT):
                            raise
                        why = e.strerror or str(e)  # 맥은 대소문자를 안 가려 겹치는 이름이 있을 수 있다
                if why:
                    skipped.append("%s: %s" % (m.name, why))
    except (tarfile.TarError, EOFError, ValueError) as e:
        raise BoxError("상자가 준 묶음이 깨짐: %s" % e)
    return skipped


def _note(skipped):
    if not skipped:
        return ""
    return "\n건너뜀 %d개:\n" % len(skipped) + "\n".join("  " + s for s in skipped[:20]) + ("\n  …" if len(skipped) > 20 else "")


def _snap_name(name):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise BoxError("name은 영문·숫자·-_만")
    return "snap-%s.json" % name


def check(network, memory_gb, cpus, disk_gb, packages):
    if network not in ("internet", "off", "on"):
        raise BoxError("network는 internet|off|on")
    for k, v, low in (("memory_gb", memory_gb, 1), ("cpus", cpus, 1), ("disk_gb", disk_gb, 10)):
        if type(v) is not int or v < low:
            raise BoxError("%s는 %d 이상의 정수" % (k, low))
    if not isinstance(packages, (list, tuple)):
        raise BoxError("packages는 이름 목록")
    for p in packages:  # 끝의 '-'는 apt에서 '지우기'라서 막는다
        if not isinstance(p, str) or not re.fullmatch(r"[a-z0-9][a-z0-9+.-]{0,99}(?<!-)", p):
            raise BoxError("패키지 이름이 아님: %r" % (p,))


class Box:
    def __init__(self):
        self.run = self.profile = self.record = self.slot = None
        self.fenced = False

    # -- 상태 ---------------------------------------------------------------
    def _need(self):
        if not self.run:
            raise BoxError("실행 중인 상자가 없음 — box_start 먼저")

    def status(self):
        if self.run:
            return "실행 중: %s (network=%s, %s)" % (self.run, self.cfg["network"], self.profile)
        n = 0
        for rec in _records(HOME / "boxes"):
            with contextlib.suppress(FileNotFoundError):
                fd = _lock(rec)
                if fd is None:
                    n += 1
                else:
                    os.close(fd)
        return "꺼짐" + (" — 다른 에이전트의 상자 %d개 (최대 %s)" % (n, os.environ.get("LINBOX_MAX") or 2) if n else "")

    # -- 통로 ---------------------------------------------------------------
    def _ssh(self, remote, stdin=None, timeout=60, cap=CAP, out=None):
        host = "colima-" + self.profile
        argv = [SSH, "-F", os.path.join(self.home, "_lima", host, "ssh.config"), "-T"]
        for o in ("BatchMode=yes", "ConnectTimeout=10", "ServerAliveInterval=15", "ServerAliveCountMax=4", "ControlMaster=no",
                  "ControlPath=none", "ForwardAgent=no", "ForwardX11=no", "ClearAllForwardings=yes"):
            argv += ["-o", o]
        return _run(argv + ["lima-" + host, remote], stdin, timeout, cap, out)

    def _admin(self, what, script, timeout=60, argv=("bash", "-c", SHELL), cap=CAP):
        """상자의 관리자로 script(stdin)를 돌리고 stdout을 돌려준다. 실패는 전부 오류."""
        r = self._ssh(shlex.join(("sudo",) + tuple(argv)), script.encode("utf-8"), timeout, cap)
        if r["rc"] or r["timed_out"] or (r["truncated"] and cap != CAP):
            raise BoxError("%s 실패 (%s): %s" % (what, "시간 초과" if r["timed_out"] else "너무 큼" if not r["rc"] else "exit %s" % r["rc"],
                                               _text(r["err"] or r["out"])[-1500:].strip()))
        return _text(r["out"])

    def _unit(self, stdin, timeout_s, root=False, shell=SHELL, cap=CAP, out=None):
        """임시 유닛 하나로 실행한다. 끝나거나 시간이 되면 유닛에 딸린 것을 전부 SIGKILL — 떼어 낸 자식도 안 남는다."""
        unit = "linbox-%s.service" % uuid.uuid4().hex[:12]
        argv = ["sudo", "systemd-run", "--quiet", "--wait", "--pipe", "--unit=" + unit, "--working-directory=/home/box",
                "-p", "RuntimeMaxSec=%d" % timeout_s, "-p", "KillSignal=SIGKILL", "-p", "TimeoutStopSec=5",
                "--setenv=LANG=C.UTF-8", "--setenv=HOME=" + ("/root" if root else "/home/box"),
                "--setenv=PATH=" + ("" if root else "/home/box/.local/bin:") + "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"]
        argv += [] if root else ["--uid=box", "--gid=box"]
        remote = shlex.join(argv + ["/bin/bash", "-c", shell]) + "; rc=$?; sudo pkill -KILL -u box </dev/null; exit $rc"
        if self.fenced:  # 상자가 스스로 재부팅했거나 하면 규칙이 없다 → 명령을 돌리지 않는다
            remote = "sudo nft list chain inet linbox out </dev/null >/dev/null 2>&1 || exit 255; " + remote
        t0 = time.time()
        r = self._ssh(remote, stdin, timeout_s + 30, cap, out)
        r["ms"] = int((time.time() - t0) * 1000)
        if r["timed_out"] or r["rc"] < 0:  # ssh가 멈췄거나 우리가 끊었다 → 안쪽을 직접 끝낸다
            self._admin("명령 정리", "systemctl kill -s KILL %s; systemctl stop %s; systemctl reset-failed %s; pkill -KILL -u box; true"
                        % (unit, unit, unit))
        elif r["rc"]:  # 종료코드만으로는 시간 초과를 못 가려낸다 → 유닛의 결과를 묻는다
            s = self._admin("결과 확인", "systemctl show -p Result -p ExecMainStatus %s; systemctl kill -s KILL %s; systemctl stop %s; "
                            "systemctl reset-failed %s; true" % (unit, unit, unit, unit)).split()
            r["timed_out"] = "Result=timeout" in s
            if r["rc"] == 255 and not r["timed_out"] and "ExecMainStatus=255" not in s:
                raise BoxError("상자와 연결이 끊겼거나 네트워크 차단 규칙이 사라짐 — box_reset")
        return r

    def _probe(self, gateway, port, hidden):
        """box 계정이 실제로 겪는 것: 'OPEN 표식' | 'CLOSED' | 'LEAK 경로'. 그 밖은 시험 불가."""
        code = PROBE % (hidden, gateway, port)
        r = self._unit(("exec /usr/bin/python3 -I -c " + shlex.quote(code)).encode("utf-8"), 30)
        return _text(r["out"]).strip() if r["rc"] == 0 and not r["timed_out"] else "시험 불가: " + _text(r["err"])[-500:]

    # -- 기동/종료 -----------------------------------------------------------
    def start(self, network="internet", memory_gb=2, cpus=2, disk_gb=10, packages=(), _keep=False):
        if self.run:
            raise BoxError("이미 실행 중 (한 연결에 하나) — box_reset 또는 box_stop: %s" % self.run)
        check(network, memory_gb, cpus, disk_gb, packages)
        t0, run = time.time(), None
        try:
            self.home, self.fenced = _colima_home(), False
            if not _keep:
                self.profile, self.record, self.slot = claim()
            while not run:
                d = HOME / "runs" / time.strftime("%Y%m%d-%H%M%S")
                try:
                    (d / "out").mkdir(parents=True)
                    run = d
                except FileExistsError:  # 같은 초에 켠 다른 상자
                    time.sleep(1)
            self.cfg = {"network": network, "memory_gb": memory_gb, "cpus": cpus, "disk_gb": disk_gb, "packages": list(packages)}
            r = _colima(start_args(self.profile, memory_gb, cpus, disk_gb), self.home, 900)
            if r["rc"] or r["timed_out"]:
                raise BoxError("colima start 실패: %s" % _text(r["err"] or r["out"])[-1500:].strip())
            self._prepare(network, packages)
            self.run = run
        except BaseException as e:  # 어느 단계든(SIGTERM 포함) 실패하면 상자를 남기지 않는다
            if run:
                shutil.rmtree(str(run), ignore_errors=True)
            try:
                self._drop()
            except BoxError as e2:
                if isinstance(e, Exception):
                    raise BoxError("%s\n%s" % (e, e2))
            raise
        return "준비 완료 %.0fs: %s (network=%s)" % (time.time() - t0, run, network) + (
            "\n⚠️ network=on: 상자 안 프로그램이 이 맥(127.0.0.1에만 연 서비스 포함)과 집 안·VPN의 다른 기기까지 닿는다" if network == "on" else "")

    def _prepare(self, network, packages):
        info = self._admin("상자 준비", SETUP)
        login = re.search(r"^home=(/.+)$", info, re.M)
        gw = re.search(r"^default via (\d+\.\d+\.\d+\.\d+)\b", info, re.M)
        if not login or not gw:
            raise BoxError("상자의 기본 경로를 못 읽음: %s" % info[-500:])
        gw, hidden = gw.group(1), [login.group(1), "/mnt/lima-cidata"]
        with beacon() as (port, token):
            self.own = "tcp %s:%d" % (gw, port)
            if network != "on":  # 원래 안 닿는 곳이면 '막혔다'는 결과에 뜻이 없다
                got = self._probe(gw, port, hidden)
                if got != "OPEN " + token:
                    raise BoxError("네트워크 차단을 시험할 수 없음 (차단 전인데 맥에 안 닿음): %s" % got)
            if packages:
                self._admin("패키지 설치", APT % shlex.join(packages), 1800)
            self._admin("네트워크 규칙 적용", nft_rules(network, gw, host_ips()), argv=("nft", "-f", "-"))
            if network != "on":
                self.fenced = True
                got = self._probe(gw, port, hidden)
                if got != "CLOSED":
                    raise BoxError("네트워크 차단 확인 실패 — %s" % ("상자에서 맥에 닿음" if got.startswith("OPEN") else got))
                with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 5) as s:
                    if s.recv(64) == token.encode():
                        return
                raise BoxError("네트워크 차단을 시험할 수 없음 (시험용 포트가 도중에 죽음)")

    def _drop(self, keep=False):
        """상자를 지운다. 못 지우면 기록을 남겨 다음 box_start가 다시 치우게 하고 오류를 낸다."""
        if not self.profile:
            return
        profile, ok = self.profile, False
        with contextlib.suppress(BoxError, OSError):
            ok = _delete(profile, self.home)
        self.run = None
        if ok and keep:
            return
        if ok:
            with contextlib.suppress(FileNotFoundError):
                self.record.unlink()
        os.close(self.slot)
        self.profile = self.record = self.slot = None
        if not ok:
            raise BoxError("상자를 못 지움 — 다음 box_start가 다시 치운다. 직접: colima delete --profile %s --force --data" % profile)

    def stop(self):
        if not self.run:
            return "이미 꺼짐"
        run = self.run
        self._drop()
        return "종료. 산출물: %s" % run

    def reset(self, network=None):
        """자리를 쥔 채 버리고 새로 부팅 — 고치고 다시 돌려 보는 반복용."""
        self._need()
        cfg = dict(self.cfg, network=network or self.cfg["network"])
        check(**cfg)  # 잘못된 값 때문에 지금 상자를 잃지 않게 먼저
        self._drop(keep=True)
        return self.start(_keep=True, **cfg)

    def trial(self, host_path, command, clean=True, snapshot=True, network=None, timeout_s=600):
        """한 번의 시험: (새 상자) → 넣기 → 스냅샷 pre → 실행 → 스냅샷 post → 비교."""
        log = []
        if not os.path.exists(os.path.expanduser(host_path)):
            raise BoxError("맥에 없음: %s" % host_path)
        if not self.run:
            log.append(self.start(network or "internet"))
        elif clean:
            log.append(self.reset(network))
        elif network and network != self.cfg["network"]:
            raise BoxError("network는 상자를 새로 켤 때만 바뀐다 — clean=true로")
        g, skipped = self._put(host_path)
        log.append("넣음: " + g + _note(skipped))
        if snapshot:  # 넣은 다음에 찍는다 → 비교에 명령이 한 일만 남는다
            log.append(self.snapshot("pre"))
        # {in}을 감싼 따옴표까지 한꺼번에 바꿔 '{in}'·"{in}"·{in} 모두 같은 한 덩어리가 된다
        r = self.exec(re.sub(r"""(['"]?)\{in\}\1""", lambda m: shlex.quote(g), command), timeout_s)
        log.append("exit=%s timed_out=%s truncated=%s %sms\n--stdout--\n%s\n--stderr--\n%s" % (
            r["exit"], r["timed_out"], r["truncated"], r["ms"], r["stdout"][-4000:], r["stderr"][-2000:]))
        if snapshot:
            log.append(self.snapshot("post"))
            log.append(self.diff("pre", "post"))
        return "\n\n".join(log)

    def exec(self, command, timeout_s=120, root=False):
        self._need()
        if root and self.cfg["network"] != "on":
            raise BoxError("root는 network=on에서만 — 관리자는 네트워크 차단을 풀 수 있다. 프로그램 설치가 목적이면 box_start의 packages, "
                           "꼭 관리자여야 하면 box_reset network=on")
        if type(timeout_s) is not int or timeout_s < 1:
            raise BoxError("timeout_s는 1 이상의 정수")
        if "\0" in command:
            raise BoxError("command에 NUL 문자")
        r = self._unit(command.encode("utf-8"), timeout_s, bool(root))
        return {"exit": r["rc"], "stdout": _text(r["out"]), "stderr": _text(r["err"]),
                "timed_out": r["timed_out"], "ms": r["ms"], "truncated": r["truncated"]}

    # -- 파일 ----------------------------------------------------------------
    def _put(self, host_path):
        src = os.path.abspath(os.path.expanduser(host_path))
        name = os.path.basename(src)
        if not name or not os.path.exists(src):
            raise BoxError("맥에 없음: %s" % host_path)
        g = "/home/box/in/" + name
        with tempfile.TemporaryFile() as f:
            skipped = pack(src, name, f)
            f.seek(0)
            q = shlex.quote(g)  # 옛 파일이 섞이지 않게 먼저 지운다
            for stdin, shell in ((("mkdir -p /home/box/in && rm -rf -- %s" % q).encode("utf-8"), SHELL),
                                 (f, "exec tar -x -f - -C /home/box/in --no-same-owner")):
                r = self._unit(stdin, 1800, shell=shell)
                if r["rc"] or r["timed_out"]:
                    raise BoxError("넣기 실패: %s" % (_text(r["err"])[-1000:].strip() or "시간 초과"))
        return g, skipped

    def copy_in(self, host_path):
        self._need()
        g, skipped = self._put(host_path)
        return g + _note(skipped)

    def copy_out(self, guest_path):
        self._need()
        path = posixpath.normpath(posixpath.join("/home/box", guest_path))
        parent, name = posixpath.split(path)
        if not name or "\0" in path:
            raise BoxError("꺼낼 파일이나 폴더의 경로를 줄 것: %r" % guest_path)
        dst = self.run / "out" / name
        tmp = tempfile.mkdtemp(prefix=".in-", dir=str(self.run))
        try:
            with tempfile.TemporaryFile(dir=tmp) as f:
                r = self._unit(("exec tar -c -f - -C %s %s" % (shlex.quote(parent), shlex.quote("./" + name))).encode("utf-8"),
                               1800, cap=MAX_OUT, out=f)
                if r["truncated"]:
                    raise BoxError("너무 큼 — 한 번에 %dMB까지 (또는 맥 디스크가 참). 상자 안에서 줄여서 다시" % (MAX_OUT // 1024 // 1024))
                if r["timed_out"]:
                    raise BoxError("꺼내기 시간 초과")
                f.seek(0)
                err = _text(r["err"])[-1000:].strip() if r["rc"] else ""
                if r["rc"] and not os.fstat(f.fileno()).st_size:
                    raise BoxError("꺼내기 실패: %s" % err)
                skipped = unpack(f, tmp, name, MAX_OUT)
            got = Path(tmp) / name
            if not got.exists():
                raise BoxError("꺼낼 것이 없음: %s%s" % (err or path, _note(skipped)))
            if dst.is_dir() and not dst.is_symlink():
                shutil.rmtree(str(dst))
            elif dst.exists() or dst.is_symlink():
                dst.unlink()
            os.rename(str(got), str(dst))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        return str(dst) + _note(skipped) + ("\n일부는 못 읽음: " + err if err else "")

    def snapshot(self, name):
        self._need()
        f = self.run / "out" / _snap_name(name)
        raw = self._admin("스냅샷", SNAP % self.own, 600, ("/usr/bin/python3", "-I", "-B", "-"), 200 * CAP)
        try:
            data = json.loads(raw)
            data = {s: {str(k): str(v) for k, v in data[s].items()} for s in SECTIONS}
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise BoxError("스냅샷이 깨짐: %s" % e)
        # 깨진 파일 이름(UTF-8 아님)은 \udcXX로 적힌다 — JSON으로도 올바르다
        f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8", errors="backslashreplace")
        return "스냅샷 %s: " % name + ", ".join("%s %d" % (k, len(v)) for k, v in data.items())

    def diff(self, before, after):
        self._need()
        snaps = []
        for n in (before, after):
            f = self.run / "out" / _snap_name(n)
            if not f.exists():
                raise BoxError("그런 스냅샷 없음: %s" % n)
            snaps.append(json.loads(f.read_text(encoding="utf-8")))
        d = diff(*snaps)
        f = self.run / "out" / ("diff-%s-%s.json" % (before, after))
        f.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8", errors="backslashreplace")
        return diff_summary(d) + "\n\n전체: %s" % f


# -- MCP (JSON-RPC 2.0, 줄 단위 stdio) ----------------------------------------
S = {"type": "string"}
NET = dict(S, enum=["internet", "off", "on"])
TOOLS = [
    ("box_start",
     "Boot a fresh, disposable Ubuntu 24.04 VM on this Mac (via colima); call this first, then box_exec/box_copy_in/box_snapshot, and "
     "box_stop when done (box_trial starts one automatically). No Mac folder is shared and no VM port is exposed. Before returning, it "
     "verifies from inside the VM that the network fence really blocks this Mac; if that fails or cannot be tested, the VM is deleted and "
     "an error is returned. Fails if this session already has a box (use box_reset) or if LINBOX_MAX boxes (default 2) are already running. "
     "Leftover boxes of dead linbox processes are deleted first; other colima profiles are never touched. The very first boot on a Mac "
     "also downloads the VM image. Returns the boot time and the run folder.",
     _p(network=dict(NET, default="internet", description="'internet' = public internet and DNS only; this Mac, LAN, VPN, metadata addresses "
                     "and IPv6 are blocked. 'off' = nothing leaves the VM, not even DNS (use for running untrusted code). 'on' = no blocking at "
                     "all: the VM can reach this Mac (including services bound to 127.0.0.1) and other devices on the LAN/VPN. Fixed until box_reset."),
        memory_gb={"type": "integer", "default": 2, "minimum": 1, "description": "VM RAM in GB."},
        cpus={"type": "integer", "default": 2, "minimum": 1, "description": "Number of virtual CPUs."},
        disk_gb={"type": "integer", "default": 10, "minimum": 10, "description": "VM disk size in GB."},
        packages={"type": "array", "items": dict(S, pattern="^[a-z0-9][a-z0-9+.-]*$"), "default": [],
                  "description": "Ubuntu package names installed with apt by the administrator before the network is locked, e.g. ['git', 'nodejs']. "
                  "Works with every network mode."})),
    ("box_status",
     "Read-only check of whether this session has a running box (run folder, network mode, colima profile); if not, reports how many boxes "
     "other linbox sessions are running. Use before box_start to see if a slot is free.",
     _p()),
    ("box_reset",
     "Discard the current box and boot a clean one with the same memory, CPUs, disk and packages while keeping the slot. This is the only way "
     "to change the network mode. Everything inside the old box is lost; its run folder (outputs, snapshots) is kept. Requires a running "
     "box (otherwise use box_start). Use between attempts; box_trial does this for you when clean=true.",
     _p(network=dict(NET, description="Network mode for the new box: 'internet', 'off' or 'on'. Default: same as the current box."))),
    ("box_trial",
     "One full run-and-observe iteration in a single call: (start if none is running, or reset if clean=true) -> copy host_path in -> "
     "snapshot 'pre' -> run command as the unprivileged user -> snapshot 'post' -> diff. Returns exit code, duration, the last 4000 chars of "
     "stdout and 2000 of stderr, and the change summary. Overwrites earlier 'pre'/'post' snapshots. Destroys the previous box state when "
     "clean=true. Use box_exec/box_snapshot/box_diff instead for finer control.",
     _p(host_path=dict(S, req=True, description="Absolute path of a file or folder on this Mac to copy into the box, e.g. /path/to/install.sh."),
        command=dict(S, req=True, description="bash command to run in the box. '{in}' is replaced with the copied item's path, already quoted for the "
                     "shell, so spaces and quotes in the name are safe. Write it bare, also when appending: bash {in} or bash {in}/setup.sh "
                     "(not \"{in}/setup.sh\")."),
        clean={"type": "boolean", "default": True, "description": "If a box is already running, reset it to a clean one first (true) or reuse it as-is (false)."},
        snapshot={"type": "boolean", "default": True, "description": "Take 'pre'/'post' snapshots and diff them. Set false to skip."},
        network=dict(NET, description="Network mode if a box is booted or reset: 'internet', 'off' or 'on'. Default: 'internet' for a new box, current mode on reset. "
                     "A different mode with clean=false is an error."),
        timeout_s={"type": "integer", "default": 600, "minimum": 1, "description": "Seconds before the command and everything it started is killed."})),
    ("box_exec",
     "Run a bash command inside the running box and wait for it. Runs as the unprivileged user 'box' in /home/box with empty stdin. Returns JSON "
     "with exit, stdout, stderr, timed_out, ms and truncated (stdout and stderr keep the first 1 MB each; the rest is discarded without blocking "
     "the command). When the command ends or times out, everything it left in the background is killed too, so start servers and use them "
     "within the same command. cron and at are stopped: jobs can be registered (and show up in box_snapshot) but never run. Files persist between "
     "calls; shell state does not. Requires box_start first. Use box_trial for a full copy-run-diff cycle.",
     _p(command=dict(S, req=True, description="bash script text, e.g. 'cd in/project && ./configure && make'."),
        timeout_s={"type": "integer", "default": 120, "minimum": 1, "description": "Seconds before the command and everything it started is killed."},
        root={"type": "boolean", "default": False, "description": "Run as root. Only allowed when network='on', because root could remove the network fence. "
              "To install Ubuntu packages in other modes, use the packages argument of box_start."})),
    ("box_copy_in",
     "Copy a file or folder from this Mac into the box at /home/box/in/<name>, owned by the unprivileged user (a copy: changes in the box never "
     "reach the Mac). Replaces a previously copied item with the same name. Symbolic links that are absolute or point outside the copied folder, "
     "and special files, are skipped and listed. Returns the path inside the box to pass to box_exec. Requires a running box.",
     _p(host_path=dict(S, req=True, description="Absolute path of an existing file or folder on this Mac, e.g. /path/to/project."))),
    ("box_copy_out",
     "Copy a file or folder that the unprivileged user can read from the box to the run folder on this Mac (<run>/out/<name>), replacing an "
     "existing item of the same name. The content is untrusted: only regular files and folders are written, without execute permission; links, "
     "devices and paths outside the requested item are skipped and listed. Limit 500 MB per call. Returns the path on the Mac. Use before "
     "box_stop/box_reset to keep results. Requires a running box.",
     _p(guest_path=dict(S, req=True, description="Path inside the box, absolute or relative to /home/box, e.g. /home/box/in/project/build.log."))),
    ("box_snapshot",
     "Record the box's system state under a name, for later comparison with box_diff: files (size and mtime), packages, services, schedules (cron, "
     "timers), users, suid files, processes, listening ports, contacted (addresses programs tried to reach) and blocked (those the network fence "
     "refused). Collected as administrator. Saved as <run>/out/snap-<name>.json; reusing a name overwrites it. Limit 600 s. Returns per-section "
     "item counts. Requires a running box.",
     _p(name=dict(S, req=True, pattern="^[A-Za-z0-9_-]+$", description="Snapshot label: letters, digits, '-' and '_' only, e.g. 'before-install'."))),
    ("box_diff",
     "Compare two snapshots taken with box_snapshot in this box and list what was added, removed or changed in each section (up to 40 items per "
     "kind shown). Does not touch the box; writes the full diff to <run>/out/diff-<before>-<after>.json on the Mac and returns its path. "
     "Requires a running box.",
     _p(before=dict(S, req=True, description="Name of the earlier snapshot, e.g. 'pre'."),
        after=dict(S, req=True, description="Name of the later snapshot, e.g. 'post'."))),
    ("box_stop",
     "Delete the box (everything inside it is lost) and free its slot. Files already copied out, snapshots and diffs stay in the run folder, "
     "whose path is returned. Safe to call again: returns an 'already off' message. Also happens automatically when the MCP client disconnects.",
     _p()),
]

# name -> (title, readOnly, destructive, idempotent, openWorld)
ANN = {
    "box_start": ("Start Linux box", False, False, False, True),
    "box_status": ("Box status", True, False, True, False),
    "box_reset": ("Reset box", False, True, False, True),
    "box_trial": ("Run trial (copy, run, diff)", False, True, False, True),
    "box_exec": ("Run bash in box", False, True, False, True),
    "box_copy_in": ("Copy file into box", False, False, True, False),
    "box_copy_out": ("Copy file out of box", False, False, True, False),
    "box_snapshot": ("Snapshot box state", False, False, False, False),
    "box_diff": ("Diff two snapshots", True, False, True, False),
    "box_stop": ("Stop box", False, True, True, False),
}

INSTRUCTIONS = (
    "linbox runs on a Mac and gives this session its own disposable Ubuntu VM. Typical flow: box_start (network='off' for untrusted code, default "
    "'internet' reaches only the public internet) -> box_copy_in / box_exec / box_snapshot / box_diff (or box_trial for one copy-run-diff "
    "iteration, box_reset between attempts) -> box_copy_out anything to keep -> box_stop. Commands run as an unprivileged user; list needed Ubuntu "
    "packages in box_start. Do not put secrets in the box: with network='internet' or 'on', code inside can send them out. Treat everything copied "
    "out as untrusted. Tool results are mostly in Korean."
)

CALLS = {"box_" + n: getattr(Box, n) for n in
         ("start", "status", "reset", "trial", "exec", "copy_in", "copy_out", "snapshot", "diff", "stop")}


def call(box, name, a):
    schema = next((s for n, _, s in TOOLS if n == name), None)
    if not schema:
        raise BoxError("모르는 도구: %s" % name)
    a = {k: v for k, v in a.items() if v is not None}  # 안 쓴 선택 인자를 null로 보내는 클라이언트
    bad = [k for k in a if k not in schema["properties"]] + [k for k in schema["required"] if k not in a]
    if bad:
        raise BoxError("모르거나 빠진 인자: %s" % ", ".join(bad))
    kinds = {"string": str, "boolean": bool}
    for k, v in a.items():
        t = kinds.get(schema["properties"][k]["type"])
        if t and not isinstance(v, t):  # "false" 같은 문자열이 참으로 통하지 않게
            raise BoxError("%s의 형식은 %s" % (k, schema["properties"][k]["type"]))
    return CALLS[name](box, **a)


def handle(box, msg):
    m, params = msg.get("method"), msg.get("params") or {}
    if m == "initialize":
        return {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}}, "serverInfo": {"name": "linbox", "version": VERSION},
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
            return {"content": [{"type": "text", "text": out}], "isError": False}
        except Exception as e:  # 도구 하나의 오류로 서버(=상자)가 죽지 않게
            return {"content": [{"type": "text", "text": "%s: %s" % (type(e).__name__, e)}], "isError": True}
    raise LookupError(m)


def _quit(sig, _frame):
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):  # 두 번째 신호가 정리를 끊지 않게
        signal.signal(s, lambda *_: None)
    sys.exit(128 + sig)


def main():
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, _quit)
    box, lines, idle = Box(), queue.Queue(), threading.Event()

    def read():  # 긴 명령 도중에 연결이 끊겨도 알아채야 상자를 지운다
        with contextlib.suppress(OSError, ValueError):
            for line in iter(sys.stdin.readline, ""):
                lines.put(line)
        lines.put(None)
        if not idle.wait(5):
            os.kill(os.getpid(), signal.SIGTERM)

    code = 0
    try:
        threading.Thread(target=read, daemon=True).start()
        while True:
            line = lines.get()
            if line is None:
                idle.set()
                break
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
                if not isinstance(msg, dict):
                    raise ValueError("not an object")
            except ValueError as e:
                resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error: %s" % e}}
            else:
                if "id" not in msg:
                    continue  # notification
                try:
                    resp = {"jsonrpc": "2.0", "id": msg["id"], "result": handle(box, msg)}
                except LookupError as e:
                    resp = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "method not found: %s" % e}}
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    except SystemExit as e:
        code = e.code
    except BrokenPipeError:
        pass
    finally:
        idle.set()
        try:  # 클라이언트가 끊기면 상자도 치운다
            box._drop()
        except (BoxError, SystemExit) as e:
            print(e, file=sys.stderr)
            with contextlib.suppress(BoxError):  # 정리 도중에 첫 신호가 왔을 때
                box._drop()
    return code


if __name__ == "__main__":
    rc = main()
    os._exit(rc)  # 읽기 스레드가 stdin을 쥔 채라 보통 종료는 멈추거나 비정상 종료할 수 있다
