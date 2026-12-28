# Billing Go-Live Checklist

결제 시스템(Toss Payments 자동결제) 실사용 오픈 전 사용자(오너) 액션 목록.
**코드/인프라 레벨에서 자동화 가능한 모든 작업은 이미 완료됨.**
여기 남은 항목은 외부 계약/대시보드 로그인/키 주입이 필요해서 AI가 대리할 수 없다.

작성일: 2026-04-20
최종 운영 확인: 2026-07-27
관련 커밋: `7d47d176` (`feat(billing): 자동결제(Phase D) + Toss 웹훅 완성`)

---

## 격리 브라우저 수납 검증

팝빌 후보와 긴 학원 코드 청구서 수정을 포함한 백엔드에서 `DJANGO_SETTINGS_MODULE=apps.api.config.settings.test`를 설정하고, `BILLING_QA_FRONTEND`를 대응하는 프런트 체크아웃으로 지정한다. 두 저장소의 테스트 의존성과 Playwright Chromium이 준비되면 백엔드에서 `python manage.py test tests.manual_settlement_browser --noinput`을 실행한다. 설치된 Edge를 쓰는 경우 `BILLING_QA_CHANNEL=msedge`를 지정할 수 있다.

실행 전에 `BILLING_QA_DIST`에 빌드한 dist 경로와 `BILLING_QA_REVISION`에 예상 전체 Git SHA를 지정한다. 브라우저는 이 산출물을 직접 사용한다. 시작 시 버전을 대조하고 검증 전후 파일 지문을 확인한다.

실행마다 메모리 테스트 DB에 기존 QA 명령으로 두 고객 학원과 소유자를 만든다. 승인자는 프런트의 로컬 테스트 학원 `9999`에 새로 생성한 일반 owner다. 같은 코드나 ID가 이미 있으면 중단한다. 이 프로세스의 `OWNER_TENANT_ID`만 로컬 테스트 학원에 연결한다. 실제 로그인 응답에서 두 역할의 학원 코드, 소유자 역할과 플랫폼 권한을 확인한다.

한 학원은 증빙 없이 신고하고 다른 학원은 수기 사업자 증빙을 요청한다. 학원 자신의 승인 요청이 거부되는지 확인하고 승인자는 별도 브라우저 컨텍스트에서 해당 청구서를 확인한다. 재승인 후 고객 화면의 완납, 청구서별 수납 한 건, 증빙 상태, 공급사 호출 0건을 확인한다. 실패 시에도 학원·사용자·토큰·수납 행을 회수하고 남은 수를 확인한다. 정규 배포에서는 승격할 산출물로 격리 개발 검증과 운영 반영 검증을 수행한다.

## ✅ 이미 완료된 것 (참고용)

| 항목 | 상태 | 비고 |
|------|------|------|
| Phase D 자동결제 실행 로직 | ✅ 배포 완료 | `payment_service.execute_auto_payment` |
| Toss 웹훅 엔드포인트 | ✅ 배포 완료 | `POST /api/v1/billing/webhooks/toss/` |
| 웹훅 공급사 재조회 검증 | ✅ 배포 완료 | payload는 힌트로만 사용하고 주문번호로 Toss Payment를 재조회 |
| 테넌트 미들웨어 bypass | ✅ 배포 완료 | `/api/v1/billing/webhooks/` prefix |
| 인보이스 생성/상태 전이 | ✅ 기존 구현됨 | `invoice_service` |
| 일일 배치 스케줄러 | ✅ AWS CLI로 생성 완료 | EventBridge `academy-v1-process-billing` (매일 15:05 UTC = 00:05 KST) |
| IAM role (EB → SSM) | ✅ AWS CLI로 생성 완료 | `academy-v1-eventbridge-ssm-billing-role` |
| 테스트 148건 | ✅ 전부 통과 | 22개 신규 + 126 회귀 |

현재 상태: **TOSS_AUTO_BILLING_ENABLED=False** (휴면 상태. 배치가 돌아도 실제 결제 안 함.)
운영 이용료 수납은 `BILLING_BANK_TRANSFER_ENABLED=true`인 계좌이체 경로만
사용한다. 카드 등록·결제 UI는 Toss 카드 결제 계약을 시작할 때까지 숨기며,
기존 카드 데이터와 서버 호환 경로는 삭제하지 않는다.
운영 SSM에는 전용 빌링키 암호화 KEK와 암호문 writer가 준비돼 있지만,
Toss 서버/클라이언트 키는 아직 없다. 일반 결제 웹훅에는 서명 secret이
제공되지 않으므로 별도 `TOSS_WEBHOOK_SECRET`을 만들거나 요구하지 않는다.

모든 운영 테넌트는 단일 `all` 요금제로 전체 기능을 사용한다. 일반 신규 가입가는
월 공급가액 180,000원, 부가가치세 18,000원(10%), 실제 결제 합계
198,000원이다. 2026년 7월 25일까지 생성된 기존 계약은 종전 스냅샷을
자동 인상하지 않는다.
`Program.PLAN_PRICES`, `Program.calculate_monthly_amounts()`와 core migrations
`0045_unify_subscription_plan`(rolling 호환 schema) 및
`0046_apply_single_subscription_plan`(data 수렴 + 최종 schema)이 SSOT다.
`monthly_price`는 학원별 월 공급가 계약 스냅샷이며 VAT 포함 금액이 아니다.
UI/API 소비자는 `monthly_supply_amount`, `monthly_tax_amount`,
`monthly_total_amount`, `monthly_price_includes_tax`를 사용한다. 일반가는
10% VAT를 적용하고, 종전 및 8월 특별가의 145,000원 계약은 승인된 고정
세액 14,000원을 유지한다.

