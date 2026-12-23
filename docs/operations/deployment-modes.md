# 배포 방식 개요

**기준:** 실제 스크립트·워크플로우. 문서는 실행 방식과 일치하도록 유지한다.
**최종 갱신:** 2026-09-12

---

## 배포 시점과 사용자 연속성

호환 가능한 패치는 기존 검증을 마친 뒤 release owner가 신속히 반영한다.
모든 배포를 새벽 04시까지 기다리는 전역 규칙은 없다. 과거 장애 대응 때 정한
시간 약속, 자동화의 재개 시간, 정기 감사·정리 스케줄을 배포 허용 시간으로
일반화하지 않는다. 현재 변경에 명시적으로 적용되는 HOLD나 변경 창은 그 소유자,
범위, 해제 조건을 확인하며, 현재 사용자 지시로 바뀐 시간 정책을 오래된 메모로
되돌리지 않는다.

신속 반영은 게이트 생략이 아니다. exact 후보의 CI와 변경별 성공 이용 증거,
backend development→격리 preprod→임시 인스턴스 종료, frontend 동일 artifact의
development-canary와 tenant/user cleanup zero, 플랫폼 승인·공유 잠금·rollback
준비를 그대로 충족해야 한다. 전환 중인 IAM/SSM 검증 같은 기술적 HOLD는 시간을
앞당긴다는 이유로 해제하지 않는다.

무중단 판정에는 API health 외에 다음 사용자 연속성도 포함한다.

검증 범위는 후보가 바꾸거나 노출시키는 경계에 맞춘다. 동일 입력·후보에 적용되는
기존 통과 증거는 재사용한다. 기존 frontend 오류 복구의 정적 후보가 있다는 사실만으로
독립적인 backend 조회 수정이나 모든 배포를 HOLD하지 않는다. 기존 결함, 후보의
노출 조건, 실제 중단 재현을 구분해 영향이 있는 release owner에게 판정을 맡긴다.

- 구·신 API/DB와 이미 열린 frontend가 함께 동작한다. migration은 expand/contract
  경계를 지키고 기존 인스턴스는 대체 인스턴스가 healthy해질 때까지 유지한다.
- 활성 영상 재생, 입력 중인 성적·출결·과제, 파일 업로드를 강제 새로고침이나
  세션 초기화로 중단하지 않는다. 버전 알림뿐 아니라 chunk 오류 복구 경로도
  실제 영향 범위에서 검증한다. ALB green이나 version.json 일치만으로 추정하지 않는다.
- 자동 QA는 격리 개발환경에서 수행하고 외부 메시지 발송 0과 잔여 tenant/user 0을
  확인한다. 실발송은 별도로 명시 배정된 메시징 검증의 정확한 대상·템플릿 계약만 따른다.
- 배포 후 exact revision, 주요 성공 경로와 reload/후속 화면, 관련 viewport를 확인한다.
  실패하면 소유 workflow의 중단·rollback·재검증 절차를 적용한다.

비호환 변경, 파괴적 데이터 작업, 활성 사용자 중단 위험을 해소하지 못한 후보만
구체적인 사유와 별도 변경 창을 지정한다. 시각이 새벽이라는 사실 자체는 안전
증거가 아니다. 동시에 여러 작업이 배포하지 않고
[동시 작업 계약](concurrent-codex-sessions.md)의 단일 release 소유권을 유지한다.

API를 바꾸는 릴리스는 개발·격리 preprod 검증 뒤 `run-migrations`의
`production` environment에서 운영 전환을 한 번 더 확인한다. 앞선 공유 잠금
승인은 이 뒤의 승인을 대신하지 않는다. 호환 후보는 release owner가 현재 검증을
읽고 같은 배포 지시 범위에서 공식 API로 즉시 승인한다. 별도 사용자 재확인이나
고정 시각 대기는 없다. 혼재 쓰기 충돌이 확인된 후보는 이 지점에서 정확한 영향
범위의 유입 제한·진행 중 작업 완료·복구 절차를 준비한 후에만 전환한다.
관측·rollback 계획만 세웠거나 변경 창에 이름만 붙인 상태는 충돌 방지 증거가 아니다.
운영 전환 확인 전에는 production migration과 그에 의존하는 API/worker 교체가
진행되지 않으며, 개발 검증이나 임시 preprod 정리를 이 승인 뒤로 미루지 않는다.

