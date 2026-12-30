"""linbox 자가검사 — 가상머신 없이 어디서나: python3 test_linbox.py"""
import contextlib
import io
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

import linbox

REAL_RUN = linbox._run
os.environ["LINBOX_COLIMA"] = "/bin/sh"  # 존재하기만 하면 된다 — 가짜 실행기가 가로챈다
os.environ.pop("COLIMA_HOME", None)
os.environ.pop("LINBOX_MAX", None)
SETUP_OUT = b"home=/home/me.linux\ndefault via 192.168.5.2 dev eth0 proto dhcp src 192.168.5.15 metric 100\n"


def res(rc=0, out=b"", err=b"", timed_out=False, truncated=False):
    return {"rc": rc, "out": out, "err": err, "timed_out": timed_out, "truncated": truncated}


class Fake:
    """colima와 ssh를 흉내 낸다. pre/post = 차단 전/후 시험의 답, fail = 실패시킬 단계, on_cmd = box 명령 처리."""
    def __init__(self, pre="real", post="CLOSED", fail=None, on_cmd=None):
        self.pre, self.post, self.fail, self.on_cmd = pre, post, fail, on_cmd
        self.profiles, self.calls, self.stages, self.rules, self.show = {"default", "work"}, [], [], None, "Result=exit-code"

    def __call__(self, argv, stdin=None, timeout=60, cap=linbox.CAP, out=None, env=None):
        data = stdin if isinstance(stdin, bytes) or stdin is None else stdin.read()
        self.calls.append((argv, data))
        stage, ret = self.route(argv, data, out)
        self.stages.append(stage)
        if self.fail == stage:
            return res(1, err=b"boom")
        return ret() if callable(ret) else ret

    def route(self, argv, data, out):
        if argv[0] == "/bin/sh":
            if argv[1] == "list":
                return "list", res(out="".join(json.dumps({"name": n, "status": "Running"}) + "\n" for n in sorted(self.profiles)).encode())
            name = argv[argv.index("--profile") + 1]
            if argv[1] == "start":
                self.rules = None  # 새 상자에는 규칙이 없다
            (self.profiles.add if argv[1] == "start" else self.profiles.discard)(name)
            return argv[1], res()
        if argv[0] == "/sbin/ifconfig":
            return "ifconfig", res(out=b"\tinet 127.0.0.1 netmask 0xff000000\n\tinet 192.168.0.7 netmask 0xffffff00\n\tinet 8.8.4.4 netmask 0xff\n")
        assert argv[0] == linbox.SSH, argv
        remote, script = argv[-1], (data or b"").decode("utf-8", "replace")
        if "systemd-run" not in remote:
            if "sudo nft -f -" in remote:
                self.rules = script
                return "nft", res()
            if "useradd" in script:
                return "setup", res(out=SETUP_OUT)
            if "apt-get" in script:
                return "apt", res()
            if "systemctl show" in script:
                return "show", res(out=self.show.encode())
            if "json.dump(" in script:
                return "snap", res(out=json.dumps({s: {} for s in linbox.SECTIONS}).encode())
            return "admin", res()
        if "socket.create_connection" in script:
            if self.rules:
                return "post", self.post if isinstance(self.post, dict) else res(out=self.post.encode())
            if self.pre != "real":
                return "pre", self.pre if isinstance(self.pre, dict) else res(out=self.pre.encode())
            port = int(re.search(r"\('192\.168\.5\.2', (\d+)\)", script.replace("'\"'\"'", "'")).group(1))
            with socket.create_connection(("127.0.0.1", port), 5) as s:  # 진짜 표적에 붙어 표식을 받아 온다
                return "pre", res(out=b"OPEN " + s.recv(64))
        return "cmd", self.on_cmd(script, remote, data, out) if self.on_cmd else res()


@contextlib.contextmanager
def world(**kw):
    home, fake = linbox.HOME, Fake(**kw)
    linbox.HOME, linbox._run = Path(tempfile.mkdtemp()) / "h", fake
    try:
        yield fake
    finally:
        linbox.HOME, linbox._run = home, REAL_RUN


def fails(fn, *a, **kw):
    try:
        fn(*a, **kw)
    except linbox.BoxError as e:
        return str(e)
    raise AssertionError("실패해야 하는데 통과")