2026-08-01부터 2026-08-31까지 KST 기준으로 생성된 `Program`은
`Program.created_at`을 가입 시점 SSOT로 삼아 평생 가격 보장 코호트로 판정한다.
해당 학원은 일반가 198,000원 대신 공급가 145,000원, 부가가치세
14,000원, 합계 159,000원을 유지한다. API는 이 코호트에
`billing_price_policy=promotion`, `has_lifetime_price_guarantee=true`,
`price_guarantee_code=august_2026_lifetime`을 반환한다. 종전 가격 계약은
`billing_price_policy=legacy_contract`, 일반 계약은 `single`이다.
향후 기본가 인상은 8월 보장 코호트와 별도 승인된 개별 계약을
제외한 행만 명시적 rolling migration으로 수렴해야 하며, 임의 일괄 갱신은
금지한다. 비가격 `Program` 설정 저장도 기존 비보장 계약가를 자동 변경하지
않는다. 새 기본가와 기존 비보장 계약가가 다른 전환 구간에는
`billing_price_integrity`가 청구를 차단하며, 검증된 rolling migration이 해당
행을 새 기본가로 수렴시킨 뒤에만 청구를 재개한다. 2026년 7월 26일 이후
비8월 신규 계약은 공급가 180,000원으로 생성된다. 인보이스와 MRR은
`monthly_price` 스냅샷을 기준으로 계산한다.

가입일과 무관하게 종전 가격을 별도 승인받은 학원은 운영자가
`Program.uses_legacy_contract_price=True`와 공급가 145,000원을 함께 적용한다.
세액 14,000원, 합계 159,000원이며 8월 가입 평생 보장 여부는 그대로 유지한다.
기본값은 False로 기존 데이터 및 신규 가입가에 영향이 없다. 학원 설정 API에서
이 값을 변경할 수 없다. 금액만 낮추거나 승인 상태와 금액이 다르면 기존과 같이
신규 청구를 차단하고 양쪽 대시보드의 월 매출 합산에서 제외한다.

모든 실행 환경이 새 버전으로 교체된 뒤 승인한 학원 ID·코드, 계약 ID와 금액을
대조하고 한 트랜잭션에서 Program → Invoice 순으로 잠근다. 미발행 예정분은
결제 시도·입금 신고·증빙이 없는지 확인해 금액만 동기화한다. 예상 상태와 다르면
전체 변경을 중단한다. 적용 뒤 구독 API, 청구 스냅샷과 월 매출을 다시 확인한다.
복구 시에도 같은 검증을 거쳐 승인값과 기존 금액을 함께 되돌린다. 회귀 검증은
`test_subscription_view`, `test_invoice_service`, `test_dev_dashboard_billing_metrics`,
`test_admin_dashboard_metrics`가 담당한다.

`billing_price_integrity`/`is_billing_price_ready`는 인증된 staff 및
플랫폼 관리자 응답에만 노출하며, 불일치 상태에서는 새 인보이스 생성을 차단한다.
로그인 전 `/api/v1/core/program/` bootstrap은 브랜딩과 기능 설정만 반환하고
계약가, 구독 상태, 구독 기간을 노출하지 않는다.
`python manage.py audit_billing_fields`도 이 상태를
`single_plan_mismatch` 또는 `single_price_mismatch` 수동 조치 항목으로 보고한다.
전환 시 아직 발행되지 않은 `SCHEDULED` 인보이스만 해당 Program 계약
스냅샷으로 수렴한다. 이미 발행된 `PENDING`/`FAILED`/`OVERDUE` 인보이스는 당시 계약의
회계 스냅샷이므로 변경하지 않는다.

단일 요금제는 수납 관리, AI 채점, 매치업, 저장공간 200GB를 포함한 전체 기능을
제공한다. `feature_flags`는 학원별 운영 모드를 위한 설정일 뿐 결제 등급이나
기능 잠금으로 사용하지 않는다.

구독 유예기간 SSOT는 `BILLING_GRACE_PERIOD_DAYS`(기본 30일)다. 유예 상태의
실제 접근 종료일은 `service_access_expires_at`/`grace_expires_at`이며,
`process_billing`이 active → grace → expired 전이를 수행한다.
장기간 실행이 누락된 테넌트는 한 번의 실제 배치에서 두 전이를 연속 적용해
`expired`로 수렴한다. `--dry-run`도 DB를 변경하지 않으면서 같은 전체 전이
체인을 출력해야 한다. `audit_billing_fields --strict`는 만료일이 지난 `active`
상태와 유예 종료일이 지난 `grace` 상태를 운영 오류로 판정한다.