### 계정 잠금 순서 변경의 일회성 전환

`account_write_cutover.py`는 기존 성공 manifest의 API/AI/Tools **각 이미지 tag의
source**가 계정·claim 전환 기준 commit을 포함하는지 판정한다. 이미 모두 포함한
호환 릴리스에는 제한을 열지 않는다. manifest 최상위 SHA만으로 오래된 재사용
이미지의 호환성을 추정하지 않는다. 수신 권한 오류를 빈 큐로 오인하지 않는
ReceiveMessage backoff 수정은 이전 운영 워커에 먼저 정상 배포되어 있어야 한다.

전환이 필요한 후보만 post-preprod 승인 뒤 동일 GitHub run의 공유 잠금 안에서
정확한 계정 변경 HTTP action에 ALB 503 응답을 적용하고 AI/Tools 두 큐의
ReceiveMessage를 일시 제한한다. 일반 조회·로그인·학습·성적·출결·영상 재생과
메시징 큐는 유지한다. 계정 생성·수정·삭제·복원·가입 승인·비밀번호 변경/복구는
잠시 재시도가 필요하다. account-recovery dispatch는 본문 mode를 ALB가 구분할 수
없으므로 해당 POST의 아이디 찾기도 이 범위에 포함한다. broad 학생 경로 wildcard,
테넌트 maintenance flag, 큐 purge/강제 실패는 사용하지 않는다.

이미 통과한 HTTP 요청은 이전 API에서 완료되고 새 account 요청은 계속 제한한다.
스키마 변경 없는 이 전환에서 별도 HTTP in-flight ledger를 추가하지 않는다.
워커는 새 수신 거부 이후의 실제 single-loop backoff·실행 상태·이미지와 진행 작업
완료를 확인한다. 큐 approximate 0만으로 drain을 통과시키지 않는다. 기존 healthy
rolling 후 이전 API/변경 워커의 퇴역과 전체 후보 런타임을 확인한 뒤에만 제한을
해제한다. SendMessage/DeleteMessage/ChangeMessageVisibility와 종단 처리는 유지한다.

계획은 첫 mutation 전에 artifact와 기존 deployment lock item에 저장한다. 열린
`accountWindow`는 동일 잠금을 pin하며 일반 renew가 이를 만료시키거나 release가
삭제할 수 없다. `close-account-window`는 일부 open 실패에도 실행하며, 변경 전
전체 이전 런타임 또는 검증된 전체 후보 런타임일 때만 **해당 run의** rule/Sid를
복구한다. 현재 인스턴스뿐 아니라 각 ASG가 다음 인스턴스에 적용할 Launch Template
버전과 immutable 이미지도 선택한 복구 런타임과 일치해야 한다. 기존 인스턴스만
이전 이미지이고 다음 실행 설정이 후보 이미지인 상태에서는 제한을 풀지 않는다.
혼재·다른 작업의 정책 변경·불명확한 결과는 덮어쓰지 않는다. 실제
복구 readback 뒤 pin을 해제하고 성공 manifest를 승격한다. 취소/runner 종료가
finally 실행을 보장하지 않으므로 미복구 창은 성공으로 기록하지 않는다.