def clean(f):
    assert f.profiles == {"default", "work"}, f.profiles
    assert not linbox._records(linbox.HOME / "boxes")


def test_mcp():
    box = linbox.Box()
    r = linbox.handle(box, {"method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
    assert r["protocolVersion"] == "2025-03-26" and r["serverInfo"] == {"name": "linbox", "version": "0.3.0"}
    tools = linbox.handle(box, {"method": "tools/list"})["tools"]
    assert [t["name"] for t in tools] == ["box_" + n for n in (
        "start status reset trial exec copy_in copy_out snapshot diff stop").split()]
    for t in tools:
        assert t["inputSchema"]["type"] == "object" and set(t["inputSchema"]["required"]) <= set(t["inputSchema"]["properties"])
        assert "req" not in json.dumps(t["inputSchema"]).replace("required", "") and len(t["annotations"]) == 5
    props = {t["name"]: t["inputSchema"]["properties"] for t in tools}
    assert props["box_start"]["network"]["enum"] == ["internet", "off", "on"]
    assert {k: v["default"] for k, v in props["box_start"].items()} == {
        "network": "internet", "memory_gb": 2, "cpus": 2, "disk_gb": 10, "packages": []}

    def tool(name, **a):
        r = linbox.handle(box, {"method": "tools/call", "params": {"name": name, "arguments": a}})
        return r["isError"], r["content"][0]["text"]
    err, text = tool("box_exec", command="x")
    assert err and "box_start" in text
    assert tool("box_start", network="maybe")[0] and tool("box_exec", command="x", root="false")[0]
    assert tool("box_start", _keep=True)[0] and tool("box_nope")[0] and tool("box_copy_in")[0]
    assert tool("box_stop") == (False, "이미 꺼짐")
    try:
        linbox.handle(box, {"method": "nope"})
        assert False
    except LookupError:
        pass


def test_colima_args():
    with world() as f:
        linbox.Box().start(memory_gb=3, cpus=1, disk_gb=20)
        argv = next(a for a, _ in f.calls if a[1:2] == ["start"])
        line = " ".join(argv) + " "
        for opt in ("--runtime none", "--vm-type vz", "--mount none", "--activate=false", "--ssh-config=false", "--port-forwarder none",
                    "--memory 3", "--cpu 1", "--disk 20"):
            assert opt + " " in line, opt
        assert re.search(r"--profile lb[0-9a-f]{6} ", line)
        ssh = " ".join(next(a for a, _ in f.calls if a[0] == linbox.SSH))
        assert re.search(r"/_lima/colima-(lb\w{6})/ssh\.config .* lima-colima-\1 ", ssh)
        for opt in ("ConnectTimeout=", "ServerAliveInterval=", "ControlMaster=no", "ControlPath=none", "ForwardAgent=no"):
            assert opt in ssh, opt


def test_no_colima():
    old, os.environ["LINBOX_COLIMA"] = os.environ["LINBOX_COLIMA"], "/nonexistent/colima"
    try:
        with world():
            assert "brew install colima" in fails(linbox.Box().start)
    finally:
        os.environ["LINBOX_COLIMA"] = old


def test_nft_rules():
    def out(net):
        r = linbox.nft_rules(net, "192.168.5.2", ["8.8.4.4"])
        return [l.strip() for l in r.split("chain out {")[1].splitlines() if l.strip(" }")]
    ssh = "ip daddr 192.168.5.2 tcp sport 22 accept"
    i, off, on = out("internet"), out("off"), out("on")
    for r in (i, off):
        assert "policy drop" in r[0] and r[1] == 'oifname "lo" accept' and r[2] == ssh and r[-1] == "goto deny"
    deny = next(l for l in i if l.startswith("ip daddr {"))
    for net in ("192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12", "169.254.0.0/16", "100.64.0.0/10", "224.0.0.0/4", "240.0.0.0/4", "8.8.4.4"):
        assert net in deny, net
    dns = [l for l in i if "dport 53" in l]
    assert len(dns) == 2 and all('ip daddr 192.168.5.2 meta skuid "dnsmasq"' in l for l in dns)
    assert max(map(i.index, dns)) < i.index(deny) < i.index("meta nfproto ipv4 accept")  # 순서가 곧 뜻이다
    # off에서 허용은 루프백·관리용 ssh·주소 임대뿐
    assert [l for l in off if l.endswith("accept")] == ['oifname "lo" accept', ssh, "ip daddr 192.168.5.2 udp sport 68 udp dport 67 accept"]
    assert "policy accept" in on[0] and not any("deny" in l or "drop" in l for l in on)
    assert "established" not in " ".join(i + off + on)
    with contextlib.suppress(ValueError):
        linbox.nft_rules("internet", "1.2.3.4; flush ruleset")
        assert False


def test_start_and_stop():
    with world() as f:
        b = linbox.Box()
        text = b.start(packages=["git", "g++"])
        assert "준비 완료" in text and "⚠️" not in text and "실행 중" in b.status()
        assert [s for s in f.stages if s not in ("list", "ifconfig")] == ["start", "setup", "pre", "apt", "nft", "post"]
        assert "8.8.4.4" in f.rules and "192.168.0.7" not in f.rules  # 맥 자신의 공인 주소도 막는다
        assert "install -- git g++" in next(d for _, d in f.calls if d and b"apt-get" in d).decode()
        old, run = b.profile, b.run
        fails(b.start)
        assert "network=off" in b.reset("off") and b.cfg["packages"] == ["git", "g++"] and b.profile == old
        fails(b.reset, "maybe")
        assert b.run and b.profile in f.profiles  # 잘못된 값으로 지금 상자를 잃지 않는다
        assert str(b.run) in b.stop() and (run / "out").is_dir()
        clean(f)
        text = b.start(network="on")
        assert "⚠️" in text and "pre" not in f.stages[-3:] and "policy accept" in f.rules


def test_fence_fail_closed():
    for kw, word in (({"post": "OPEN"}, "닿음"), ({"post": "OPEN abc"}, "닿음"), ({"post": ""}, "확인 실패"),
                     ({"post": res(1, b"CLOSED")}, "시험 불가"), ({"post": res(0, b"CLOSED", timed_out=True)}, "시험 불가"),
                     ({"post": "LEAK /mnt/lima-cidata"}, "LEAK"), ({"pre": "CLOSED"}, "시험할 수 없음"),
                     ({"pre": "OPEN other"}, "시험할 수 없음"), ({"pre": res(1)}, "시험할 수 없음")):
        for net in ("internet", "off"):
            with world(**kw) as f:
                b = linbox.Box()
                msg = fails(b.start, network=net)
                assert word in msg, (kw, msg)
                assert b.run is None and "delete" in f.stages
                clean(f)


def test_fail_midway():
    for stage in ("start", "setup", "apt", "ifconfig", "nft"):
        with world(fail=stage) as f:
            b = linbox.Box()
            fails(b.start, packages=["git"])
            assert b.run is None and "delete" in f.stages, stage
            clean(f)
            f.fail = None
            b.start()  # 자리를 물고 있지 않다
    with world(fail="setup") as f:
        f_route = f.route
        f.route = lambda a, d, o: ("delete", res(1)) if a[1:2] == ["delete"] else f_route(a, d, o)
        assert "colima delete --profile lb" in fails(linbox.Box().start)
        assert len(linbox._records(linbox.HOME / "boxes")) == 1  # 못 지웠으면 기록을 남긴다
        f.route, f.fail = f_route, None
        linbox.Box().start()
        assert len(f.profiles) == 3  # default, work, 새 상자


def test_exec():
    seen = []

    def on_cmd(script, remote, data, out):
        seen.append((script, remote))
        return res(7, "가".encode() + b"\xff", b"e", truncated=True)
    with world(on_cmd=on_cmd) as f:
        b = linbox.Box()
        b.start()
        cmd = "echo '\"$HOME\"' `id` " + "x" * 300000
        r = b.exec(cmd, 5)
        assert list(r) == ["exit", "stdout", "stderr", "timed_out", "ms", "truncated"]
        assert r["exit"] == 7 and r["stdout"] == "가\ufffd" and r["timed_out"] is False and r["truncated"] is True
        script, remote = seen[0]
        assert script == cmd and "xxx" not in remote  # 명령은 인자가 아니라 stdin으로
        for opt in ("--uid=box", "RuntimeMaxSec=5", "KillSignal=SIGKILL", "--working-directory=/home/box", "pkill -KILL -u box"):
            assert opt in remote, opt
        assert remote.startswith("sudo nft list chain inet linbox out") and "|| exit 255; sudo systemd-run" in remote
        f.show = "Result=timeout ExecMainStatus=9"
        assert b.exec("sleep 9", 5)["timed_out"] is True
        f.show, f.on_cmd = "Result=exit-code ExecMainStatus=255", lambda *a: res(255)
        assert b.exec("exit 255")["exit"] == 255
        f.show = "Result=success ExecMainStatus=0"
        assert "끊겼거나" in fails(b.exec, "true")
        f.on_cmd = lambda *a: res(-9, timed_out=True)  # ssh가 멈춤 → 안쪽을 직접 끝낸다
        assert b.exec("x")["timed_out"] and any("systemctl kill" in (d or b"").decode("utf-8", "replace") for _, d in f.calls[-1:])
        fails(b.exec, "x", 0)
        fails(b.exec, "a\0b")


def test_root():
    with world() as f:
        b = linbox.Box()
        for net in ("internet", "off"):
            b.start(network=net)
            n = len(f.calls)
            msg = fails(b.exec, "id", root=True)
            assert "packages" in msg and "network=on" in msg and len(f.calls) == n
            b.stop()
        b.start(network="on")
        b.exec("id", root=True)
        assert "--uid=box" not in f.calls[-1][0][-1] and "HOME=/root" in f.calls[-1][0][-1]


def test_package_names():
    with world() as f:
        for p in ("-oAPT::x=1", "a;id", "$(id)", "a b", "", "curl-", "a/b", "a=1", "A", "a\n", "../x.deb", 3, None):
            fails(linbox.Box().start, packages=[p])
        fails(linbox.Box().start, packages="git")
        assert not f.calls
        linbox.check("off", 2, 2, 10, ["libstdc++6", "python3.12", "g++"])
        for bad in ((0, 2, 10), (2, True, 10), (2, "2", 10), (2, 2, 9)):
            fails(linbox.check, "off", *bad, packages=[])


def test_sweep():
    with world() as f:
        alive, dead = linbox.Box(), linbox.Box()
        alive.start()
        dead.start()
        os.close(dead.slot)  # SIGKILL로 죽으면 운영체제가 잠금을 놓는다
        f.profiles |= {"lbabcdef"}  # 이름이 비슷해도 기록이 없으면 남의 것
        (linbox.HOME / "boxes" / "work.json").write_text("{}")  # 이름 규칙 밖의 기록은 무시
        (linbox.HOME / "boxes" / "lb000000.json").write_text("")  # 쓰다가 죽은 기록
        new = linbox.Box()
        new.start()
        assert f.profiles == {"default", "work", "lbabcdef", alive.profile, new.profile}
        deleted = {a[a.index("--profile") + 1] for a, _ in f.calls if a[1:2] == ["delete"]}
        assert deleted == {dead.profile, "lb000000"}
        assert "최대 2" in fails(linbox.Box().start) and "2개" in linbox.Box().status()
        os.environ["LINBOX_MAX"] = "3"
        try:
            linbox.Box().start()
        finally:
            del os.environ["LINBOX_MAX"]


def test_run():
    py = sys.executable
    r = REAL_RUN([py, "-c", "import sys\nfor _ in range(50): sys.stdout.write('x' * 100000)\nsys.stderr.write('done'); sys.exit(3)"])
    assert r["rc"] == 3 and len(r["out"]) == linbox.CAP and r["err"] == b"done" and r["truncated"]  # 넘쳐도 끝까지 돈다
    r = REAL_RUN(["/bin/cat"], "한글".encode())
    assert r["out"].decode() == "한글" and not r["truncated"]
    assert REAL_RUN(["/bin/cat"])["out"] == b""  # stdin을 안 주면 닫혀 있다
    t0 = time.time()
    r = REAL_RUN(["/bin/sh", "-c", "sleep 60 & sleep 60"], timeout=1)
    assert r["timed_out"] and time.time() - t0 < 10
    with tempfile.TemporaryFile() as f:
        r = REAL_RUN(["/bin/sh", "-c", "yes"], cap=300000, out=f, timeout=30)
        assert r["truncated"] and not r["timed_out"] and f.tell() <= 300000


def test_guest_shell():  # 상자 안 조각 중 맥에서도 돌려 볼 수 있는 것
    run = lambda c: REAL_RUN(["/bin/bash", "-c", linbox.SHELL], c.encode())
    r = run("echo '\"a\"' \"$((1+1))\"; cat; exit 5")
    assert r["out"] == b'"a" 2\n' and r["rc"] == 5 and not r["timed_out"]  # 명령의 stdin은 비어 있다
    assert run("-x")["rc"] == 127 and run("cat <<E\nhi\nE\n")["out"] == b"hi\n"
    assert run(": " + "x" * 2000000 + "\necho ok")["out"] == b"ok\n"
    assert "${" not in linbox.SHELL and "$$" not in linbox.SHELL  # systemd가 바꿔치기하는 꼴
    for s in (linbox.SETUP, linbox.APT % "git"):
        assert REAL_RUN(["/bin/bash", "-n"], s.encode())["rc"] == 0
    compile(linbox.SNAP % "tcp 192.168.5.2:1", "snap", "exec")
    with linbox.beacon() as (port, token):
        probe = lambda hidden, p: REAL_RUN([sys.executable, "-I", "-c", linbox.PROBE % (hidden, "127.0.0.1", p)])["out"].decode().strip()
        assert probe(["/nonexistent"], port) == "OPEN " + token
        assert probe(["/"], port) == "LEAK /"
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))  # 듣지 않는 포트
        assert probe([], s.getsockname()[1]) == "CLOSED"