유료 이용기간 종료 다음 날부터 30일째까지 수업·학생 이용을 유지한다.
`active` 레코드도 기간이 지나면 같은 유예 종료일로 접근을 판정하므로,
자정과 00:05 배치 사이 또는 배치 지연 중에 이용이 끊기지 않는다. 31일째부터
기존 402 제한이 적용되며, 명시적 해지 예약·이미 `expired`인 레코드·기간 누락은
자동 복구하지 않는다. 유예는 결제 완료나 청구서 납부기한 변경이 아니므로
인보이스·수납 기록은 보존한다.

`GET /api/v1/core/me/`의 `subscription_notice`는 현재 테넌트의 활성
`owner/admin/teacher/staff` 멤버에게만 제공한다. 유료 기간이 지났지만 이용 가능한
경우 만료일·유예 이용 종료일·경과일·남은 일수를 반환하며 금액·계좌·고객 개인정보는
포함하지 않는다. 학생·학부모, 무기한 예외, 정상 기간, 해지 예약은 `null`이다.
결제 갱신 후 다음 `/me/` 조회부터 안내가 사라진다. 로그인당 한 번 닫을 수 있는
팝업은 [프론트 운영 가이드](../../../frontend/docs/USER-GUIDE-ADMIN.md)가 소유한다.
`/me/` 오류는 기존 인증 오류 처리와 재시도를 따르며 안내 조회를 이유로 별도
결제 권한이나 서버 쓰기를 부여하지 않는다.

검증: `test_subscription_login_notice`, `test_middleware_402`,
`test_process_billing_command`, `test_subscription_view`로 역할·테넌트 격리,
갱신 후 안내 해제, 배치 전 접근, 30/31일 경계와 명시적 해지 제한을 확인한다.

명시적으로 승인된 무기한 이용 테넌트는 운영 SSM `/academy/api/env`의
`BILLING_EXEMPT_TENANT_IDS`로 관리한다. 예외 테넌트는 만료일·다음 결제일 없이
`Program.is_subscription_active=True`이며 402 접근 제한, 정기 청구서 생성과
구독 만료 전이 대상에서 제외된다. 기간을 임의의 먼 미래 날짜로 만들거나 코드의
기본 예외값을 운영 계약 기록으로 사용하지 않는다.

예외 추가·제거는 기존 ID를 보존한 단일 키 안전 업데이트로 수행하고 API ASG를
무중단 교체한다. 적용 후 실제 런타임 예외 목록, 대상 Program의 상태·만료일·다음
결제일·`is_subscription_active`, `audit_billing_fields --tenant <code>`를 읽어
확인한다. 예외를 제거할 때는 먼저 승인된 계약 기간과 다음 결제일을 설정해 접근
공백이나 즉시 만료가 생기지 않게 한다.

인보이스는 `SCHEDULED → PENDING → PAID/FAILED` 상태기계를 따른다.
새 `INVOICE_REQUEST`는 생성 시 `PENDING`으로 시작한다. 기존 `SCHEDULED` 건은
납부 기한에 `PENDING`으로 전환된다. 수동 입금 확인과
`PaymentTransaction(provider=manual, SUCCESS)` 기록은 원자적으로 처리된다.

### 개발자 대시보드 우선 확인

`GET /api/v1/core/dev/dashboard/`의 결제 집계와 아래 목록은 같은 조건을 사용한다.
양쪽 모두 운영 학원(`OWNER_TENANT_ID`)과 결제 면제 학원을 제외한다. 대시보드 접근
권한과 별개로 결제 관리 목록은 인증된 슈퍼유저만 조회할 수 있다.

- `GET /api/v1/billing/admin/invoices/?status=ATTENTION`은 `overdue_invoices`에 해당하는
  연체(`OVERDUE`)·결제 실패(`FAILED`) 청구서를 합쳐 조회한다. 학원의 활성 여부로는
  제외하지 않는다. `tenant`로 추가 필터링할 수 있고 페이지 응답의 `count`가 전체 건수다.
- `GET /api/v1/billing/admin/tenants/?expiring=7`은 `expiring_7d`에 해당하는 구독을
  배열로 반환한다. 학원과 프로그램이 모두 활성이고 구독 상태가 `active`이며 만료일은
  현지 오늘부터 7일 뒤까지 양 끝을 포함한다. 다른 만료 필터 값은 400으로 거부한다.

필터를 지우면 기존 전체 목록으로 돌아간다. 개별 청구 상태 조회와 수납·구독 변경
권한은 그대로다. 조회 사이에 납부나 갱신이 있었다면 대시보드와 목록을 새로 조회한다.
`test_billing_api.TestDashboardDetailLists`에서 제외 범위, 날짜 경계, 페이지와 권한을 검증한다.

### 관리자앱과 운영자 콘솔의 구독료 입금 안내

- `GET /api/v1/billing/payment-notices/`는 요청 학원의 활성 원장·실장·조교·강사
  (`owner`, `admin`, `staff`, `teacher`)가 자기 학원에서만 조회한다. 학생·학부모와
  비활성 멤버십은 접근할 수 없다.
- `GET /api/v1/billing/admin/payment-notices/`는 운영 학원에 활성 멤버십이 있는
  슈퍼유저가 운영 학원에서만 조회한다. 비활성 학원의 남은 청구도 포함한다.
