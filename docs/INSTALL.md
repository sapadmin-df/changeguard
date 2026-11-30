# changeguard 설치 가이드

> **v0.16+ 자동 온보딩** — 한 명령으로 끝납니다. v0.15 이하의 수동 단계는
> `docs/UPGRADING.md` 참조.

## 사전 조건

- [`gh` CLI](https://cli.github.com) 설치 + `gh auth login` 인증
- 대상 repo에 대한 write 권한 (collaborator 또는 admin)
- (선택) Anthropic API 키 — 없어도 결정론 검사는 동작
- (선택) Slack incoming webhook URL

## Step 1 — 자동 온보딩 (한 명령)

대상 repo 디렉터리 안에서:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/sapadmin-df/changeguard/main/scripts/bootstrap-consumer.sh)
```

(또는 사전에 `--dry-run` 으로 변경 내용 확인 후 실행)

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/sapadmin-df/changeguard/main/scripts/bootstrap-consumer.sh) --dry-run
```

스크립트가 수행하는 것:

1. `gh` 인증·git repo 여부 사전 체크
2. 대상 repo의 default branch 자동 감지 (`main` / `master` / `develop` 모두 지원)
3. changeguard `main` 의 최신 SHA fetch
4. 두 워크플로우 파일을 **5-10줄 reusable 호출 형태**로 생성
5. `verify-workflow-pins.sh` 로 SHA 고정 사후 검증
6. secrets 등록 안내 명령 출력 (값은 직접 입력)
7. PR 자동 생성

생성되는 워크플로우 파일 예시:

```yaml
# .github/workflows/pre-merge-review.yml (5-10줄)
name: pre-merge-review
on:
  push: { branches: [main] }
  pull_request: {}
jobs:
  review:
    uses: sapadmin-df/changeguard/.github/workflows/pre-merge-review.yml@<SHA>
    with:
      policy_sha: <SHA>                  # uses: 의 SHA와 같은 값 (필수)
      llm_model: ${{ vars.LLM_MODEL }}   # 선택 (v0.17+) — 비우면 정책 고정 기본 모델
    secrets:
      ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
      SLACK_WEBHOOK_URL: ${{ secrets.SLACK_WEBHOOK_URL }}
```

## Step 2 — secrets 등록 (사용자 직접)

bootstrap 스크립트가 출력한 명령을 실행 — *값은 prompt에서 직접 입력*하므로
shell history에 노출되지 않습니다:

```bash
gh secret set ANTHROPIC_API_KEY --repo <owner/repo>
gh secret set SLACK_WEBHOOK_URL --repo <owner/repo>   # 선택
```

API key 발급 위치:
- **Anthropic**: https://console.anthropic.com/settings/keys
- **Slack webhook**: https://api.slack.com/messaging/webhooks

미등록 시 동작:
- `ANTHROPIC_API_KEY` 없음 → LLM 분석 생략, 결정론 검사만 (advisory verdict)
- `SLACK_WEBHOOK_URL` 없음 → stdout에만 출력, 채널 알림 없음

## (선택) telemetry — changeguard 개선에 참여 (v0.18+, 기본 off)

분석이 필요한 실행(차단·advisory, 정적↔LLM 불일치, LLM 미가용 등)만 telemetry repo의
issue로 연결해, 판정 피드백과 사후 분석을 함께 한다. 켜지 않아도 모든 실행의 정규화
레코드는 artifact로 남는다.

```yaml
    with:
      telemetry: full                          # off | minimal | full
      # telemetry_repo: sapadmin-df-desk/changeguard-telemetry  # 기본값 — 운영자 private 접수함 (초대 필요)
      # telemetry_share_private: true            # private repo 소유자가 full 공유에 동의할 때만
    secrets:
      CHANGEGUARD_TELEMETRY_TOKEN: ${{ secrets.CHANGEGUARD_TELEMETRY_TOKEN }}
```

- 접수함 참여: 운영자에게 봇 계정 초대를 요청한다 (desk org 멤버 + repo read). 공개 repo를
  `telemetry_repo` 로 지정할 수도 있다.
- 토큰: 봇 계정의 fine-grained PAT (접수함 repo 하나, Issues 쓰기). 봇에 triage 이상을 주지 않는다 —
  유출 시 피드백 라벨을 조작할 수 있다 (REQUIREMENTS REQ-C.3-5)