[SQS 정책은 변경 뒤 최대 60초 동안 이전 값이 보일 수 있으므로](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_SetQueueAttributes.html), 적용·최종 확인·복원은
최대 90초 안에서 방금 읽은 이전 정책과 정확한 기대 정책만 기다린다. 다른 Sid나
권한 변경, 잠금 소유권 상실은 반영 지연으로 취급하지 않는다. 정책 확인 뒤 실제
워커의 새 backoff 관측도 여전히 필요하다. Docker 프로세스 관측은 운영 호스트에서
지원되는 기본 `docker top <container>`를 사용하고, 실제 워커 loop가 하나인지 검증한다.

자동 복구까지 실패한 종료 run은 `account_write_cutover_recovery.py`의 별도 수동
복구 경로로 처리한다. `plan`은 변경 없이 확인하고, `apply-close`만 제한을 복원한다.
저장된 계획의 `--plan`, 원래 run의 `--owner`와 `--source`를 그대로 지정한다.
도구는 운영 source freshness 검사로 최신 clean main과 성공 manifest ancestry를
검증하고, 공식 GitHub API로 원래 run/attempt/source, 배포 workflow, 종료 상태와
기록된 production 승인을 확인한다. 기존 인증의 정확한 AWS 계정·주체와 저장된
잠금/계획도 일치해야 한다. 원래 CI 환경값을 위장하거나 잠금 owner를 새 run으로
바꾸지 않는다. 전체 이전 또는 후보 런타임, 다음 ASG 실행 이미지, ALB 건강 상태를
정상 close와 동일하게 확인한 후 해당 run의 rule/Sid만 복원한다. 복원 readback과
창 제거가 끝나야 소유 잠금을 조건부 해제한다. 실패하면 보호 상태를 유지하고,
복구는 후보의 운영 배포 성공을 대신하지 않는다.
창은 이미 복원됐지만 잠금 삭제만 실패한 재시도는 같은 row의 `accountRecovery`
증거로 원래 계획과 이전 fleet을 다시 검증한다. 이 증거는 정확한 원래 창의 CAS로만
저장하며 다른 복구 증거를 덮어쓰지 않는다. 최종 잠금 삭제와 함께 제거한다.
현재 GitHub 승인 이력은 run 단위이므로 이 도구는 승인 귀속을 증명할 수 있는
최초 attempt만 지원하며, 재실행 attempt에 이전 승인을 임의로 적용하지 않는다.

## 0. 프론트엔드 배포

