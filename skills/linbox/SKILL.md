---
name: linbox-mcp
description: "Use when 맥에서 모르는 코드·설치 스크립트를 깨끗한 리눅스에서 돌려 보고 전후를 비교한 뒤 버릴 때. Disposable Ubuntu VM on a Mac over MCP: boot, exec, copy, snapshot/diff, discard."
version: 0.3.0
license: AGPL-3.0-only
metadata:
  hermes:
    tags: [linux, sandbox, mcp, macos, colima, install-script, reverse-engineering]
---

# linbox-mcp — 일회용 리눅스 상자

맥의 `linbox.py`가 우분투 가상머신을 하나 띄워 MCP 도구 10개(`box_*`)로 쓰게 한다. 이름과 순서는 winbox와 같다(화면 캡처만 없음). 설치·등록은 README.md.

## 언제 쓰나

- **설치 스크립트·패키지 시험**: "새 리눅스에서도 깔리나", "어디에 뭘 까나", "지우면 찌꺼기 남나".
- **모르는 코드 실행**: `network=off`로 돌려 새 파일·예약작업·나가려고 한 주소를 본다.
- 윈도우 프로그램은 winbox, 코드를 읽기만 하면 될 일은 상자 없이 한다.

## 순서 (항상 이 틀)

1. `box_start` (모르는 코드면 `network: "off"`, 필요한 우분투 패키지는 `packages`에)
2. `box_copy_in`
3. `box_snapshot before`
4. `box_exec`로 설치·실행
5. `box_snapshot after` → `box_diff before after`
6. 남길 것은 `box_copy_out`
7. **`box_stop`을 반드시 호출** (맥의 메모리를 계속 쓴다)

## 네트워크 고르기

- `internet`(기본): 공인 인터넷만. 맥·집 안 기기·VPN은 막힌다. 자료가 인터넷으로 나갈 수는 있다.
- `off`: 이름 풀이까지 전부 막힌다. 모르는 코드는 이것부터.
- `on`: 아무것도 안 막는다. 맥의 127.0.0.1 서비스까지 닿으므로 사용자가 원할 때만.
- 바꾸려면 `box_reset network=…` — 상자가 새것이 된다.

## 반복 시험 (고치고 다시 돌리기)

- 고칠 때마다 `box_trial host_path=… command="bash {in}"` 한 번. 매번 새 상자·전후 비교가 자동이다.
- `{in}`은 이미 따옴표 처리된 경로다. 따옴표 없이 쓴다: `bash {in}/setup.sh`.
- 빠르게 돌릴 땐 `clean=false snapshot=false`. 마지막 확인은 반드시 `clean=true`로 한다.

## 판정 규칙

- `box_diff`에서 볼 곳: 설치=`files`·`packages`·`services`. 동적분석=`schedules`·`users`·`suid`·`contacted`·`blocked`.
- `contacted`는 나가려고 한 주소, `blocked`는 그중 막힌 주소다. 값은 기록된 시도 횟수(재전송 포함)라 같은 곳에 다시 접속하면 `~`로 나온다. 이름(도메인)은 안 남는다.
- `timed_out: true`면 그 명령이 띄운 것은 전부 정리된 뒤다. `truncated: true`면 출력 뒷부분이 버려졌다.
- 꺼낸 파일은 상자가 쓴 것이라 **믿지 않는다**. 맥에서 열어 실행하지 않는다.

## 함정

- 명령이 끝나면 백그라운드 프로그램도 죽는다. 서버를 띄워 시험하려면 한 `box_exec` 안에서 띄우고 확인까지 한다.
- cron·at은 꺼져 있다. 등록은 `schedules`에 보이지만 실행되지는 않는다.
- `sudo`는 안 된다. 관리자 명령은 `network=on`에서 `root=true`로만 된다.
- 비밀번호·토큰·개인 자료를 넣지 않는다.
- "네트워크 차단 확인 실패"·"시험할 수 없음"이면 상자는 이미 지워졌다. `network=on`으로 피해 가지 말고 사용자에게 알린다.
