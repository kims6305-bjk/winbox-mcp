# winbox-mcp

![winbox-mcp](docs/images/cover.png)

> **EN:** A disposable Windows Sandbox MCP server over SSH — test Excel add-ins and installers, and dynamically analyze unknown .exe files (stdlib Python + PowerShell).

한국어 | [English](README.en.md)

> **TL;DR** — 무엇: SSH 한 줄로 붙는 일회용 Windows Sandbox MCP 서버로, 설치기·엑셀 애드인 시험과 모르는 exe의 동적 분석을 깨끗한 Windows에서 하고 끝나면 통째로 버린다(Python 표준 라이브러리 + PowerShell).
> 대상: 맥/리눅스의 AI 에이전트(Claude Code, Hermes, Codex CLI 등)로 Windows에서만 되는 확인을 하려는 사람.
> 핵심: 실제 Windows 11 샌드박스에서 부팅 11~13초(첫 부팅 72초), `box_exec` 왕복 약 1.5초, 설치 전후 비교로 심어 둔 3종을 모두 탐지했다 — 단, 샌드박스 탈출은 못 막으므로 진짜 악성코드 분석용은 아니다.
> 맥만 있다면: 같은 레포의 `linbox.py`가 일회용 우분투 상자를 맥 한 대에서 띄운다 — [linbox 절](#linbox--맥-한-대로-쓰는-리눅스-상자).

![winbox-mcp 한눈에 보기](docs/infographic.ko.png)

**SSH 한 줄로 붙는, 일회용 Windows 샌드박스 MCP 서버.**
엑셀 애드인·설치 프로그램 시험과 리버스 엔지니어링 실험(모르는 exe 실행)을 깨끗한 Windows에서 하고, 끝나면 통째로 버린다.

- Python 표준 라이브러리 + PowerShell만 사용. `pip install`, Node, npm 없음.
- 호스트 쪽에 포트를 열지 않는다. MCP 통신은 SSH 표준입출력, 호스트↔샌드박스는 공유 폴더 우편함 하나.
- 그래서 **네트워크를 끈 샌드박스에서도** 같은 도구가 그대로 동작한다.
- 윈도우 PC 없이 **맥 한 대로 리눅스 상자**를 쓰는 `linbox.py`도 들어 있다(아래 linbox 절).

```
 맥/리눅스 에이전트 ──ssh(-T)──▶ Windows 호스트: winbox.py (MCP)
                                    │ 공유 폴더 우편함 (mail\req.json → mail\res)
                                    ▼
                               Windows Sandbox: guest\agent.ps1
                               (네트워크 on/off, 종료 시 전부 삭제)
```

## 한눈에 보는 동작

<img src="docs/tour/tour.gif" alt="프로그램 시험용 일회용 컴퓨터 — AI가 깨끗한 Windows나 리눅스를 빌려 프로그램을 시험하고, 끝나면 버린다" width="960">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/tour/map-dark.png">
  <img src="docs/tour/map-light.png" alt="프로그램 시험용 일회용 컴퓨터 — AI가 깨끗한 Windows나 리눅스를 빌려 프로그램을 시험하고, 끝나면 버린다">
</picture>

## 언제 유용한가

| 이럴 때 | winbox로 하는 일 | 상태 |
|---|---|---|
| 만든 설치기·ZIP 배포본이 **남의 깨끗한 PC에서도** 되는지 | 매번 새 샌드박스에 `box_trial`로 설치 → 실패 원인 고치고 다시 | ✅ 바로 사용 |
| 설치기가 **어디에 뭘 깔고, 지운 뒤 뭐가 남는지** (폴더·레지스트리·예약작업·자동실행) | 설치 전후·제거 후 `box_snapshot` → `box_diff` | ✅ 실측 (심어 둔 3종 모두 탐지) |
| 출처가 애매한 exe·외부 도구를 **내 PC에 깔기 전에** 맛보기 | `network=off` 샌드박스에서 실행 → 연결 시도·DNS·자동실행 확인 | ✅ 바로 사용 |
| 맥/리눅스의 AI 에이전트가 **Windows에서만 되는 확인**을 해야 할 때 (PowerShell, 한국어 Windows 동작) | SSH 한 줄로 샌드박스에서 `box_exec` → 결과·화면 회수 | ✅ 바로 사용 |
| 모르는 코드·설치 스크립트를 **맥 한 대로, 깨끗한 리눅스에서** 돌려 보고 싶을 때 | `linbox.py`의 `box_trial` → 전후 비교 → 폐기 | ✅ 실측 (심어 둔 5종 모두 탐지) |
| 엑셀 애드인이 **엑셀 안에서 실제로 뜨는지** | 매번 Office 오프라인 설치 후 확인 | ⚠️ 미실측 (샌드박스에 Office 없음) |

**안 맞는 경우**: 진짜 악성코드 분석(샌드박스 탈출은 못 막는다 — 전용 분석 PC 사용), 버튼을 눌러 보는 UI 자동화(일부러 뺐다), 호스트 PC가 꺼져 있거나 콘솔에 로그인 안 된 상태.

## 준비물 (Windows 호스트)

1. Windows 10/11 **Pro·Enterprise·Education** (Home은 샌드박스 없음), 가상화 켜짐
2. `Windows 기능 켜기/끄기` → **Windows 샌드박스** 체크 → 재부팅
3. OpenSSH 서버 (Tailscale 등으로 원격 접속 가능하면 됨)
4. Python 3.9+ (`py -3`)
5. 맥/리눅스에서 `./install.sh <user>@<호스트>` — 호스트 홈의 `winbox-mcp`로 복사하고 자가검사까지 돌린다
6. 호스트 콘솔에 **로그인된 상태**여야 한다 — 샌드박스 창은 로그인된 데스크톱 세션에 뜬다. SSH로 불러도 winbox가 예약 작업(`schtasks /IT`)으로 그 세션에 띄워 준다.

맥에서 linbox만 쓸 거면 이 준비물 대신 `brew install colima`만 있으면 된다(아래 linbox 절).

## 에이전트에 붙이기

SSH 키 로그인이 되어 있어야 한다(비밀번호 프롬프트가 뜨면 MCP가 멈춘다). 아래 어느 쪽이든 결국 같은 한 줄이다:
`ssh -T -o BatchMode=yes <user>@<호스트> "py -3 winbox-mcp\winbox.py"`

**Claude Code — 플러그인** (MCP 서버 + 사용법 스킬이 같이 깔린다)

```
claude plugin marketplace add kims6305-bjk/winbox-mcp
claude plugin install winbox@winbox --config host=<user>@<호스트>
```

**Hermes** — `config.yaml`에 넣고, 사용법 스킬은 `skills/winbox`를 `~/.hermes/skills/`로 복사

```yaml
mcp_servers:
  winbox:
    command: ssh
    args: ["-T", "-o", "BatchMode=yes", "<user>@<호스트>", "py -3 winbox-mcp\\winbox.py"]
    timeout: 900
```

**Codex CLI**

```
codex mcp add winbox -- ssh -T -o BatchMode=yes <user>@<호스트> "py -3 winbox-mcp\winbox.py"
```

그 밖의 MCP 클라이언트도 `command: ssh`와 위 인자만 넣으면 된다.

## 도구 11개

| 도구 | 하는 일 |
|---|---|
| `box_start` | 깨끗한 샌드박스 부팅. `network: off`면 네트워크 어댑터 자체가 없음 |
| `box_status` | 켜져 있나, 꺼져 있으면 다른 에이전트가 쓰는 중인지 |
| `box_reset` | 지금 샌드박스를 버리고 새것으로 (자리는 놓지 않음) |
| `box_trial` | 반복 시험 1회: 새 샌드박스 → 스냅샷 → 파일 넣기 → 실행 → 스냅샷 → 비교 |
| `box_exec` | 샌드박스 안에서 PowerShell 실행 → 종료코드·stdout·stderr (시간 제한) |
| `box_copy_in` | 호스트 파일·폴더를 샌드박스 `C:\winbox\in`으로 (샌드박스 쪽 읽기 전용) |
| `box_copy_out` | 샌드박스 파일을 호스트로 꺼내기 |
| `box_screenshot` | 화면 PNG |
| `box_snapshot` | 파일·레지스트리·COM 등록·서비스·예약작업·프로세스·TCP 연결·DNS 기록 |
| `box_diff` | 두 스냅샷 비교 — 생긴 것/지워진 것/바뀐 것 |
| `box_stop` | 샌드박스 폐기. 산출물 폴더(`%LOCALAPPDATA%\winbox\runs\…`)는 남음 |

linbox는 `box_screenshot`을 뺀 같은 이름의 도구 10개를 쓴다(아래 linbox 절).

## 쓰는 법 — 대표 시나리오

### 1) 엑셀 애드인·설치기 시험 (깨끗한 PC에서 되나?)

```
box_start → box_snapshot before → box_copy_in setup.exe → box_exec "& C:\winbox\in\setup.exe /quiet"
→ box_snapshot installed → box_diff before installed      # 무엇을 어디에 깔았나 (AddIns·XLSTART·HKCU\Software\Microsoft\Office·CLSID)
→ (제거 실행) → box_snapshot removed → box_diff before removed   # 지운 뒤 찌꺼기
→ box_stop
```

샌드박스에는 **Office가 없다**. 엑셀 안에서 애드인이 실제로 뜨는지까지 보려면 매번 Office를 설치해야 한다
(Office 배포 도구로 호스트에 설치 원본을 한 번 받아 두고 `box_copy_in` → 오프라인 설치). 이 경로는 아직 실측 전이다.

### 2) 리버스 엔지니어링 실험 (모르는 exe가 실제로 뭘 하나?)

```
box_start network=off → box_snapshot before → box_copy_in sample.exe
→ box_exec "Start-Process C:\winbox\in\sample.exe; Start-Sleep 60"
→ box_snapshot after → box_diff before after   # 자동실행·서비스·예약작업·새 파일·연결 시도·DNS 조회
→ box_screenshot → box_stop
```

Procmon·x64dbg 같은 분석 도구는 샌드박스에 없다. 필요하면 포터블판을 `box_copy_in`으로 넣는다.

### 3) 고치고 다시 깔아 보기 (반복)

빌드를 고칠 때마다 `box_trial` 한 번이면 된다. 매번 깨끗한 샌드박스에서 시작하고, `{in}`은 넣은 파일 경로로 바뀐다.

```
box_trial host_path=C:\build\MyAddin command="& {in} /quiet"     # 1회차: 실패 → 고침
box_trial host_path=C:\build\MyAddin command="& {in} /quiet"     # 2회차: 새 샌드박스에서 다시
box_trial ... clean=false snapshot=false                          # 빨리 돌릴 땐 같은 샌드박스·스냅샷 생략
```

같은 이름의 파일·폴더를 다시 넣으면 덮어쓴다.

### 여러 에이전트가 같이 쓸 때

Windows 샌드박스는 호스트에 **한 대뿐**이다. 그래서 winbox는 호스트 전역 잠금(`%LOCALAPPDATA%\winbox\lock.json`)으로 자리를 나눈다.

- 누가 쓰는 중이면 `box_start`가 "다른 에이전트가 사용 중: <owner> (pid, 시작 시각)"으로 거절한다.
- `box_start wait_s=600`처럼 주면 자리가 날 때까지 줄을 선다.
- `owner`(또는 환경변수 `WINBOX_OWNER`)로 이름표를 단다. `box_status`가 지금 누가 쓰는지 알려 준다.
- 쓰던 winbox가 죽으면 잠금 주인이 없어진 것으로 보고 다음 사람이 넘겨받는다. 남은 샌드박스는 그때 치운다.

### 샌드박스 없이 배선만 시험

`WINBOX_LOCAL=1`이면 샌드박스 대신 **호스트에서** 에이전트를 직접 띄운다. SSH·MCP·우편함 배선 점검용이며 격리가 없으니
신뢰하는 명령만 쓴다. 이 모드에서 에이전트는 절대 컴퓨터를 끄지 않는다(종료 명령은 샌드박스 전용 계정 `WDAGUtilityAccount`에서만 실행).

## linbox — 맥 한 대로 쓰는 리눅스 상자

윈도우 PC 없이, 맥에서 모르는 코드·설치 스크립트를 깨끗한 우분투에서 돌려 보고 전후를 비교한 뒤 통째로 버린다. 같은 레포의 두 번째 MCP 서버(`linbox.py`)이고 도구 이름과 쓰는 순서는 winbox와 같다.

### 준비물 (맥)

1. Apple Silicon 맥 (인텔 맥·리눅스 호스트는 미확인)
2. `brew install colima` — 다른 곳에 깔았으면 `LINBOX_COLIMA`에 실행 파일 위치
3. Python 3.9+ (`pip install` 없음). 처음 켤 때는 가상머신 이미지를 내려받는다.

### 에이전트에 붙이기

**Claude Code**

```
claude mcp add linbox -- python3 /path/to/winbox-mcp/linbox.py
```

**Hermes** — `config.yaml`

```yaml
mcp_servers:
  linbox:
    command: python3
    args: ["/path/to/winbox-mcp/linbox.py"]
    timeout: 900
```

**Codex CLI**

```
codex mcp add linbox -- python3 /path/to/winbox-mcp/linbox.py
```

사용법 스킬은 `skills/linbox`에 있다.

### linbox 도구 10개

| 도구 | 하는 일 |
|---|---|
| `box_start` | 새 우분투 상자 부팅. `network`·`memory_gb`·`cpus`·`disk_gb`·`packages`(미리 깔 우분투 패키지) |
| `box_status` | 켜져 있나, 꺼져 있으면 다른 에이전트의 상자가 몇 개인지 |
| `box_reset` | 상자를 버리고 같은 설정으로 새것. 네트워크 단계도 여기서만 바꾼다 |
| `box_trial` | 반복 시험 1회: 새 상자 → 파일 넣기 → 스냅샷 → 실행 → 스냅샷 → 비교 |
| `box_exec` | 권한 없는 `box` 계정으로 bash 실행 → 종료코드·stdout·stderr (시간 제한, 각 1MB까지) |
| `box_copy_in` | 맥 파일·폴더를 상자 `/home/box/in`으로 복사 |
| `box_copy_out` | 상자 파일을 맥으로 꺼내기 (한 번에 500MB까지, 링크·장치 파일 제외) |
| `box_snapshot` | 파일·패키지·서비스·예약작업·계정·suid·프로세스·열린 포트·나가려고 한 곳·막힌 곳 |
| `box_diff` | 두 스냅샷 비교 — 생긴 것/지워진 것/바뀐 것(같은 주소에 다시 접속한 것도 `~`로 나온다) |
| `box_stop` | 상자 폐기. 산출물 폴더(`~/.linbox/runs/…/out`)는 남음 |

### 네트워크 3단계

| `network` | 되는 것 | 막히는 것 |
|---|---|---|
| `internet` (기본) | 공인 인터넷, 이름 풀이 | 맥, 집 안 기기, VPN, 클라우드 메타데이터 주소, IPv6 |
| `off` | 상자 안 루프백 | 나머지 전부 (이름 풀이 포함) |
| `on` | 전부 — 맥의 127.0.0.1 서비스와 집 안 기기까지 | 없음 |

`box_start`는 상자 안에서 맥에 실제로 붙어 보고, 차단 전에는 닿고 차단 뒤에는 안 닿을 때만 성공한다. 닿거나 시험을 못 하면 상자를 지우고 오류를 낸다. 관리자 명령(`root=true`)은 차단을 풀 수 있어서 `on`에서만 된다.

### 쓰는 법

```
box_trial host_path=/path/to/install.sh command="bash {in}"                    # 새 상자에서 실행 + 전후 비교
box_trial host_path=/path/to/project command="cd {in} && make" network=off     # 인터넷도 없이
box_start packages=["git","nodejs"] → box_copy_in → box_exec → box_copy_out → box_stop
```

`{in}`은 이미 따옴표 처리된 경로라 공백·따옴표가 있는 이름도 안전하다. 따옴표 없이 `{in}/setup.sh`처럼 쓴다. 명령이 끝나면 그 명령이 띄운 백그라운드 프로그램도 정리되고, cron·at은 등록만 되고 실행되지 않는다.

동시에 켤 수 있는 상자는 2개(`LINBOX_MAX`), 저장 위치는 `~/.linbox`(`LINBOX_HOME`)다. 연결이 끊기면 상자를 지우고, 강제 종료로 남은 상자는 다음 `box_start`가 치운다. linbox가 만들지 않은 colima 프로필은 건드리지 않는다.

### 한계

- 가상머신 탈출은 못 막는다. 진짜 악성코드 분석용이 아니다.
- `internet`에서는 상자 안 자료가 인터넷으로 나갈 수 있다. 비밀번호·토큰을 넣지 않는다.
- 상자 안에서 관리자 권한을 얻는 취약점이 쓰이면 네트워크 차단도 풀릴 수 있다.
- 맥 사용자 이름이 상자 안에서 보인다(접속 계정 이름).
- 우분투 전용이다. 화면 캡처는 없다.

### linbox 실측

맥미니 M4(16GB)·macOS 27.3·colima 0.10.3에서 **진짜 가상머신**으로 확인한 것(v0.3.0):

- 부팅: 차단 시험까지 26~36초. 우분투 패키지를 미리 깔면 더 걸린다(git·build-essential 약 50초). 맨 처음 이미지를 내려받는 시간은 재지 않았다.
- `box_exec` 왕복: 약 0.15초. 한글 출력·종료코드·300KB짜리 명령·시간초과 정상, 포크 폭탄과 떼어 낸 자식도 시간이 되면 남지 않았다.
- 스냅샷 1장: 약 0.5초(파일 약 1만 4천 개). 아무것도 안 하고 두 번 찍으면 거의 조용하고, 심어 둔 새 파일·사용자 서비스·suid 파일·막힌 접속·성공한 접속을 모두 잡았다.
- 네트워크 3단계: `internet`은 맥(127.0.0.1에만 연 서비스 포함)·공유기 대역·VPN 기기·메타데이터 주소가 막히고 공인 인터넷만 됐다. `off`는 이름 풀이까지 막혔고, `on`은 맥에 닿았다(대조군). 차단 규칙을 일부러 망가뜨린 사본은 켜지기를 거부했다.
- 정리: 부팅 도중 종료, 명령 도중 연결 끊김, 강제 종료 뒤 다음 시작에서 상자가 모두 지워졌고 다른 colima 프로필은 그대로였다.

**아직 실측 전**: 1시간 넘게 켜 두기, 인텔 맥·리눅스 호스트.

## 보안 메모

- 샌드박스는 Hyper-V로 분리된 별도 커널이고, 닫으면 안의 모든 것이 지워진다.
- 클립보드·마이크·카메라·프린터 연결은 꺼져 있다.
- 호스트와 공유하는 폴더는 3개뿐: `tools`(읽기 전용), `in`(읽기 전용), `mail`(읽고 쓰기).
- `mail` 폴더는 샌드박스 안에서 쓸 수 있으니 꺼내온 결과물은 **믿지 않는 자료**로 다룬다. winbox는 거기서 JSON·PNG를 읽기만 하고 실행하지 않는다.
- 에이전트는 30분 동안 요청이 없으면 샌드박스를 스스로 끈다. MCP 연결이 정상 종료되면 바로 정리하고, 강제로 끊긴 경우는 이 30분 유휴 종료에 맡긴다.
- 샌드박스 탈출 취약점까지 막아 주지는 않는다. 진짜 악성코드 분석은 전용 분석 PC를 쓴다.
- linbox: 맥 폴더를 공유하지 않고 상자의 포트도 맥에 열지 않는다. 명령은 sudo가 안 되는 계정으로 돌고, 네트워크 차단을 확인하지 못하면 상자를 켜지 않는다.
- linbox: 꺼내온 것은 보통 파일·폴더만, 실행 권한 없이 저장한다. 그래도 **믿지 않는 자료**로 다룬다.

## 실측 메모 (v0.2.2)

맥 → Tailscale SSH → Windows 11 호스트(24H2, 26100 샌드박스)에서 **진짜 Windows 샌드박스**로 확인한 것:

- 부팅: 기능 켠 뒤 첫 부팅 72초, 이후 11~13초.
- `box_exec` 왕복 약 1.5초(대부분 PowerShell 기동 시간). 한글 출력·종료코드·stderr·시간초과 정상, 계정은 `WDAGUtilityAccount`.
- `network=off`: 네트워크 어댑터 0개, 외부 접속 실패 확인.
- 빈 샌드박스 스냅샷: 1장 약 3MB·약 17초(파일 4,494개·레지스트리 6,121값). 실사용 PC(219MB·4분)보다 훨씬 작다.
- 설치 전후 비교: 심어 둔 애드인(`AddIns\winbox-test.xlam`), 엑셀 자동로드(`Excel\Options\OPEN`), 예약작업(`\wbtest`)을 모두 잡았다.
- 화면 캡처: 샌드박스 바탕화면이 정상으로 찍힌다(2032×1111).
- 두 에이전트 동시 접속(로컬 모드): A가 쓰는 동안 B는 즉시 거절, `wait_s`로 줄 선 B는 A가 놓은 직후 자리를 받았다.

### 실측으로 찾아 고친 것

- **샌드박스 공유 폴더는 새 파일 이름을 늦게 보여 준다.** 호스트가 새로 만든 파일은 샌드박스 안에서 약 20초 주기로만 나타나지만, 이미 있는 파일의 내용 변경은 0.4초 안에 보였다. 그래서 요청은 새 파일 대신 `req.json` 한 개를 덮어써서 보낸다(왕복 20초 → 1.5초). `box_copy_in`은 샌드박스 쪽에서 파일이 실제로 보일 때까지 기다린 뒤 돌아온다.
- 한국어 Windows에서 `tasklist` 출력 디코딩이 깨져 잠금 확인이 죽던 문제.
- **"네트워크 서버에 너무 많은 세션이 설정되어 있습니다"** 창이 뜨며 부팅이 안 되던 문제. 샌드박스 창을 죽여도 VM은 계속 살아 있었고, 그 상태에서 새 샌드박스를 띄우면 이 창이 뜬다. 이제 종료 때 VM을 `hcsdiag kill`로 직접 끄고 완전히 내려갈 때까지 기다린다. 쓰던 에이전트가 강제종료돼도 다음 에이전트가 13초 만에 넘겨받고, `box_reset`은 30초에서 13초로 줄었다. (`hcsdiag`는 관리자 권한이 필요해서 SSH 계정이 관리자가 아니면 남은 VM을 직접 정리해야 한다.)

**아직 실측 전**: 샌드박스 안에 Office를 깔아 엑셀에서 애드인이 실제로 뜨는지, Codex 등록.

## 원본 계열 도구보다 작은 이유

비슷한 공개 도구들은 Windows 앱 개발자용이라 MSIX 패키지, 런타임 자동 설치, 화면 녹화, UI 자동화, 다른 에이전트용 포장 여러 벌을 함께 싣는다.
winbox는 **애드인·설치기 시험**과 **동적 분석** 두 용도만 본다. 대신 그 두 용도에 필요한 것 — 설치 전후 비교, 반복 시험, 여러 에이전트 줄 서기 — 은 넣었다.

## 일부러 뺀 것

UI 자동화(버튼 찾아 누르기), 화면 녹화, MSIX 앱, 런타임 자동 설치. 엑셀 화면을 직접 눌러 봐야 할 때 UI 자동화부터 붙인다.

## 시험

```
python3 test_winbox.py                                       # 어디서나 (설정 생성·비교·잠금·MCP 응답)
python3 test_linbox.py                                       # 맥·리눅스 (가짜 실행기: 네트워크 규칙·정리·악성 묶음)
WINBOX_HOST=<user>@<호스트> python3 mcp_probe.py local < steps.json   # SSH 너머 실제 왕복 (WINBOX_LOCAL)
```

## Glama

[![winbox-mcp MCP server](https://glama.ai/mcp/servers/kims6305-bjk/winbox-mcp/badges/card.svg)](https://glama.ai/mcp/servers/kims6305-bjk/winbox-mcp)

This server is listed on [Glama](https://glama.ai/mcp/servers/kims6305-bjk/winbox-mcp). There you can browse its tools, check its quality score, and try it online with [MCP Inspector](https://glama.ai/mcp/inspector) before installing.

## FAQ

### 맥에서 AI 에이전트가 Windows 샌드박스를 쓰게 하려면?
Windows 10/11 Pro·Enterprise·Education 호스트에 Windows 샌드박스·OpenSSH 서버·Python 3.9+를 준비하고 `./install.sh <user>@<호스트>`로 설치한다. 그다음 MCP 클라이언트에 `ssh -T -o BatchMode=yes <user>@<호스트> "py -3 winbox-mcp\winbox.py"`를 서버 명령으로 등록한다.

### 설치 프로그램이 무엇을 깔고 무엇을 남기는지 알 수 있나?
설치 전후와 제거 후에 `box_snapshot`을 찍고 `box_diff`로 비교하면 파일·레지스트리·COM 등록·서비스·예약작업 변화가 나온다. `box_trial`은 새 샌드박스에서 이 과정을 한 번에 돌린다.

### Windows Home에서도 되나?
안 된다. Home 에디션에는 Windows 샌드박스가 없다.

### 윈도우 PC 없이 맥만으로 쓸 수 있나?
리눅스에서 되는 일이면 된다. `brew install colima` 뒤 `claude mcp add linbox -- python3 /path/to/winbox-mcp/linbox.py`로 등록한다. 윈도우 프로그램은 winbox가 필요하다.

### linbox 상자 안의 코드가 내 맥을 건드릴 수 있나?
기본(`internet`)과 `off`에서는 맥 폴더가 안 보이고 맥으로 가는 네트워크도 막힌다. `on`에서는 맥의 서비스에 닿는다. 가상머신 탈출 취약점은 막지 못한다.

## 라이선스

AGPL-3.0 — [LICENSE](LICENSE)·[NOTICE](NOTICE) 참고. 상업 이용을 포함해 자유롭게 쓰고 고치고 재배포할 수 있지만, 고친 버전은 (네트워크 서비스로만 돌려도) 소스를 AGPL-3.0으로 공개해야 합니다.