- 두 목록 모두 운영 학원·면제 학원을 제외한다. 금액이 양수인 계좌이체 청구
  (`INVOICE_REQUEST`, `PENDING` 또는 `OVERDUE`)에서 입금 신고가 없고 한국 날짜로
  납부 기한이 오늘까지이거나 이미 연체이면 `UNPAID`로 표시한다. 기한 전이라도
  신고가 있으면 `SUBMITTED`(확인 대기)와 `REJECTED`(반려)를 따로 표시한다.
  입금이 확인됐거나 결제가 처리 중인 건, 완납·환불·부분 환불·무효 건은 제외한다.
- 최근 청구 기간부터 `?page=1`로 조회한다. 각 행은 학원명·청구 시작일과 종료일·
  납부 기한·청구 총액·안내 상태만 제공한다. 입금자명과 반려 내용은 제공하지 않는다.
  특정 월의 입금이나 수동 연장은 이전 미처리 청구를 정산하지 않는다. 청구서가
  없는 연장 기간의 금액은 추정하지 않는다.
- 조회는 구독·수납 기록을 변경하지 않는다. 조회 실패 시 다시 조회하고, 입금 확인
  후 두 화면을 새로 조회하면 정산된 청구가 사라진다. 기존 수납·승인 권한은 유지한다.
  `apps/billing/tests/test_payment_notices.py`에서 권한·격리·기한·페이지·신고와
  입금 확인 후 재조회를 검증한다. 화면 동작은 프런트 저장소의
  `docs/WORKSPACE-NAVIGATION.md`와 `docs/DEVELOPER-CONSOLE.md`를 참고한다.
- 격리 개발 검증용으로 새로 생성한 `qa-ymath-realuse-fe-` 릴리스 학원에만
  이전 기간 합성 청구 한 건을 만든다. 활성 구독 대시보드에서 조회·재방문을 검증한 뒤
  해당 학원을 회수하면 청구도 함께 삭제된다. 계좌이체나 외부 발송은 실행하지 않는다.

### 구독료 기한 경과 알림과 원장용 청구·수납 내역

두 API는 현재 학원의 구독료만 조회한다. 학생 수강료, 다른 학원의 청구서, 청구서에
연결되지 않은 거래는 포함하지 않는다. 기본 20건씩 `page`, `page_size`(최대 500)로
조회한다. `count`, `next`, `previous`, `results`를 반환하며, 빈 결과와 조회 실패를
구분한다. 실패하면 같은 조건으로 다시 조회한다. 조회는 구독, 신고, 수납, 발송 기록을
변경하지 않는다.

**기한 경과 알림**은 활성 원장·실장·조교·강사가 관리자앱을 사용하는 동안
`GET /api/v1/billing/overdue-notices/`에서 확인한다. 결제 수단과 무관하게 납부 기한이
한국 날짜로 어제까지인 미결 청구를 오래된 기한부터 반환한다. 운영 학원과 면제 학원은
제외한다. 당일 청구와 입금 확인 대기도 보여 주는 대시보드의 계좌이체 안내와 범위가 다르다.

- 미결은 금액이 양수이고 `PENDING`, `OVERDUE`, `FAILED` 중 하나인 청구서 중에서
  입금 완료 시각이 없고 신고가 없거나 반려된 건이다. 확인 대기와 확인 완료는 제외한다.
  알림과 기존 계좌이체 안내는 모두 같은 학원·청구서의 거래가 결제 대기·처리 중·성공·
  전액 환불·부분 환불 상태이거나 환불액이 양수이면 다시 납부하라고 알리지 않는다.
- 알림에는 학원명, 청구 기간, 납부 기한, 총액, 경과 일수와 상태만 표시한다.
  `UNPAID`는 입금 미확인, `REJECTED`는 신고 반려, `FAILED`는 결제 실패다.
  카드 실패에는 송금을 안내하지 않는다. 기한 경과만으로 결제를 재시도하지 않는다.

**원장용 내역**은 활성 원장 멤버십으로 `GET /api/v1/billing/statement/`에서 조회한다.
학원의 모든 결제 방식과 상태를 최근 청구 기간부터 반환한다. `q`는 청구서 번호 일부를
대소문자 구분 없이 검색한다. `from`, `to`는 청구 기간 시작일의 하한과 상한으로
양쪽 날짜를 포함한다. 날짜는 `YYYY-MM-DD` 형식이다. 역전된 날짜, 잘못된 상태,
중복 또는 미지원 조건은 400을 반환한다. `status` 필터의 의미는 다음과 같다.

| 값 | 해당 내역 |
|---|---|
| `all` (기본) | 예정·처리 중을 포함한 모든 청구 |
| `open` | 기한이 남은 건을 포함한 미결 청구 |
| `overdue` | 교직원 기한 경과 알림과 같은 대상 |
| `review` | 수납 전 입금 신고 확인 대기 |
| `paid` | 환불 거래가 없는 완납 청구 |
| `refunded` | 전액 또는 부분 환불 기록이 있는 청구 |
| `void` | 환불 기록이 없는 무효 청구 |