def tar(*members):
    f = io.BytesIO()
    with tarfile.open(fileobj=f, mode="w") as t:
        for name, kind, arg in members:
            m = tarfile.TarInfo(name)
            m.type, m.mode = kind, 0o4755
            if kind == tarfile.REGTYPE:
                m.size = len(arg)
                t.addfile(m, io.BytesIO(arg))
            else:
                m.linkname = arg
                t.addfile(m)
    f.seek(0)
    return f


def test_evil_tar():
    R, D, L, H = tarfile.REGTYPE, tarfile.DIRTYPE, tarfile.SYMTYPE, tarfile.LNKTYPE
    top = Path(tempfile.mkdtemp())
    outside, dest = top / "outside", top / "dest"
    outside.mkdir()
    dest.mkdir()
    (outside / "secret").write_text("s")
    skipped = linbox.unpack(tar(
        ("d", D, ""), ("d/ok.sh", R, b"ok"), (str(outside / "abs"), R, b"x"), ("d/../../outside/dots", R, b"x"),
        ("d/link", L, str(outside)), ("d/link/under", R, b"x"), ("d/file", L, str(outside / "secret")), ("d/file", R, b"x"),
        ("d/hard", H, str(outside / "secret")), ("d/dev", tarfile.CHRTYPE, ""), ("d/fifo", tarfile.FIFOTYPE, ""),
        ("other", R, b"x"), ("d/ok.sh", R, b"twice")), dest, "d")
    assert [p.name for p in outside.iterdir()] == ["secret"] and (outside / "secret").read_text() == "s"
    assert [p.name for p in dest.iterdir()] == ["d"] and not any(p.is_symlink() for p in dest.rglob("*"))
    assert (dest / "d" / "ok.sh").read_bytes() == b"ok" and (dest / "d" / "ok.sh").stat().st_mode & 0o7111 == 0
    text = "\n".join(skipped)
    for why in ("절대경로", ".. 경로", "심볼릭 링크", "하드 링크", "특수 파일", "요청하지 않은 경로"):
        assert why in text, why
    assert len(skipped) == 9, skipped
    assert "너무 큼" in fails(linbox.unpack, tar(("b", R, b"x" * 2000)), tempfile.mkdtemp(), "b", 1000)
    fails(linbox.unpack, io.BytesIO(b"junk" * 500), tempfile.mkdtemp(), "b")