- private 소비자는 자동으로 `minimal` (경로·문구 미포함). 소유자가 `telemetry_share_private: true`
  로 동의하면 `full`. 대상이 공개 repo면 동의해도 high/critical 상세는 싣지 않는다.
- 설정·피드백 방법·집계 질의: [FEEDBACK-LOOP.md](FEEDBACK-LOOP.md)

## (선택) 큰 변경·키 순환·미분석 판정 (v0.20+)

```yaml
    with:
      # coverage_gap: review        # 기본 — LLM이 다 보지 못한 범위가 있으면 '수동 검사 필요'로 차단
      # coverage_gap: advisory      # merge를 강제할 수 없는 repo(무료 org private 등) — 경고·사후 통보만
      # llm_map_budget_tokens: "2000000"   # 큰 변경에서 Haiku 입력 상한/실행 (비우면 기본, ≈ $0.20)
      # llm_worker_model: claude-haiku-5-5
    secrets:
      ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
      ANTHROPIC_API_KEYS_FALLBACK: ${{ secrets.ANTHROPIC_API_KEYS_FALLBACK }}   # 보조 키 (줄바꿈 구분)
```

- 보조 키 등록: `gh secret set ANTHROPIC_API_KEYS_FALLBACK --repo <owner/repo>` 후 키를 한 줄에 하나씩 입력.
  주 키가 만료(401)·권한(403)·과금(402·크레딧 소진)·한도(429 지속)로 실패할 때만 다음 키로 넘어간다.
  PR 코멘트에 `⚠ API 키 교체 n회`가 보이면 만료·한도를 확인한다.
- 비용은 입력 크기와 무관하게 예산에서 멈춘다. 예산을 넘는 부분은 PR 코멘트의 `미분석 파일` 펼침과
  artifact `review-record.json`(`llm.coverage`)에서 볼 수 있다.
- 적용 전 효과 확인: `python3 scripts/cg-simulate.py --repo <repo> --range <base>..<head>` (오프라인).

## 첫 push 후 확인

bootstrap이 만든 PR을 review·merge하면, 그 이후의 push/PR마다 게이트가 자동
실행됩니다.

- Actions 탭에서 `pre-merge-review` 잡이 보이는지
- block verdict면 Slack에 ALERT 도착하는지 (webhook 등록 시)
- PR 본문 상단에 verdict 요약 한 줄 prepend 되는지
- PR Files changed 탭의 라인 옆에 inline annotation 표시되는지

## 정책 자동 갱신 (watcher)

`policy-bump-watcher.yml` (옵션, bootstrap에서 함께 생성)이 매주 월요일 09:00 UTC
에 changeguard upstream `main` 최신 SHA를 폴링해 갱신 PR을 자동 생성합니다.
사람이 review·merge만 하면 됩니다 (자동 merge 안 함 — 정책 변경은 *명시적*).

수동 트리거:
```bash
gh workflow run policy-bump-watcher.yml --repo <owner/repo>
```

## 트러블슈팅

### "github.workflow_sha 가 비어있음"
reusable workflow를 `@<SHA>` 가 아닌 `@main`/`@master` 등 mutable ref로 호출.
supply chain 원칙 위반이라 즉시 실패. 호출자 측 `uses: ...@<40-hex-SHA>` 로 수정.

### "Policy SHA mismatch"
정책 repo의 ref가 호출 SHA와 다름. 가능한 원인:
- 정책 repo가 force-push로 SHA가 사라짐 → 정책 repo 관리자에게 문의
- 소비자 워크플로우의 `uses: ...@<SHA>` 오타

### "ANTHROPIC_API_KEY 미설정" meta finding
LLM 단계 생략 중. 정책상 결정론만 운영하려는 의도면 무시 가능. 운영 환경에서는
secret 등록 권장.

### Slack 알림이 안 옴
- `SLACK_WEBHOOK_URL` secret 등록 여부 확인
- `pass` verdict는 알림 안 보냄 (noise 방지 — block/advisory만)
- webhook URL 유효성: `curl -X POST -H 'Content-Type: application/json' -d '{"text":"test"}' <URL>`

### PR comment가 없음
- `pull-requests: write` 권한 필요 — reusable workflow가 이미 자동 설정. 호출자
  측 workflow에서 추가 조정 불필요.

## 정책 변경 절차 (정책 본부 운영자용)

소비자 측 가이드는 위로 충분. 정책 본부 운영자라면 `README.md` 의 "정책 변경
절차" + `docs/UPGRADING.md` 참조.