`summary`는 페이지에 관계없이 필터 전체의 기한 경과·신고 확인 대기 건수와 청구액,
거래상 수납액과 환불액을 각각 제공한다. `days_overdue`는 알림 대상 외에는 0이다.
청구별 `transactions`는 최근 거래부터 상태, 금액, 처리 시각, 환불 금액·시각만 담는다.
`paid_amount`는 성공·전액 환불·부분 환불 거래의 원거래 금액 합계이며
`refunded_amount`는 장부에 남은 환불액 합계다. 과거 `PAID` 청구에 거래가 없으면
수납액을 0으로 집계한다. 청구액으로 추정하거나 미결로 다시 분류하지 않는다.

원장에게는 신고 상태와 신고자가 입력한 이체 시각(`deposited_at`), 접수 시각
(`submitted_at`), 검토 시각(`reviewed_at`)을 구분해 제공한다. 없는 값은 `null`이다.
입금자명, 담당자, 메모, 반려 사유, 계좌·카드 정보와 결제사 식별자는 내역에서 제외한다.
개별 청구를 열어도 이전 청구 우선 신고 순서와 운영자 확인 권한은 그대로 유지한다.
신고·승인·반려 후 다시 조회해 알림과 내역의 상태를 확인한다.

`apps/billing/tests/test_statement.py`와 `test_payment_notices.py`에서 역할·학원 격리,
한국 자정, 확인 대기와 승인, 부분·전액 환불, 검색과 전체 합계, 반복 거래와 조회 횟수를 검증한다.
관리자앱 동작은 프런트 저장소의 `docs/ORGANIZATION-SETTINGS.md`와
`docs/WORKSPACE-NAVIGATION.md`에서 다룬다.

### 현재 운영 수납 경로: 계좌이체

`TOSS_AUTO_BILLING_ENABLED=false`인 동안에도 B2B 프로그램 이용료를 받을 수
있도록 아래 운영 경로를 사용한다. 계좌 정보는 소스·문서·프론트 빌드에
하드코딩하지 않고 `/academy/api/env`의 SSM 환경값으로만 관리한다.

1. `/academy/api/env`에 아래 값을 저장한 뒤 API instance refresh를 수행한다.
   - `BILLING_BANK_TRANSFER_ENABLED=true`
   - `BILLING_BANK_NAME`
   - `BILLING_BANK_ACCOUNT_NUMBER`
   - `BILLING_BANK_ACCOUNT_HOLDER`
2. 학원 오너가 `결제 / 구독 → 계좌이체 결제`에서 계좌이체 청구를 활성화한다.
   처리 중인 카드 청구가 없을 때만 예정 카드 청구를 계좌이체 청구로 바꾼다.
3. 오너가 표시된 청구 총액을 이체한 뒤 입금자명·이체 시각을 신고한다.
   세금계산서를 원하면 사업자등록번호와 수신 이메일을 함께 저장한다.
4. 플랫폼 superuser가 개발자 결제 콘솔의 `입금 신고` 탭에서 실제 통장 내역과
   금액을 대조한 뒤 `입금 확인` 또는 `반려`를 선택한다.
5. 입금 확인 시에만 청구서가 `PAID`가 되고 구독과 수납 장부에 반영된다.
6. 팝빌 연동이 개통된 건은 입금 확인 뒤 자동 발행하고 공급사 결과를 기록한다.
   기존 수동 건은 홈택스에서 실제 발행한 뒤 승인번호를 `발행 완료 기록`에 입력한다.
   개통과 복구 절차는 아래 팝빌 계좌이체 증빙 자동 발급을 참조한다.

격리 수납 회귀는 `python -m pytest -q tests/test_manual_settlement_journey.py`로 실행한다. 테스트 DB에 만든 두 학원의 소유자가 각각 로그인한다. 고객의 이체 활성화로 청구서를 생성한 뒤 신고, 플랫폼 승인·재시도, 고객 재조회, 결제 한 건과 수기 증빙 대기를 확인하고 공식 회수 명령으로 합성 학원·계정·수납 행을 정리한다. 공급사 자동발급은 꺼 둔다. 배포 인수 시에는 해당 빌드의 격리 환경에서 수납 가능한 합성 학원과 별도로 승인된 플랫폼 테스트 운영자를 사용한다.