def test_copy_out():
    evil = tar(("./r", tarfile.DIRTYPE, ""), ("./r/a", tarfile.REGTYPE, b"1"), ("./r/l", tarfile.SYMTYPE, "/etc/passwd")).getvalue()
    seen = []

    def on_cmd(script, remote, data, out):
        seen.append(script)
        out.write(evil)
        return res()
    with world(on_cmd=on_cmd) as f:
        b = linbox.Box()
        b.start()
        text = b.copy_out("r/")
        assert text.startswith(str(b.run / "out" / "r")) and "심볼릭 링크" in text
        assert (b.run / "out" / "r" / "a").read_text() == "1"
        b.copy_out("/home/box/r")  # 같은 이름은 덮는다
        assert [p.name for p in b.run.iterdir()] == ["out"]
        assert shlex.split(seen[0])[-2:] == ["/home/box", "./r"]
        fails(b.copy_out, "/")
        fails(b.copy_out, "it's; $(id)")  # 묶음에 없는 이름
        assert shlex.split(seen[-1])[-1] == "./it's; $(id)"
        f.on_cmd = lambda *a: res(-9, truncated=True)
        assert "너무 큼" in fails(b.copy_out, "r")
        f.on_cmd = lambda *a: res(2, err="tar: 없음".encode())
        assert "없음" in fails(b.copy_out, "r")


