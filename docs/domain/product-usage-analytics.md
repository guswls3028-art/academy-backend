# 제품 사용 분석

**상태:** 내부 `hakwonplus` 파일럿 수집 중지. 2026-09-11 비용 보호 자동 해제

**제품 범위:** 선생님·직원, 학부모, 학생의 인증 후 화면 방문·CTA·대표 업무 완료 신호

**프런트 계약:** [PRODUCT-USAGE-ANALYTICS.md](https://github.com/guswls3028-art/academy-frontend/blob/main/docs/PRODUCT-USAGE-ANALYTICS.md)

**DB 구조 판단:** [database-scaling-and-tenant-isolation.md](../infrastructure/database-scaling-and-tenant-isolation.md)

**최초 배포:** [v1.12.7](../releases/v1.12.7.md)

## 1. 목적과 의사결정 원칙

이 기능은 역할별로 실제 방문·참여·CTA 선택·업무 완료를 구분해 메뉴,
홈 카드, CTA 문구, 노출 위치와 우선순위를 판단하기 위한 제품 신호다.
개인 감시, 직원·학생 평가, 마케팅 추적, 자동 메뉴 재정렬에는 사용하지
않는다.

제품 변경은 다음 순서를 따른다.

1. 수집 품질과 표본을 확인한다.
2. 클릭보다 실제 업무 성공·실패를 먼저 본다.
3. 노출이 적고 완료가 높은 기능은 발견성 개선 후보로 본다.
4. 노출이 많고 클릭이 낮은 CTA는 문구·대상·위치를 검토한다.
5. 실패율이 높은 기능은 노출 확대 전에 흐름을 고친다.
6. `rare` 기능과 전략상 핵심 기능은 낮은 사용량만으로 숨기지 않는다.
7. 메뉴·CTA 우선순위는 최소 28일의 적격 기준선 전에는 바꾸지 않는다.

기본 보고 집단은 다음과 같다.

| 보고 집단 | 서버 역할 |
|---|---|
| 선생님·직원 | `owner`, `admin`, `teacher`, `staff` |
| 학부모 | `parent` |
| 학생 | `student` |

관리자 PC, 선생님 업무 화면, 학생·학부모 앱은 각각 `admin`,
`teacher`, `student` surface로 구분한다. 역할은 클라이언트 값을
신뢰하지 않고 현재 테넌트의 활성 멤버십에서 결정한다.

## 2. 현재 사용자 흐름

1. 인증 사용자와 현재 테넌트가 확정된다.
2. 프런트는 `Program.feature_flags.product_usage_analytics_enabled`가
   정확히 `true`이고 등록된 인증 라우트일 때만 메모리 큐를 만든다.
3. 화면 진입, 10초 가시 체류, 실제 노출된 CTA, CTA 선택과 계측이
   연결된 대표 업무의 시작·성공·실패를 익명 이벤트로 만든다.
4. 최대 20개 이벤트를 배치 수집 API로 보낸다.
5. 서버는 테넌트, 활성 멤버십, 기능 플래그와 전용 HMAC 키를 다시
   검증하고 역할·보고 집단·익명 actor hash를 서버에서 채운다.
6. 일별 rollup이 원본을 익명 사용자·역할·기능·화면·위치 차원으로
   축약한다.
7. 플랫폼 운영자는 `/dev/product-analytics`에서 7·28·90일, 역할,
   surface와 테넌트를 필터링해 본다.

현재 코드에는 22개 안정 기능 ID와 68개 인증 라우트 템플릿이 등록되어
있다. 기능 ID는 과거 데이터 의미를 보존하기 위해 재사용하지 않는다.

대표 task 계측은 선생님 출석·성적 저장·시험/과제 대상 저장·알림톡
발송 요청, 학생 시험/과제 제출, 학생·학부모 클리닉 작업에 연결되어
있다. 나머지 등록 라우트는 화면 방문·참여와 내부 진입 CTA 신호를
제공한다. 조회 화면에 task 이벤트를 중복 생성하지 않는다.

## 3. 이벤트와 프라이버시 계약

| 이벤트 | 의미 |
|---|---|
| `screen_view` | 등록 화면 진입 |
| `screen_engaged` | 화면이 보이는 상태로 누적 10초 |
| `cta_impression` | 요소 50% 이상이 500ms 연속 노출 |
| `cta_click` | 등록 CTA 또는 내부 목적지 선택 |
| `task_start` | 계측 대상 업무 요청 시작 |
| `task_success` | 기존 업무 Promise/API가 성공 |
| `task_failure` | 기존 업무가 오류로 종료 |

클라이언트 필드는 안정 ID, UUID 상관관계, route template, surface,
위치·순서, 기기 분류, 릴리즈·카탈로그 버전과 합성 여부로 제한한다.
서버 serializer는 알 수 없는 필드를 거부하고, 실제 숫자 ID·UUID가
포함된 경로와 쿼리·hash가 있는 경로를 거부한다. 이벤트 시각은 서버
기준 24시간 이전부터 5분 이후 사이만 허용한다.

다음 값은 저장하지 않는다.

- 원본 user ID, 이름, 로그인 ID, 전화번호, 이메일
- 학생·학부모·강의·시험·제출물 등 도메인 엔티티 ID
- 검색어, 답안, 점수, 메시지, 메모, 파일명과 자유 형식 properties
- URL query/hash, referrer, API 본문, SQL, bind parameter

`actor_hash`는 분석 전용 키로 `tenant_id:user_id`를 HMAC-SHA256 처리한
값이다. Django `SECRET_KEY`를 재사용하지 않는다. 합성 트래픽과
대리 로그인 트래픽은 저장 시 표시하며 기본 제품 지표에서 제외한다.

## 4. API, 권한과 실패 동작

### 배치 수집

`POST /api/v1/core/product-analytics/events/batch/`

- 인증과 요청 테넌트의 활성 멤버십이 필요하다.
- 요청은 최대 20개·64KB이며 schema version은 1이다.
- 기능 플래그가 꺼져 있으면 저장 없이 `202`와
  `ignored=feature_disabled`를 반환한다.
- 기능 플래그가 켜졌지만 전용 HMAC 키가 없으면 `503`으로 닫힌다.
- `event_id` 중복은 재저장하지 않는다.
- 테넌트가 없거나 활성 멤버십이 없으면 `403`이다.
- 분석 저장 실패는 분석 요청만 실패하며 원래 출석·제출·클리닉 업무의
  성공 여부를 바꾸지 않는다. 프런트는 한 번만 재시도한 뒤 버린다.

### 운영 조회

`POST /api/v1/core/dev/product-analytics/overview/` (JSON body:
`days`, `tenant_id`, `role`, `surface`)

- `IsPlatformAdmin`만 허용한다.
- 기간은 7·28·90일, 필터는 tenant, 원본 role, surface다.
- 조회와 운영 감사 기록을 한 POST 요청에서 수행한다. 결과 데이터는 감사
  payload에 넣지 않는다. 잘못된 필터는 400, 권한 없는 요청은 403으로
  거부하며 감사 기록을 만들지 않는다.
- 이전 GET 클라이언트에는 `405 post_required`를 반환한다. 안전한 GET에서
  DB 쓰기를 허용하지 않으므로 백엔드 POST를 먼저 배포한 뒤 프런트 호출을
  전환한다. 전환 전 클라이언트는 명시적 오류와 재시도 화면을 본다.
- 단일 테넌트 필터에서 고유 actor가 1~4명이면 summary와 세부 셀을
  숨긴다.

### 롤아웃 제어

플랫폼 테넌트 관리 API의 `productUsageAnalyticsEnabled` 변경만 정식
토글 경로다. `true` 전환은 전용 HMAC 키가 없으면 `409
analytics_hash_key_missing`으로 거부된다. 일반 테넌트 관리자는 이
토글을 변경할 수 없다.

파일럿의 비용·범위 hard gate는
`report_product_usage_pilot --tenant-code hakwonplus`가 판정한다.
활성 테넌트 범위, 최근 다른 테넌트 이벤트, HMAC key, 24시간 writer DB
시간·write 비중과 90일 저장 전망을 한 JSON으로 출력한다. writer DB
시간 또는 write가 10% 이상이거나, 검증된 90일 분석 저장 전망이 현재 DB의
20% 이상이면 정확한 확인 문구가 있는 실행만 `hakwonplus` 플래그를
transaction과 운영 감사 로그로 자동 해제한다. 범위 위반도 확인 문구가
있는 경우 정확한 파일럿만 해제하고 다른 테넌트 플래그는 보존한다.
보고서 schema 2의 `status`는 활성·검증 완료 `pass`, 전체 수집 비활성
`inactive`, 활성 상태의 관측 미확정 `insufficient_observation`, 확인된
위반 `breach`를 구분한다. `readiness_blockers`에는 준비 조건 미충족을,
`breaches`에는 확인된 위반을 기록한다. 정확한 파일럿 외 활성 테넌트나
최근 24시간 외부 테넌트 이벤트가 있으면 파일럿이 이미 꺼져 있어도
`breach`다. 직접 실행한 readiness 판정은 `pass`에서만 성공한다.
관측 이벤트가 0건이면 기존 relation 할당량에서 성장률을 만들 수 없으므로
저장 전망을 미확정으로 보고 gate를 실패시킨다. 이는 파일럿 플래그를 자동
해제하는 hard breach가 아니며, 현재 relation 크기는 측정값으로만 남긴다.
양수 관측일의 전망도 전체 relation 크기와 단일 파일럿 관측 기간의 범위가
일치하는지 검증하기 전에는 미확정 gate로 실패시키며 자동 해제 근거로
사용하지 않는다. `database.projection_status`가 `insufficient_observation`이면
전망 값은 null이고, `scope_unverified`이면 계산값은 참고용일 뿐 비용 초과
증거가 아니다. PostgreSQL 측정 자체가 없는 `unavailable`도 gate를 통과하지
못한다. 현재 relation 측정기는 `available`을 생성하지 않으므로 이 보고서만으로
저장 전망 검증이나 파일럿 확대 승인을 주장할 수 없다. 수집·집계와 기존 저장
이력은 그대로 보존한다. `apps/core/tests/test_product_analytics_pilot.py`는
실제 문제의 용량 수치, 관측 0일/양수일, 미확정 플래그 비변경, 유효한 비용·범위
위반의 정확한 파일럿 해제와 감사 기록을 검증한다.

## 5. 저장, 집계와 보존

- `core.0051_product_usage_analytics`는 새 원본·일별 집계 테이블과
  인덱스만 추가한다. 기존 도메인 데이터는 변경하지 않는다.
- `ProductUsageEvent`: 원본 익명 이벤트, 정책상 30일 보존.
- `ProductUsageDailyActor`: 일별 익명 actor 집계, 정책상 400일 보존.
- `python manage.py rollup_product_usage --date YYYY-MM-DD`는 같은
  날짜 재실행 결과가 동일하다.
- `python manage.py purge_product_usage --before YYYY-MM-DD
  [--daily-before YYYY-MM-DD]`는 기본 dry-run이다.
- 원본 날짜의 rollup이 없으면 purge를 차단한다.
- 수동 실행의 실제 삭제는 정확한 범위를 검토한 뒤 `--execute`를 붙인다.
- `.github/workflows/product-usage-maintenance.yml`은 매일 03:25 KST에
  전날을 idempotent rollup하고 원본 30일·일별 집계 400일 보존을
  적용한다. workflow는 저장소를 먼저 checkout한 뒤 versioned
  `scripts/v1/read-product-analytics-db-share.ps1`을 실행하고, GitHub OIDC로
  healthy InService API 한 대에만 SSM command를
  보내며 rollup 누락, 인스턴스 부재 또는 command 실패 시 삭제 없이
  실패한다. 같은 실행에서 24시간 sampled tenant DB 로그를 가중 집계하고
  파일럿 hard gate를 실행하며 90일 보존 JSON artifact를 남긴다. 수동
  dispatch 기본값은 purge dry-run이지만 hard gate는 항상 적용된다.
  마지막 보고서 명령에만 유지보수 모드 환경값을 전달한다. 수집이 전부
  꺼져 있고 확인된 위반이 없으면 `inactive`와 별도 notice를 남기고
  전날 집계·보관 작업 완료를 기록한다. 활성 상태의 관측 미확정과 실제
  범위·비용·키 위반은 JSON과 함께 실행 실패로 남긴다. 운영 이미지가
  구버전인 동안에는 기존의 엄격한 판정을 적용한다.
  maintenance는 다른 tenant의 플래그를 추측해 변경하지 않고 exact pilot만
  즉시 비활성화한 뒤 감사 로그와 실패 artifact를 남긴다.
  CloudWatch JSON formatter가 측정 필드를 `extra.*` 아래에 직렬화하므로
  Logs Insights 집계도 `extra.event`, `extra.db_duration_ms`,
  `extra.write_query_count`, `extra.sample_weight`,
  `extra.route_or_job_family`을 읽는다.
  테넌트가 확인된 요청 중 서버 오류(5xx·예외)와 지연 기준 이상 요청은
  항상 한 번 기록하므로 무작위 표본에도 뽑혔더라도 가중치는 1이다.
  두 조건을 모두 충족하면 `sampling_reason=failure`를 우선한다.
  일반 요청이 무작위로 뽑혔을 때만 표본 비율의 역수를 적용한다.
  표본 비율이 0이어도 오류와 지연 기록은 유지한다. 기존 로그의 가중치는
  소급 변경하지 않으므로 배포 전후가 섞인 집계는 관측 구간을 구분한다.
  `test_tenant_db_usage.py`가 지연 경계, 오류, 중복 선택과 가중 합계를 검증한다.
  이 집계는 `scripts/v1/read-product-analytics-db-share.ps1`이 실제
  `StartQuery`/`GetQueryResults` 호출과 결과 파싱을 소유한다. workflow는
  인라인 쿼리를 재구성하지 않는다. 권한 거부, query 실패·취소·timeout,
  결과 파싱 실패는 성능 hard gate를 생략하지 않고 maintenance 전체를
  실패시켜 purge와 자동 판단을 닫는다. 품질 게이트는 가짜 AWS 응답으로
  같은 스크립트를 실행해 `extra.*` 필드, 인자, 비율과 실패 동작을 검증한다.
  GitHub OIDC role의 Logs Insights 권한은 `logs:StartQuery`와
  `logs:GetQueryResults`를 AWS `DescribeLogGroups.arn`이 반환하는 정확한
  `/academy/api:*` log-group ARN 하나에만 허용한다. `logGroupArn`의
  suffix 없는 값은 IAM simulator상 허용이어도 실제 `StartQuery`가 거부하므로
  사용하지 않는다.

`.github/workflows/product-usage-pilot-controls.yml`은 production 승인,
GitHub OIDC와 정확한 확인 문구 뒤 `/academy/api/env`의 DB telemetry 세
키만 보존형으로 변경한다. read-transform-write 전체는 다른 배포·cleanup·운영
runtime-env writer와 같은 shared production mutation lock을 사용하며, lock
획득 실패 시 SSM을 쓰지 않는다. 이 설정은 guarded backend release가 API를
교체한 뒤에만 runtime에 반영된다. 로그에는 SQL, parameter, 사용자 ID와
입력값을 넣지 않는다.
workflow boolean/choice 입력은
`scripts/v1/invoke-product-usage-pilot-control.ps1`이 invariant-culture
숫자로 변환하고 enable/disable 분기를 실제 mutation script에 바인딩한다.
동일 wrapper를 recorder script로 실행하는 계약 검사가 `-Ci`, `-Disable`,
sample rate와 slow-request threshold를 검증한다.
OIDC deploy role의 쓰기 범위는 `ssm:PutParameter`와 정확한
`/academy/api/env` ARN 및 shared lock table의 조건부 item 연산으로 제한되고,
workflow의 production environment와 확인 문구가 변경 권한의 외부 게이트가
된다.

`scripts/v1/ensure-product-analytics-hash-key.ps1`은 기존 production
SecureString JSON을 보존한 채 전용 384-bit 난수 HMAC key가 없을 때만
추가하고 exact parameter version을 readback한다. 키 값은 출력하지
않으며 기존 키가 짧거나 prod settings가 아니면 교체하지 않고 실패한다.

## 6. 현재 운영 상태

2026-11-19 KST 운영 재검증 결과:

- `hakwonplus`는 정식 tenant API workflow `30504193527`로 2026-07-30에
  활성화됐다. 2026-09-11 05:59 일일 작업 `34529478705`에서 쓰기 비중
  15.04%가 10% 한도를 넘어 정확한 파일럿을 자동 해제했다. 운영 감사
  로그에 `write_share_exceeded`가 기록됐으며 이후 플래그 변경은 없다.
- 11월 19일 일일 작업 `44429788046`의 활성 수집 테넌트, 최근 24시간
  외부 테넌트 이벤트, 원본 관측일은 각각 0이다. 일일 작업은 보관 정책을
  계속 실행한다. 재활성화는 비용·관측 조건을 별도로 확인하고 정식 테넌트
  관리 경로로 결정한다.
- 2026-08-15 main dry-run `31831649075`에서 저장소 checkout 누락 때문에
  versioned DB-share script를 찾지 못하는 회귀를 발견했다. workflow에
  checkout을 명시하고 계약 검사로 실행 순서를 고정했다. 수정된 main SHA
  `8e8dd6259ea1da4a022b62c21af92ef683d273d6`의 동일 dry-run
  `31833095618`은 DB-share 측정, retention dry-run, pilot artifact 업로드까지
  모두 통과했다.
- 플래그 활성화 뒤에도 합성·대리 로그인 이벤트는 품질 수치로만 남고
  적격 actor와 funnel 지표에서는 제외된다.
- 28일 적격 기준선 종료 전에는 메뉴·CTA 위치·문구를 자동 변경하지
  않으며 멀티 DB 도입도 승인된 것으로 보지 않는다.

## 7. 운영·검증 경로

Backend focused:

```powershell
python manage.py check --settings apps.api.config.settings.test
python manage.py makemigrations --check --dry-run --settings apps.api.config.settings.test
python -m pytest apps/core/tests/test_product_analytics_ingestion.py apps/core/tests/test_product_analytics_queries.py apps/core/tests/test_product_analytics_retention.py apps/core/tests/test_product_analytics_rollout.py apps/core/tests/test_tenant_db_usage.py -q
python -m pytest apps/core/tests/test_product_analytics_pilot.py tests/test_product_analytics_operations_contract.py -q
pwsh scripts/v1/test-product-analytics-operations-contract.ps1
```

Frontend focused 검증과 사용자 흐름은 프런트 정본을 따른다.

생산 변경은 [deployment-modes.md](../operations/deployment-modes.md)의
상시 개발환경 → 격리 preprod → 운영 게이트를 모두 통과해야 한다.
기능 플래그 활성화는 플랫폼 테넌트 상세 화면의 정식 API 경로로 tenant
하나씩 수행한다. 메뉴 우선순위 변경은 28일 기준선 이후 별도 결정이다.

남은 퍼널, 파일럿과 28일 리뷰는
[product-usage-analytics-remaining-work.md](../refactor/product-usage-analytics-remaining-work.md)에서
관리한다.