프론트엔드(`frontend/` 레포)와 백엔드는 별도 파이프라인을 사용하며 상시 개발 호스트를 공유한다.
양쪽 실행자는 병합·재실행 직전에 상대 저장소의 main 실행과 실사용 검사 상태를 확인한다.
개발 호스트를 교체하기 전에는 [공유 순서와 중단 복구](persistent-development-runtime.md#화면-실사용-검사와-서버-교체-순서)를 따른다.

| 항목 | 내용 |
|------|------|
| **트리거** | `git push origin main` (frontend 레포) |
| **배포 대상** | GitHub Actions가 검증한 bundle을 Wrangler direct upload로 Cloudflare Pages에 배포 |
| **스크립트** | backend 배포 스크립트로 프론트를 배포하지 않는다. |

---

## 1. 백엔드 배포 구조

- **이미지 빌드·ECR 푸시:** GitHub Actions만 수행 (`.github/workflows/v1-build-and-push-latest.yml`). 로컬/EC2 빌드 금지.
- **API 서버 반영 경로:**

| 경로 | 트리거 | 서버 반영 방식 | 속도 |
|------|--------|----------------|------|
| **CI 자동 배포** | main push → GitHub Actions | build-and-push → 상시 격리 development(실사용 smoke) → 임시 격리 preprod(전용 DB migration+health) → 운영 migration → deploy-api/messaging/ai/tools/video → verify-deployment | ~20~40분 |
| **수동 인프라 수렴** | clean·최신 `main`에서 `pwsh scripts/v1/deploy.ps1 -AwsProfile <approved-operator>` | 검증·승격된 digest → persistent development → 격리 preprod → 운영 env 승격 → API/worker/Batch/EventBridge/ALB 반영 | 30~45분 |

- **env·이미지 소스:** 운영은 SSM `/academy/api/env` → `/opt/api.env`, development는 버전 고정 `/academy/api/development/env`·`/academy/workers/development/env`, `academy_api_development` DB와 개발 전용 큐/R2를 사용한다. 일반 강의용 development Video Batch는 아직 활성화하지 않으므로 두 env의 `VIDEO_BATCH_JOB_QUEUE`·`VIDEO_BATCH_JOB_DEFINITION`은 빈 값으로 강제해 운영 Batch 제출을 실패 폐쇄한다. preprod는 릴리스마다 운영 env에서 새 Advanced SecureString 버전을 만들되 `/academy/api/preprod/db-credentials`의 전용 `academy_api_preprod_app` 역할로 DB 사용자·비밀번호를 교체한다. 동시에 Django·tenant-binding secret을 preprod 전용으로 파생하고 SOLAPI, Toss/billing, Gemini를 포함한 외부 AI, VAPID, 정적 AWS credential을 제거한다. CDN playback은 `/academy/r2/preprod/credentials`의 production key와 다른 bucket-scoped read-only R2 key로만 검증한다. 이미지는 완전 성공 `docs/reports/release-manifest.latest.json`의 digest만 사용한다.
- **숙제 호환 영상:** 별도 `HOMEWORK_PREVIEW_BATCH_*` 설정과 격리 Fargate queue를 사용한다. 일반 `VIDEO_BATCH_*`와 운영 queue fallback을 활성화하지 않는다. 후보 영상의 실제 변환·프레임 디코딩·cleanup0 게이트는 [상시 개발 런타임](persistent-development-runtime.md#숙제-호환-영상-전용-development-batch)이 소유한다.
- **API 역할 불변조건:** `/academy/api/env`의 `DJANGO_SETTINGS_MODULE`은 `apps.api.config.settings.prod`, `/academy/workers/env`는 `apps.api.config.settings.worker`여야 한다. 누락·교차 오염·API env 조회 실패 시 배포를 중단하며 workers env에서 API env를 합성하지 않는다.
- **격리 불변조건:** development와 preprod EC2는 운영 ASG/ALB에 등록하지 않는다. development는 inbound 없는 전용 보안그룹·instance profile·DB/큐/R2를 사용한다. preprod는 전용 instance profile, 정확한 SSM parameter version·릴리스 ID, 별도 DB·전용 DB 역할을 사용하며 그 역할의 운영 DB `CONNECT`가 거부되는지 실연결로 증명한다.

---

## 2. CI 자동 배포 (push=서버 반영)

표준 `tests/` 디렉터리·`tests.py`만 바꾼 push는 제품 배포를 시작하지 않는다.
이 경계는 push 필터뿐 아니라 각 이미지의 마지막 성공 source부터 누적한 diff와
공통 변경 판정에도 적용한다. 따라서 이후 제품 변경이 과거 테스트 수정을 다시
이미지 변경으로 계산하지 않는다. 테스트와 제품 코드가 함께 바뀌면 제품 코드의
영향을 그대로 배포하고, Required Quality Gate는 테스트 전용 PR에도 유지한다.

공통 앱 코드(`academy/`, `libs/` 등) 변경은 다섯 runtime을 모두 빌드하지만,
앱 소스를 포함하지 않는 `academy-base`까지 다시 컴파일하지 않는다. base Dockerfile,
native 보안 빌드, 공통 requirements/constraints, `.dockerignore`가 변경되면 기존대로
base와 모든 consumer를 재빌드하고 APT 보안 패키지를 갱신한다. 재사용은 대기열 이후
캡처한 성공 manifest의 exact digest/source tag와 ECR identity가 일치할 때만 가능하다.
확인된 이미지/저장소 부재만 정식 전체 빌드로 복구하며 권한·통신·정합성 오류는 중단한다.
재사용 이미지를 포함한 여섯 후보는 모두 완료 scan과 현재 exact Critical/High 정책을
통과해야 한다. 개발·격리 preprod·승인·rolling·후검증 순서는 줄이지 않는다.
상세 변경 경계와 검증은 [배포 아키텍처](../infrastructure/deployment-architecture.md#3-selective-build-logic)를 따른다.

main에 push하면 아래 후보 검증 절차를 시작한다. 모든 필수 gate와 승인을 통과한 경우에만 운영에 반영한다:

1. GitHub Actions `v1-build-and-push-latest.yml` 트리거
2. 직전 운영 릴리스와 대기열이 끝난 뒤 `origin/main`에서 그 릴리스가 승격한 성공 manifest를 캡처해 run 전용 artifact로 고정한다. 따라서 push 시점 checkout에 들어 있던 오래된 manifest 때문에 불필요한 전체 이미지 재빌드가 발생하지 않으며, 변경 감지·base 재사용·후보 조립은 모두 같은 캡처본을 사용한다. 캡처본이 없거나 완전 성공 형식이 아니면 선택 빌드로 추정하지 않고 실패 폐쇄한다. 이어 lint, expand/contract migration guard와 smoke가 통과한 뒤 base digest를 먼저 빌드/해결한다. 자동 push의 migration guard도 같은 성공 manifest의 `gitSha`부터 누적 변경을 검사하므로 실패한 릴리스 뒤 새 push에서 contract migration이 빠지지 않는다. guard는 같은 app의 이전 migration까지 역추적해 다른 옵션이 동일한 `CharField.max_length` 증가만 expand-safe로 인정한다. 길이 축소, 옵션 변경, 과거 필드 상태를 증명할 수 없는 `AlterField`는 계속 contract로 실패 폐쇄한다. PR 품질 게이트는 `ACADEMY_MIGRATION_PHASE = "contract"`와 구체적인 `ACADEMY_MIGRATION_REASON`이 있는 변경을 검토할 수 있지만 DB를 변경하지 않는다. 병합 뒤 일반 main push는 같은 contract migration을 계속 실패 폐쇄하며, 선행 expand 배포 완료 또는 구버전 API 호환성이 증명된 정확한 main SHA만 `workflow_dispatch`의 `allow_contract_migrations=true`로 실행할 수 있다. 변경 감지 결과에 따라 필요한 API, Video, Messaging, AI, Tools linux/arm64 이미지는 격리 matrix runner에서 병렬 빌드해 ECR run-unique `:sha-*` 후보로 푸시하고, 단일 fan-in job이 여섯 digest를 정확히 조립한다. 각 worker Dockerfile은 실제 entrypoint import를 build-time에 검증한다. 모든 ECR repo는 scan-on-push이며 재사용 digest도 scan 결과가 없으면 명시적으로 scan을 시작한다. 여섯 후보 모두 COMPLETE scan과 현재 exact Critical/High 정책을 통과해야 한다. 현재 exact·기한부 GCC 정책과 그 외 High 0 조건은 container-image-security.md 및 ecr-high-risk-baseline.json을 따른다. 완료되지 않은 scan과 승인되지 않은 Critical 또는 High가 있으면 development·preprod·운영 승격을 중단한다. 예외의 정확한 범위와 유효 기간은 [container-image-security.md](container-image-security.md) 및 실행 gate의 계약을 따른다. `:latest`는 이 시점에 움직이지 않는다.
3. `verify-api-development` job → API/Tools 변경 여부와 무관하게 모든 release candidate에서 같은 manifest의 API/Tools digest를 상시 격리 development에 blue/green 방식으로 배포한다. 전용 DB migration, 운영 DB·R2 접근 거부, 개발 큐/R2/Redis, `/healthz`, `/health`, 이미지 identity와 합성 XLSX/PPT/R2 실사용 smoke가 모두 통과해야 candidate를 active로 승격한다.
4. `verify-api-preprod` job → development를 통과한 API digest로 릴리스 고정 env 버전을 만들고 임시 격리 EC2 1대를 기동해 별도 DB에 migration을 적용한다. prod settings, DB 이름·전용 역할, 운영 DB CONNECT 거부, env version·release ID, `/healthz`, DB 포함 `/health`, 실제 CDN chain을 모두 확인한 뒤 종료한다.
5. preprod 성공 후에만 `run-migrations`가 운영 DB migration을 실행한다.
6. 모든 `deploy-api`, `deploy-messaging`, `deploy-ai`, `deploy-tools`, `deploy-video` job은 같은 development·preprod 성공 결과를 공통 선행조건으로 사용한다. API는 추가로 Tools refresh와 Video Batch 정의 등록 및 각각의 이미지 digest 확인이 끝나기를 기다린다. 변경이 없어 해당 job이 생략된 경우에는 그대로 진행하며, 선택된 작업이 실패·취소되면 API 교체도 중단한다. 새 작업을 구버전 작업자가 받는 전환 구간을 막기 위한 순서이다.
7. API Launch Template pin과 ASG rolling refresh를 실행한다. API refresh는
   `MinHealthyPercentage=100`, `MaxHealthyPercentage=200`으로 후보를 먼저
   기동하며 `min`/`desired`를 선증설하지 않는다. `desired == max`일 때만 max
   ceiling을 한 슬롯 임시 확장하고 종료 경로에서 원복·readback한다. AI/Tools worker는
   먼저 SSOT min/desired=1 warm baseline과 안정 digest로 수렴한 뒤 후보를 pin하고,
   `MinHealthyPercentage=100`, `MaxHealthyPercentage=200`으로 교체한다. baseline이
   healthy하지 않으면 후보 refresh 전에 실패한다. EC2의 `Healthy/InService`는
   UserData·Docker·컨테이너 준비 완료를 뜻하지 않으므로 pre-pin runtime inventory는
   기존 컨테이너 digest를 읽을 수 있을 때까지 최대 600초간 기다린다. 각 실패는 SSM
   status·response code·stderr를 남기며, 끝까지 준비되지 않으면 Launch Template을
   변경하기 전에 실패 폐쇄한다. development, preprod
   또는 임시 서버 cleanup 실패 시 어떤 운영 서비스도 변경하지 않는다.
8. 새 인스턴스 기동 → UserData로 ECR pull + 운영 SSM env 역할 검증 + docker run
   - API와 작업자 서버는 부팅 직후 패키지 저장소 DNS가 늦게 준비될 때를 대비해
     Docker 설치가 실패한 경우에만 5·10·15·20초 간격으로 최대 네 번 더 시도한다.
     다섯 번 모두 실패하면 서비스 시작·이미지 가져오기 전에 중단한다. 이때 부팅 로그의
     저장소 연결과 설치 오류, 배포 보상 결과를 확인한다. 기존 실행 이미지 대조와
     운영 승격·복구 조건은 유지한다.
9. `verify-deployment` job → API health, ASG 상태, tenant maintenance flag, 실제 digest 확인 + API 변경 시 학생 영상 playback chain smoke. 검증 직전 자동 확장된 worker는 EC2 `Healthy/InService` 이후에도 SSM과 Docker가 준비되는 시간이 필요하므로 실제 digest readback을 최대 18회, 10초 간격으로 재시도한다. 끝까지 컨테이너가 준비되지 않거나 후보 digest가 아니면 실패 폐쇄한다. 학생 계정 secret이 없으면 skip하지 않고 실패한다.
10. 모든 owning deploy job이 `success` 또는 의도된 `skipped`이고 이후 검증도
    모두 성공한 뒤에만 여섯 저장소의 `:latest`를 검증된 digest로 옮겨 exact
    readback하고 `release-manifest.latest.json`을 승격한다. 한 서비스라도
    `failure`/`cancelled`이면 일부 runtime 검사가 생략됐더라도
    manifest와 alias 승격 전에 실패 폐쇄한다. 이미 같은 digest인 `:latest`는
    성공한 no-op으로 처리한다. failed-job 재실행은 새 `run_attempt` 소유자로
    공용 production mutation lock을 갱신하거나 조건부 재획득한 뒤 검증·승격을
    계속하므로, 이전 attempt의 lock 해제 뒤에도 잠금 없이 compatibility
    alias를 변경하지 않는다.

**IAM:** 일반 CI는 장기 access key가 아니라 backend `main` ref와 승인된 GitHub `production` environment subject만 정확히 신뢰하는 GitHub OIDC 역할 `academy-gha-ecr-build`을 사용한다. 환경 없는 build/development/preprod job은 main-ref subject를, production environment로 보호되는 job은 environment subject를 사용한다. production inline policy와 별도 관리형 정책 `academy-gha-development-deploy`, `academy-gha-account-cutover`, `academy-gha-openai-runtime`을 저장소가 소유하며, attached policy inventory가 정확히 세 개인지 readback한다. OpenAI 정책은 인라인 총량을 늘리지 않고 새 키 source 읽기·workers env 쓰기·지역 한정 메타데이터 읽기만 제공한다([공급자 전환 계약](openai-provider.md)). cutover 정책은 inline 총량 제한 때문에 분리하며 정확한 API HTTPS listener의 태그 지정 rule 생성/삭제와 AI/Tools 두 큐의 정책 읽기/쓰기만 추가한다. 기존 listener/rule 수정, 메시지 수신·삭제·purge 권한은 추가하지 않는다. development EC2는 `academy-api-development-role`, preprod EC2는 `academy-api-preprod-canary-role`을 사용한다. production mutation은 GitHub `production` environment 승인 뒤 시작한다. 사용자가 해당 run의 배포나 계속 진행을 명시한 경우 operator는 별도 재확인 없이 공식 API로 environment review를 제출하고 승인 readback 뒤 계속한다. 상세 저장소 설정과 정확한 run 범위 규칙은 [github-governance.md](github-governance.md)를 따른다.

---

## 3. 수동 인프라 수렴 (scripts/v1/deploy.ps1)

- **목적:** 인프라 변경(Launch Template, UserData, ASG, ALB, SSM, Batch 등)을 반영할 때.
- **실행:** `check-credentials.ps1`을 통과한 승인된 profile로 `pwsh scripts/v1/deploy.ps1 -AwsProfile <approved-operator>`
- **동작:** clean·최신 `origin/main`/성공 manifest 선조 관계 확인 → lock → Bootstrap/Ensure → 운영 env 후보 준비 → persistent development 실사용 검증 → fail-closed preprod/별도 DB 검증 → 운영 env 원자 승격 → 런타임 반영 → After-Deploy Verification
- **언제 써야 하는지:**
  - Launch Template, UserData, ASG, ALB, SSM 파라미터 등 인프라 설정 변경 시
  - 출시 전/후, 안정 반영이 필요할 때
  - "서버 상태를 정석 경로로 통째로 맞추고 싶을 때"

새 애플리케이션 digest를 처음 승격하는 용도로 사용하지 않는다. 새 후보는
먼저 GitHub Actions OIDC 경로의 persistent development와 isolated
preproduction을 통과해야 한다. account-root는 명시적으로 승인된 수동
작업에서만 경고와 함께 허용되며 게이트 우회 권한을 뜻하지 않는다.

**상세:** [formal-deploy.md](formal-deploy.md)

---

## 4. 주의사항

- **문서와 스크립트 불일치 금지.** 배포 설명은 실제 `scripts/v1/deploy.ps1`, `.github/workflows/v1-build-and-push-latest.yml` 기준으로만 기술한다.
- 수동 production mutation은 dirty tree, detached HEAD, `main` 이외 branch, `origin/main`보다 앞서거나 뒤진 checkout에서 시작하지 않는다. `assert-production-source-freshness.ps1` 실패는 우회하지 않는다.
- **멀티테넌트:** 어떤 배포 경로를 쓰든 tenant fallback·default tenant·tenant 없는 query·cross-tenant 노출은 금지.
- env는 SSM→/opt/api.env만 사용하며, development, preprod와 운영 parameter를 분리한다.
- 운영 API 서버에 후보 이미지나 후보 env를 먼저 적용하지 않는다. 상시 development 검토와 `run-api-preprod-canary.ps1`의 임시 격리 검증이 모두 성공한 뒤에만 운영 API/worker Launch Template·ASG, Batch job definition, EventBridge, ALB 또는 운영 컨테이너 변경이 허용된다.
- 운영 env만 변경된 경우에도 컨테이너를 제자리 재시작하지 않는다. env parameter version이 포함된 Launch Template로 ASG rolling refresh한다.

---

## 5. 검증 방법

| 목적 | 방법 |
|------|------|
| 배포 후 API·인프라 상태 | `run-production-canary.ps1 -Mode PostDeploy -AwsProfile default -WriteReport` 후 `run-deploy-verification.ps1 -AwsProfile default`. 프런트 정적 R2 검사는 `front.r2StaticBucket`이 설정된 배포에서만 필수이며, 비어 있으면 Cloudflare Pages 전용 구성이므로 선택 항목 미설정으로 기록한다. 영상 R2는 API·워커 카나리에서 별도로 검증한다. |
| 학생 영상 재생 경로 좁은 회귀 | `python scripts/post_deploy_smoke/video_playback_chain.py`. 명시적 `E2E_VIDEO_ID`가 없으면 등록 강의·회차를 순회해 영상이 실제로 있는 첫 회차를 사용하고, 모두 비어 있으면 테넌트 공용 영상 세션을 검증한다. 로그에는 학생 자격 증명 값 대신 구성 여부만 남긴다. |
| 성공 릴리스 digest와 서버 이미지 일치 | `release-manifest.latest.json`의 digest와 Launch Template, 실제 InService 컨테이너, Video Batch job definition을 `deploy-api-and-verify-workers.ps1`로 비교. |
| API health | API 공개 URL로 `/healthz`, `/health` 200 확인. |

---

## 6. 장애 시 확인 포인트

- `scripts/v1/deploy.ps1` stderr, `API_PREPROD_CANARY_PASS` 유무, ASG/ALB/Batch 상태, SSM `/academy/api/env` 존재·형식·prod settings module.
- CI deploy-* 또는 verify-deployment job 실패 시: GitHub Actions 로그 확인 → IAM 권한/ASG/ALB/Batch 상태 확인.
- health check 실패 시 `docker logs academy-api`.

---

## 7. 관련 문서

| 문서 | 내용 |
|------|------|
| `docs/operations/formal-deploy.md` | 수동 정식 배포 상세: 목적, 실행 방식, 검증, 주의. |
| `docs/operations/배포.md` | 인프라 부트스트랩 (RDS/SQS/EC2/IAM 처음부터). |
| `.github/workflows/v1-build-and-push-latest.yml` | CI 빌드·ECR·마이그레이션·서비스별 deploy·검증 흐름. |

---

## 8. 멀티테넌트 관련 금지 사항 (배포와 무관하게 적용)

- tenant fallback, default tenant, host 보정, tenant 추정 금지.
- tenant를 식별할 수 없는 상태에서 검증 성공으로 처리 금지.
- tenant context 없는 query, cross-tenant 조회 가능성, tenant 필터 누락 금지.
- env는 SSM→/opt/api.env만 사용. 운영 편의로 tenant isolation 약화 금지.