def test_copy_in():
    top = Path(tempfile.mkdtemp())
    src = top / "my 'app"
    (src / "sub").mkdir(parents=True)
    (top / "secret").write_text("s")
    (src / "a.txt").write_text("a")
    os.chmod(str(src / "a.txt"), 0o4755)
    for name, to in (("in", "a.txt"), ("sub/up", "../a.txt"), ("out", "../secret"), ("abs", str(top / "secret")), ("dir", ".."), ("two", "out")):
        os.symlink(to, str(src / name))
    os.mkfifo(str(src / "fifo"))
    got = []

    def on_cmd(script, remote, data, out):
        got.append((script, remote, data))
        return res()
    with world(on_cmd=on_cmd):
        b = linbox.Box()
        b.start()
        text = b.copy_in(str(src))
        g = "/home/box/in/my 'app"
        assert text.startswith(g + "\n건너뜀 5개") and all(n + ":" in text for n in ("out", "abs", "dir", "two", "fifo"))
        assert shlex.split(got[0][0])[-1] == g and "rm -rf --" in got[0][0]  # 옛 파일을 먼저 지운다
        assert "--uid=box" in got[1][1] and "--no-same-owner" in got[1][1]
        with tarfile.open(fileobj=io.BytesIO(got[1][2])) as t:
            m = {x.name[len(src.name):]: x for x in t}
            assert set(m) == {"", "/a.txt", "/in", "/sub", "/sub/up"}
            assert m["/in"].issym() and m["/a.txt"].mode == 0o755 and m["/a.txt"].uid == 0 and not m["/a.txt"].uname
        fails(b.copy_in, str(top / "nope"))