프론트 현재 계약은
[`frontend/docs/USER-GUIDE-ADMIN.md`](../../../frontend/docs/USER-GUIDE-ADMIN.md#14-4-구독결제)에
기록한다. 결제 설정 화면은 계좌이체 청구·입금 신고만 노출하고 카드 섹션은
렌더링하지 않는다. 내부 `AUTO_CARD` 상태가 남아 있는 기존 테넌트도 화면에서는
`계좌이체 선택 전`으로 안내하며, 오너가 계좌이체를 선택할 때만 예정 청구서를
`INVOICE_REQUEST`로 전환한다.

고객의 입금 신고만으로 결제 완료 처리하지 않는다. `READY`도 홈택스 발행 완료가
아니며, 승인번호가 기록된 `ISSUED`만 발행 완료다. 운영 계좌 값은 소스나 문서에
기록하지 않고 SSM 환경값으로만 관리한다.

결제 완료 알림톡의 provider SID는 2026-07-08 실등록 감사 기준 미등록이다.
승인 SID가 다시 등록되기 전에는 preview/send 모두 발송 불가로 fail-closed해야
하며 운영 상태 API에서 `payment_complete`를 unavailable trigger로 명시한다.

---

## 🔴 사용자 직접 액션 (1~5 순서대로)

### 1. Toss Payments 계약 체결

**왜 내가 못하나:** 사업자 계약. 사업자 등록증/대표자 신분증/정산 계좌 등 필요.

**무엇을 하나:**
1. https://www.tosspayments.com/ 접속 → 가맹점 가입
2. 상품: **일반결제 + 빌링(자동결제)** 선택 (빌링 별도 심사)
3. 정산 계좌, 사업자등록증, 대표자 신분증 제출
4. 심사 승인 후 "내 상점 > 상점 정보" 이동
5. 자동결제 MID의 API 개별 연동 키 2종 확보 (테스트/라이브 각각):
   - **Secret Key** (서버용, 백엔드에서만 사용) — 예: `test_sk_...` / `live_sk_...`
   - **Client Key** (프론트 SDK용) — 예: `test_ck_...` / `live_ck_...`
   - 두 키는 반드시 같은 자동결제 MID에서 발급된 한 세트여야 한다.

**참고:** 테스트 키로 먼저 시작 권장. 라이브 전환 시 SSM만 재주입.

---

### 2. SSM `/academy/api/env`에 Toss 환경변수 주입

**왜 내가 못하나:** 키 값 자체를 1단계 이후에만 얻을 수 있음.

키를 로컬 보안 파일로 받은 뒤에는 값을 명령행이나 로그에 노출하지 않는 전용
스크립트를 우선 사용한다.

```powershell
# Phase A: 테스트 키 저장 + 카드 등록 검증. 실제 자동결제는 계속 OFF.
pwsh scripts/v1/set-toss-billing.ps1 `
  -Mode Test `
  -ClientKeyFile C:\secure\toss-client-key.txt `
  -SecretKeyFile C:\secure\toss-secret-key.txt `
  -RefreshInstances

# Phase B: 라이브 키 저장 + 실제 자동결제 ON.
pwsh scripts/v1/set-toss-billing.ps1 `
  -Mode Live `
  -ClientKeyFile C:\secure\toss-client-key.txt `
  -SecretKeyFile C:\secure\toss-secret-key.txt `
  -EnableAutoBilling `
  -RefreshInstances
```

운영에서 `TOSS_AUTO_BILLING_ENABLED=true`는 `live_ck_`/`live_sk_` 키 한 세트,
암호문 writer, primary KEK가 모두 준비된 경우에만 서버가 기동된다. 테스트 키로
전역 자동결제를 켜는 것은 부팅 단계에서 차단한다.

`set-toss-billing.ps1`가 현재 SecureString을 메모리에서 읽어 기존
`BILLING_KEY_ENCRYPTION_*` 값을 보존하고, 선택한 키 세트와 enable flag만
변경한다. 이 entrypoint는 shared production mutation lock을 잡고 API refresh의
terminal `Successful`과 public health까지 확인하므로 문서의 값을 복사해
`aws ssm put-parameter`로 직접 덮어쓰지 않는다. refresh 실패·취소·timeout 또는
health 실패는 lock을 남겨 forward-convergence 전 다른 release를 차단한다.
Phase A 확인은 자동결제 disabled, 암호문 writer enabled, primary KEK non-empty를
비밀 값 없이 검증한다. 전 API가 호환 코드의 digest-pinned 이미지임을 확인한
뒤에만 Phase B를 실행하며, refresh 후 `python manage.py audit_billing_fields
--strict`가 성공해야 한다.

#### 빌링키 저장 암호화 상태와 향후 순환

2026-07-27 운영은 `BILLING_KEY_ENCRYPTION_WRITE_ENABLED=true`이고 전용
primary KEK가 주입된 상태다. Toss 키를 넣기 위해 이 flag나 KEK를 끄거나
교체하지 않는다. 아래 2단계 전환 설명은 구버전 fleet에서 암호문 writer를
처음 켜는 경우에만 적용한다.

`BILLING_KEY_ENCRYPTION_WRITE_ENABLED`는 첫 배포와 동시에 켜면 안 된다. 새
바이너리는 평문과 암호문을 모두 읽지만, 이전 바이너리는 암호문을 읽지 못하므로
rolling refresh 도중 자동결제가 실패할 수 있다.

1. **Phase A:** 새 코드를 `BILLING_KEY_ENCRYPTION_WRITE_ENABLED=false`로 배포한다.
2. ASG의 모든 InService API가 새 digest-pinned 이미지이고 migration이 완료됐는지
   `scripts/v1/run-deploy-verification.ps1`로 확인한다.
3. 전용 `BILLING_KEY_ENCRYPTION_PRIMARY_KEY`를 주입한 뒤에만 write flag를 `true`로
   바꾸고 API instance refresh를 한 번 더 수행한다. 운영 설정은 primary key가 없으면
   기동 자체를 거부한다.
4. `python manage.py audit_billing_fields --strict`를 실행해
   `plaintext_billing_key`와 `undecryptable_billing_key`가 모두 0건인지 확인한다. 이
   감사에는 실제 빌링키가 출력되지 않는다.

2026-07-13 운영 읽기 전용 감사에서는 BillingKey가 전체/활성 모두 0건이므로
기존 평문 backfill 대상은 없다. 향후 flag 활성화 시 평문 행이 발견되면 해당 키를
공급사에서 재발급하거나, 별도 검증된 re-encryption 절차로 전환하기 전까지 자동결제를
열지 않는다. 암호문 저장을 시작한 뒤에는 구버전 이미지로의 API rollback을 금지하고
새 이미지로 roll-forward한다.

결제 KEK는 Django SECRET_KEY와 독립적으로 순환한다. 기존 primary가 `K1`, 새 키가
`K2`일 때 rolling fleet 양쪽이 서로의 암호문을 읽게 하려면 아래 3단계를 반드시
지킨다.

1. primary는 `K1`로 유지하고 fallback에 `K2`를 추가해 전 API fleet를 refresh한다.
   이 단계의 writer는 계속 `K1`만 사용한다.
2. primary를 `K2`, fallback을 `K1`로 바꾸고 다시 전 fleet를 refresh한다. 이전/새
   인스턴스 모두 `K1`과 `K2`를 읽을 수 있다.
3. 아래 명령으로 모든 행을 `K2`로 다시 감싸고 strict audit 성공 후에만 fallback
   `K1`을 제거해 마지막 refresh를 한다.

명령은 빌링키 원문을 출력하지 않으며 하나라도 복호화할 수 없으면 쓰기 전에 전량
중단한다.

```bash
python manage.py rotate_billing_key_encryption
python manage.py rotate_billing_key_encryption --execute --confirm-live
python manage.py audit_billing_fields --strict
```

**주의:**
- 비밀번호/키에 bash 특수문자(`$`, `&`, 백틱) 없는지 확인 — core.md §7 규칙.
- ASG refresh 약 3~5분 소요 (MinHealthy=100%라 무중단).

---

### 3. Toss 대시보드에 웹훅 URL 등록

**왜 내가 못하나:** Toss 가맹점 계정 로그인 필요.

**무엇을 하나:**
1. Toss 가맹점 관리자 → **개발자 센터 > 웹훅** 메뉴
2. "웹훅 추가" 클릭
3. URL: `https://api.hakwonplus.com/api/v1/billing/webhooks/toss/` (끝 슬래시 필수)
4. 이벤트 구독:
   - **Payment.Status.Changed** (결제 상태 변경)
   - **Billing.Deleted** / `BILLING_DELETED` (빌링키 삭제)
5. 저장
6. Toss 화면에서 "테스트 전송" 클릭
7. 확인:
   ```bash
   # CloudWatch Logs에서 academy-api 로그 필터
   aws logs tail /aws/ec2/academy-v1-api --since 5m --region ap-northeast-2 --filter-pattern "Toss webhook"
   ```
   `Toss webhook received: event=PAYMENT_STATUS_CHANGED` 라인이 보이면 성공.

일반 결제 웹훅에는 HMAC 서명 header가 없으므로 서버는 웹훅 body를 직접
신뢰하지 않고, 로컬에 존재하는 `orderId`만 받아 Toss 결제 조회 API로
상태·금액·결제키를 다시 검증한다. 또한 자동결제 승인이 완료될 때는
`PAYMENT_STATUS_CHANGED`가 오지 않으므로 최초 성공 판정은 자동결제 API의
동기 응답이 정본이고, 타임아웃 등 결과 미확정 건은
`reconcile_processing_payments`로 조회한다.

---

### 4. 실서비스 오픈 테스트

**누적 테스트 시나리오 (Tenant 9999 전용 테스트 데이터만 사용)**

#### 4a. 카드 등록 (테스트 키로)
1. 원장 계정으로 `https://app.hakwonplus.com/admin/settings` 접속
2. 결제수단 섹션 > "카드 등록"
3. Toss 테스트 카드(4330-1234-1234-1234 같은 가상카드)로 등록
4. 백엔드 확인:
   ```bash
   aws ssm send-command --region ap-northeast-2 --targets "Key=tag:Name,Values=academy-v1-api" \
     --document-name AWS-RunShellScript \
     --parameters 'commands=["docker exec academy-api python manage.py shell -c \"from apps.billing.models import BillingKey; print(list(BillingKey.objects.filter(is_active=True).values(\\\"tenant__code\\\",\\\"card_company\\\",\\\"card_number_masked\\\")))\""]'
   ```

#### 4b. 자동결제 수동 트리거
```bash
# 테스트용: next_billing_at을 오늘로 당기고 process_billing 실행
aws ssm send-command --region ap-northeast-2 --targets "Key=tag:Name,Values=academy-v1-api" \
  --document-name AWS-RunShellScript \
  --parameters 'commands=["docker exec academy-api python manage.py process_billing"]'

# 결과 확인
aws ssm list-command-invocations --region ap-northeast-2 --command-id <위_명령_ID> --details \
  --query "CommandInvocations[].CommandPlugins[0].Output" --output text
```
출력에 `[PAID]` 라인이 있고 invoice.status=PAID, BillingKey로 차지된 금액이 Toss 대시보드에 보여야 함.

#### 4c. 라이브 전환
- 2번 단계에서 Secret/Client Key를 `live_sk_...`/`live_ck_...`로 교체
- ASG instance refresh 1회 더 실행

라이브 전환 전에는 테스트/라이브 키를 섞지 않는다. 카드 등록 준비 API도
서버키·클라이언트키가 없거나 환경 prefix가 서로 다르면 503으로 차단한다.

---

### 5. 팝빌 계좌이체 증빙 자동 발급

플랫폼 사업자가 공급자다. 선생님은 구독료 입금 신고에서 사업자 명의 세금계산서,
개인 명의 세금계산서 또는 소득공제용 현금영수증을 선택한다. 다음 순서로 개통한다.

1. [연동신청](https://developers.popbill.com/customer-center/partner-request)에서 전자세금계산서와 현금영수증을 함께 선택한다. 운영자 사업자 정보, 로그인 정보, 담당자 이메일을 등록한다.
2. 이메일로 받은 LinkID와 SecretKey는 환경별 보안 설정에 넣는다. 채팅·Git·명령 인수로 전송하지 않는다. [회원구조](https://developers.popbill.com/guide/taxinvoice/getting-started/member)에 따라 발행 사업자를 연동회원으로 준비한다.
3. [테스트 사이트](https://test.popbill.com)에서 테스트 인증서를 등록하고 격리 결제 시나리오를 확인한다. 국세청 신고는 테스트 환경에서 모의 처리된다.
4. [운영전환](https://developers.popbill.com/customer-center/serviceopen)을 신청해 단가와 계약을 확인한다. 운영 전자세금계산서 메뉴의 관리 → 인증서 관리 → 인증서 등록에서 발행 사업자 명의 전자세금계산서용 또는 지원되는 범용 인증서를 등록한다. 테스트 인증서는 이관되지 않는다. [지원 인증서](https://developers.popbill.com/guide/taxinvoice/introduction/certificate)
5. 운영 계정에서 발행 상품 이용 권한·포인트·국세청 전송 설정과 개인정보 처리방침의 변경 사전 공지를 확인하고 운영 전환한다. 인증서 갱신 시 팝빌에 다시 등록한다.

API 환경은 `BILLING_POPBILL_MODE`(기본 off, 격리 테스트 test, 운영 live),
`BILLING_POPBILL_LINK_ID`, `BILLING_POPBILL_SECRET_KEY`, `BILLING_POPBILL_CORP_NUM`
(숫자 10자리), `BILLING_POPBILL_CORP_NAME`, `BILLING_POPBILL_CEO_NAME`을 사용한다.
`BILLING_POPBILL_RECIPIENT_KEYS`는 쉼표로 구분한 별도 Fernet 키다. 첫 키로
암호화하고 회전 중에는 이전 키를 유지한다. 개발·운영 자격증명과 키를 분리한다.
운영 계좌, 계정, 인증서로 테스트 거래를 생성하지 않는다.

플랫폼 운영자의 입금 확인으로 실제 수납이 커밋되면 팝빌에서 같은 문서번호를 먼저 조회한다.
사업자 정보는 기존 발행 스냅샷을 사용한다. 개인은 휴대전화번호(현금영수증)
또는 성명·주민등록번호·이메일(개인 세금계산서)만 사용한다. 승인번호와 발급 상태를
소유자 화면에 표시하고 지급 수납과 국세청 전송 결과를 각각 관리한다.
응답 유실·잔액 부족·인증서 문제는 팝빌에서 원인을 해결한 뒤 운영자 화면에서
발급 상태 확인·재시도를 누른다. 일일 `process_billing`은 현재 환경과 발행 사업자가
일치하고 수납·입금 확인이 끝난 문서 중 재조회 시각이 이른 순서로 최대 200건을 처리한다.
이전 환경·사업자의 문서는 원래 식별자와 상태를 보존하며 현재 발행자의 처리 한도에서 제외한다.
기존 수동 발급 대기열과 발급 기록은 유지한다. 홈택스로 이미 발급한 건을 일괄 전송하지 않는다.
현금영수증의 거래일시는 팝빌에서 전일·당일만 받으므로 실제 입금일 다음 날까지 확인한다.
기간을 넘긴 건은 거래일을 바꾸지 않고 공급사의 실패를 표시한다. [현금영수증 API 거래일시 규격](https://developers.popbill.com/api-reference/cashbill/api/issue)
테스트는 `apps.billing.tests.test_bank_transfer_api`와 팝빌 게이트웨이 테스트로 검증한다.

---

## 🟡 선택 작업 (Terraform 정합성 — 당장 불필요)

현재 AWS 인프라는 Terraform state 없이 관리되고 있어, 새 리소스를 AWS CLI로 직접 생성했다.
Terraform 관리 체계로 편입하려면:

1. Terraform state S3 버킷 + DynamoDB 락 테이블 생성
2. `terraform import` 로 기존 모든 리소스를 state에 편입
3. `backend "s3"` 블록 활성화 (versions.tf)

`billing_schedule.tf` 파일은 참고용으로 남아 있다. 지금 `terraform apply`하지 말 것 (기존 ASG/ALB/Batch 리소스 충돌).

---

## 참고

- Toss 공식 문서: https://docs.tosspayments.com/
- 빌링 API: https://docs.tosspayments.com/reference/billing
- 웹훅 이벤트: https://docs.tosspayments.com/reference/using-api/webhook-events
- 로컬 테스트:
  ```bash
  cd backend && source .venv/Scripts/activate
  python manage.py test apps.billing.tests.test_payment_service apps.billing.tests.test_webhook
  ```