def test_trial_and_diff():
    top = Path(tempfile.mkdtemp())
    (top / "a b").write_text("x")
    cmds = []
    with world(on_cmd=lambda s, *a: (cmds.append(s), res(out=b"hi"))[1]) as f:
        b = linbox.Box()
        text = b.trial(str(top / "a b"), "sh {in} '{in}' \"{in}\" {in}/x")
        q = "'/home/box/in/a b'"
        assert cmds[-1] == "sh %s %s %s %s/x" % (q, q, q, q)
        assert "exit=0" in text and "hi" in text and "변화 없음" in text and "network=internet" in text
        assert "network" in fails(b.trial, str(top / "a b"), "true", clean=False, network="off")
        first = b.run
        assert "network=off" in b.trial(str(top / "a b"), "true", network="off", snapshot=False) and b.run != first
        assert "[files] +1" not in fails(b.diff, "pre", "post")  # 새 상자에는 옛 스냅샷이 없다
        for bad in ("../x", "a/b", "", "가", "a\n"):
            fails(b.snapshot, bad)
            fails(b.diff, bad, bad)
        route = f.route
        snap = {s: {} for s in linbox.SECTIONS}
        b.snapshot("a")
        snap["files"] = {"/tmp/\udcff": "1|1"}  # 깨진 이름도 저장·비교된다
        f.route = lambda a, d, o: ("snap", res(out=json.dumps(snap).encode())) if b"json.dump(" in (d or b"") else route(a, d, o)
        b.snapshot("b")
        assert "[files] +1 -0 ~0" in b.diff("a", "b")
        f.route = lambda a, d, o: ("snap", res(out=b'{"files": []}')) if b"json.dump(" in (d or b"") else route(a, d, o)
        assert "깨짐" in fails(b.snapshot, "c")


def test_repeat_contact():  # 같은 곳에 다시 접속한 것도 비교에 드러난다
    code = "import re\ncontacted, blocked" + (linbox.SNAP % "").split("\ncontacted, blocked")[1].split("\njson.dump(")[0]

    def snap(*hits):
        log = "".join("linbox-%s IN= OUT=eth0 SRC=192.168.5.15 DST=%s LEN=60 PROTO=TCP SPT=40000 DPT=%d WINDOW=1\n" % h for h in hits)
        ns = {"sh": lambda *a: "eth0: link up\n" + log, "OWN": "tcp 192.168.5.2:5555"}
        exec(code, ns)
        return {k: {a: str(b) for a, b in ns[k].items()} for k in ("contacted", "blocked")}
    own = [("try", "192.168.5.2", 5555), ("block", "192.168.5.2", 5555)]
    ok, no = [("try", "1.1.1.1", 443)], [("try", "10.0.0.9", 22), ("block", "10.0.0.9", 22)]
    first = snap(*own + ok + no)
    assert set(first["contacted"]) == {"tcp 1.1.1.1:443", "tcp 10.0.0.9:22"} and set(first["blocked"]) == {"tcp 10.0.0.9:22"}
    assert linbox.diff_summary(linbox.diff(first, snap(*own + ok + no))) == "변화 없음"
    assert linbox.diff_summary(linbox.diff(first, snap(*own + ok + no + own))) == "변화 없음"  # linbox 자신의 시험
    d = linbox.diff(first, snap(*own + ok + no + ok))
    assert d["contacted"]["changed"] == ["tcp 1.1.1.1:443"] and not d["blocked"]["changed"]
    d = linbox.diff(first, snap(*own + ok + no + no))
    assert d["contacted"]["changed"] == d["blocked"]["changed"] == ["tcp 10.0.0.9:22"]


SERVER = """
import sys, time
sys.path.insert(0, %r)
import linbox, test_linbox
from pathlib import Path
f = test_linbox.Fake()
slow = lambda *a: test_linbox.REAL_RUN(["/bin/sleep", "60"], timeout=60)
def run(argv, *a, **k):
    r = f(argv, *a, **k)
    if %r == f.stages[-1]:
        print("BUSY", file=sys.stderr, flush=True)
        slow()
    if argv[1:2] == ["delete"]:
        print("DELETED", file=sys.stderr, flush=True)
    return r
f.on_cmd = slow
linbox.HOME, linbox._run = Path(%r), run
sys.exit(linbox.main())
"""


def serve(slow_stage=None):
    home = tempfile.mkdtemp()
    p = subprocess.Popen([sys.executable, "-c", SERVER % (os.path.dirname(os.path.abspath(__file__)), slow_stage, home)],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def send(id, name, **a):
        p.stdin.write((json.dumps({"jsonrpc": "2.0", "id": id, "method": "tools/call", "params": {"name": name, "arguments": a}}) + "\n").encode())
        p.stdin.flush()
    send(1, "box_start")
    if not slow_stage:
        assert json.loads(p.stdout.readline())["result"]["isError"] is False
    return p, send, Path(home) / "boxes"


def test_disconnect():
    p, send, boxes = serve()
    assert len(linbox._records(boxes)) == 1
    p.stdin.write(b"not json\n")  # 깨진 줄에 서버(=상자)가 죽지 않는다
    p.stdin.flush()
    assert json.loads(p.stdout.readline())["error"]["code"] == -32700
    p.stdin.close()
    assert p.wait(20) == 0 and b"DELETED" in p.stderr.read() and not linbox._records(boxes)
    p, send, boxes = serve()  # 긴 명령 도중에 끊겨도
    send(2, "box_exec", command="sleep 60")
    p.stdin.close()
    t0 = time.time()
    p.wait(30)
    assert time.time() - t0 < 20 and b"DELETED" in p.stderr.read() and not linbox._records(boxes)


def test_sigterm():
    for stage in (None, "start", "nft"):  # 켜진 뒤, 켜는 도중
        p, send, boxes = serve(stage)
        if stage:
            while b"BUSY" not in p.stderr.readline():
                pass
        p.send_signal(signal.SIGTERM)
        assert p.wait(20) == 128 + signal.SIGTERM
        assert b"DELETED" in p.stderr.read() and not linbox._records(boxes), stage


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
            n += 1
    print("%d개 통과" % n)
