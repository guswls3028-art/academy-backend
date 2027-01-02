# 장애 대응 런북

**Version:** V1.11.29 | **최종 수정:** 2026-08-20

> 모든 AWS 명령은 `scripts/v1/run-with-env.ps1 --` 접두사를 사용한다.
> 아래에서 `RUN_ENV`는 이 접두사의 줄임말이다:
> ```
> powershell -File scripts/v1/run-with-env.ps1 --
> ```

### 운영 데이터 긴급 확인 (인증 재요청 없이)

Academy 담당 작업에는 이미 설정된 `C:\academy\backend\.env`의 AWS 인증 경로를
우선 사용한다. 비밀번호나 키를 채팅으로 다시 요청하거나 문서·명령 출력에 복사하지
않는다. 새 개발 계정이 필요하다고 가정하지 말고 아래처럼 현재 신원을 읽어 확인한다.

```powershell
pwsh -NoProfile -File C:\academy\backend\scripts\v1\run-with-env.ps1 -- aws sts get-caller-identity
```

운영 DB의 사실 확인은 격리 개발 DB를 운영 DB에 연결하는 방식이 아니라, 공식
`scripts/v1/core/ssot.ps1`의 `Load-SSOT -Env prod`와
`scripts/v1/core/remote.ps1`의 `Invoke-ApiSsmDockerExec`를 이용해 현재 운영
API 컨테이너 안에서 tenant 및 정확한 객체 ID로 제한한 **읽기 전용** Django
조회로 수행한다. `scripts/v1/resources/api.ps1`을 먼저 dot-source해야 해당
SSM 함수가 운영 API 인스턴스를 찾는다. 이 PowerShell 조회 스크립트는
`run-with-env.ps1 -- pwsh -NoProfile -File <조회 스크립트>`로 실행한다.
표준 출력은 필요한 ID·상태·건수로만 제한하고 학생 이름·연락처·답안 원본,
환경변수와 SSM 비밀값은 남기지 않는다. SSM 명령 ID와 조회 시각을 기록해
사후 검증할 수 있게 한다. 인증/SSM 호출이 실패하면 기존 설정과 권한 상태를
진단하고, 무작정 별도 운영 계정을 만들거나 개발 런타임의 운영 접근 차단을
해제하지 않는다.

운영 데이터 변경은 조회와 별개다. 정확한 tenant·시험·제출 ID, 영향 건수,
정답/원본 근거, 기존 수동 수정 여부를 먼저 확인하고 소유 절차의 잠금·보존·
rollback·변경 후 재조회 조건을 따른다. 특히 OMR 정답표가 없을 때는 학생
마킹 빈도나 대화 속 추정만으로 정답 또는 성적을 생성하지 않는다. 정답표가
후등록되면 정답 저장 API의 재채점 결과와 검토 잔여 건수를 읽어 확인한다.

---

## 0. 사용자 오류 및 운영 상태 점검

서울 리전의 EventBridge 규칙 `academy-v1-dev-alerts-fast`는 5분마다 사용자 오류와
메시징 상태를, `academy-v1-dev-alerts-full`은 매시 2분에 전체 규칙을 점검한다.
2027-01-02 GitHub 예약이 4시간 16분 29초 동안 생성되지 않은 사례가 있어
예약 시작을 AWS로 옮겼다. [GitHub 예약 지연 안내](https://docs.github.com/en/actions/how-tos/troubleshoot-workflows)와
[EventBridge 예약 규칙](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-create-rule-schedule.html)을 참고한다.
GitHub `Dev Alerts Cron`은 main에서 명시한 수동 실행에만 사용한다. 예약 시각과 실제
완료 시각은 다를 수 있다. Lambda 로그 `/aws/lambda/academy-v1-dev-alerts`의 UTC slot과
release, SSM 숫자 출력, 운영 감사 `cron.check_dev_alerts`의 실제 성공 시각과
`dry_run=false`, `rules`를 대조한다. 시각 비교 시 한국 시간으로 맞춘다.
수동·모의 실행은 자동 주기 증거에서 제외한다.

V1이 검증 성공 manifest를 main에 올린 뒤 API digest와 Git SHA만 기존 DynamoDB
잠금 테이블의 전용 행 `__dev_alerts_release_v1__`에 복제한다. Lambda는 이 행을
읽기만 하며 운영 API 그룹의 Healthy/InService 한 대에 고정 SSM 문서만 실행한다.
ECR 승격 결과와 복제본이 다르면 실행을 중단한다. 태그는 대조에만 쓰며 이미지
선택에 사용하지 않는다. 마지막 성공 manifest와 복제 단계를 함께 확인한다.
수동 실행과 예약 모두 `__dev_alerts_lease_v1__`의 조건부 잠금을 사용한다.
처리한 예약 시각은 보존하고 중복·역순 실행은 생략한다. 중단된 잠금은 10분 뒤에
회수할 수 있다. 지연 이벤트를 일괄 재생하거나 잠금을 직접 삭제하지 않는다.

**설치·갱신과 장애 복구**

1. 담당자는 배포 대기열과 잠금, 마지막 V1의 운영 검증 및 manifest 복제를 확인한다.
   API 변경 없이도 실행자·메일 어댑터·고정 SSM 스크립트 변경 시 같은 절차로 재배포한다.
   Linux에서 `python3.12 scripts/v1/dev_alert_clock/bundle.py clock.zip`으로 패키지를
   검증하고 출력된 SHA-256을 보관한다. 단위·계약 검사는 `tests/test_dev_alert_clock.py`,
   `tests/test_dev_alert_infrastructure.py`와 운영자 메일 검사를 사용한다.
2. 승인된 운영 계정, 최신 clean main과 검증된 패키지에서
   `python -B scripts/v1/dev_alert_clock/deploy.py paused --sha256 <검증한 SHA-256>`을
   실행한다. CloudFormation은 비공개 패키지 저장소, 최소 권한 실행 역할, 고정 문서,
   함수, 비활성 규칙과 경보를 관리한다. 도구는 공용 배포 잠금과 source freshness를
   확인한다. 같은 도구에 `live`를 지정하면 실제 발송·예약 없는 전체 점검과 구독 및
   봉인된 합성 문의 검증을 통과한 뒤 두 규칙을 활성화한다.
3. 실제 두 종류의 성공 로그·감사와 `Academy/DevAlerts`의 `FastSuccess`,
   `FullSuccess`를 확인한다. 두 경보가 OK일 때만 같은 도구의 `monitored`로
   기존 운영 SNS 경보를 켠다. 각 주기 두 구간 연속 성공 신호가 없으면 누락으로
   처리한다. 예약·권한·실행기 자체의 장애도 관측한다. 경보를 수동 해제하지 않는다.
4. 장애 시 규칙의 대상과 상태, Lambda 오류·호출, API 가용 상태, digest와 승격 기록,
   잠금과 메일 대기·완료 기록을 대조한다. 실패한 단계만 복구한다. 잘못된 배포는
   `paused`로 중단하고 검증된 소스를 정상 PR로 복원해 위 절차를 반복한다.
   대기 중인 메일과 과제 복구 기록은 유지한다. 새 예약을 병행하거나 이미 처리한
   안내를 재발송하지 않는다.

크론은 성공한 릴리스 manifest의 API digest가 호스트에 있으면 그대로 실행한다.
새 digest이거나 로컬 이미지가 정리됐으면 ECR 인증 후 해당 digest를 받는다.
두 경우 모두 실행 직전에 SSM에서 운영 설정을 다시 읽는다.

일반 실행에서는 PDF 정리, 푸시 처리, 사용자 오류 검사, 운영자 메일 전달을 시도한다.
앞 단계가 실패해도 다음 검사를 수행하고, 한 단계라도 실패하면 크론이 실패한다.
이전 이미지에 PDF 정리 명령이 없으면 그 단계만 건너뛴다. `dry_run=true`는
PDF 정리·푸시·메일 등록과 발송을 생략하고 알림 규칙을 평가한다. 실패한 단계는 SSM
출력에서 확인하고, 오류 검사 자체의 결과는 `cron.check_dev_alerts`에서 확인한다.

**과제 변경 후 진도 복구** — 일반 실행에서 승인된 API 이미지가
`recover_homework_progress`를 제공하면 기존 검사 뒤에 실행한다. 구버전과
`dry_run=true`는 건너뛴다. 진도 처리 여부는 SSM의 `homework_progress` 출력으로
확인한다. `cron.check_dev_alerts` 성공만으로 이 단계를 판정하지 않는다.

빠른 입력, 종이 과제 상세 점수, 합격선·만점 변경으로 바뀐 1차 점수, 과제 완료 인정·취소가
대상이다. 승인·취소는 교사 결정과 원점수를 따로 대조한다. 온라인 제출 사실까지 반영하는
상세 수정과 구버전 쓰기는 이 대기 건수만으로 판정할 수 없다.

- 기한에 도달한 최대 50개 버전을 오래된 순으로 확인한다. 30초가 지나면 추가
  작업을 시작하지 않는다. 잠긴 건은 남겨 두고, 실패하면 15초에서 최대 5분까지
  재시도 간격을 늘린다. 여러 실행이 같은 버전을 조회해도 잠금을 얻은 뒤
  다음 시도 시각을 다시 확인한다. 새 점수로 교체된 버전은 즉시 처리한다.
  실제 재시도 시점은 다음 예약 실행에 달려 있다.
- 실패 3회 이상 또는 최초 대기 5분 이상 남은 건이 있거나 커밋 오류가 발생하면
  명령과 워크플로가 실패한다. `overdue_or_repeated`, `oldest_seconds`,
  `max_failures`, `errors`와 API 로그의 버전을 대조한다. 단일 원인의 여러 건도
  함께 확인한다. 학원·수강·차시 관계 불일치는 자동 교정하지 않는다.
- 복구 직전의 기준 초과 건수, 가장 오래된 대기 시간(초), 최대 실패 횟수는
  `before_overdue_or_repeated`, `before_oldest_seconds`, `before_max_failures`에서 확인한다.
  복구 후 잔여 0건이어도 직전 대기가 길었다면 이전 실행과의 간격을 대조한다.
  `elapsed_ms`는 이번 명령의 처리 시간이며 예약 대기는 포함하지 않는다.
  전후 집계 사이에 새 저장이나 동시 처리가 가능하므로 두 건수의 차이를 복구 성공
  건수로 사용하지 않는다. 실제 완료는 `recovered`로 확인한다.
- 원인을 해소하고 다음 정상 실행 후 해당 행의 상태와 클리닉·진도를 재조회한다.
  대기 행 수동 삭제, 일괄 재채점, 안내 재발송은 복구 절차에 포함하지 않는다.
  구버전 복귀 중에는 대기 테이블을 유지하고, 해당 시간의 원본 변경은 별도로
  대조한다. 구버전에서 새로 수정한 모든 행에 대기 기록이 생기지는 않는다.
  [반영 범위와 판정](../../domain/homework-grading.md)을 참고한다.

**구버전 저장 구간의 읽기 전용 대조**

1. 구버전 쓰기가 가능했던 시작과 종료 시각 및 버전을 확인한다. 해당 구간의
   저장·실패 이력과 원본으로 학원·차시·수강 조합을 확인한다. 수정 시간만으로
   누락이 없다고 판정하지 않는다. 대상이 불명확하면 확대를 보류한다.
2. 확인된 점수 기준 조합마다 해당 명령을 지원하는 이미지에서
   `python manage.py check_homework_progress --tenant-id <학원ID> --session-id <차시ID> --enrollment-id <수강ID>`를 실행한다.
   이 명령은 정책이나 대기 기록을 생성하지 않으며 재계산과 외부 발송을 하지 않는다.
   현재 정규 적용 차시·활성 수강·현재 과제의 1차 점수 근거가 필요하다. 다른 학원,
   퇴원·제거, 정책 부재·범위 밖, 미반영 대기 중, 진도 누락은 일치로 판정하지 않는다.
3. `homework_passed=matched`는 해당 시점의 과제 통과 여부만 일치한다는 뜻이다.
   강의 집계·클리닉·교사 인정·발송 이력은 각각 별도 대조한다. 불일치 시 동시 수정과
   원인을 먼저 확인한다. 대기 건은 기존 복구 후, 대기가 없으면 확인된 범위의 정상
   재계산 후 같은 명령과 역할별 화면으로 다시 검증한다. 전체 재계산은 하지 않는다.

- API 사용자 경로의 HTTP 5xx
- 브라우저 React/window/unhandled-rejection 오류
- 공용 `문제 신고` 모달 접수
- 관리자·선생님 개발자 메뉴의 `[BUG]` 제보

운영자는 /dev의 운영 상태 점검과 감사 로그에서 결과를 확인한다. 이전 Slack 설정은
읽지 않는다. SMS·알림톡·푸시로 운영 오류를 보내지 않는다. 제품 푸시 처리와
학부모 알림톡은 기존 절차를 유지한다.

### 운영자 메일 전달

정기 실행과 일반 workflow 수동 실행만 `--queue-mail`을 사용한다. 운영 콘솔의
수동 점검과 모의 실행은 발송하지 않는다. [개발자 문의](../dev-console-inbox.md)와
자동 오류 그룹, 운영 규칙이 감지한 항목을 묶는다. 직접 신고와 버그는 접수 시
등록하므로 오류 검사에서 다시 보내지 않는다. 동일한 운영 문제는 현지 날짜별로
한 번 알리고 같은 규칙에서 새로 발견한 문제는 추가한다. 점검 시각별로 달라지는
잔액·건수만으로는 다시 보내지 않는다.

운영 AWS의 서울 리전 `academy-ops-alerts`에 본인의 확인된 이메일 구독만 있는지
확인하고, 백엔드 저장소 변수 `ACADEMY_DEVELOPER_MAIL`을 `enabled`로 켠다.
기존 인프라 경보와 배포 실패 알림도 이 주제를 쓴다. 저장소 변수는 수동 실행에서 직접 읽고
AWS 예약은 배포 시 Lambda에 복사한 스위치와 고정값을 사용한다. 변수만 바꾸면 AWS 예약에는
반영되지 않는다. 구독 변경 전 두 경로의 발송을 끄고 AWS 쪽도 paused로 전환한 뒤
진행 중인 실행이 끝날 때까지 기다린다. 다른 수신처를 공유하지 않는다.
확인된 운영자 구독 ARN의 SHA-256 소문자 16진수(UTF-8, 줄바꿈 제외)를 저장소 변수
`ACADEMY_MAIL_SUBSCRIPTION_SHA256`에 설정한다. 주소나 ARN 자체는 기록하지 않는다.
실행자의 `sns:ListSubscriptionsByTopic`은 해당 주제에만 허용한다. 상세 메일 발행 직전
단 하나의 확정 email 구독과 고정값이 일치하지 않으면 발행·완료 처리를 중단한다.
구독 상태와 권한을 복구한 뒤 AWS 설정을 다시 반영하고 검증한다. 수동 실행에서만
고정값 제거 시 건수 전용 방식으로 복귀한다. AWS 예약은 건수만 있어도 구독을 검증한다.
발송 중지 중에도 대기 기록은 보존된다. 구독이 해지되거나 반송되면 SNS 접수만으로
수신을 보장할 수 없다.

검증된 API 이미지가 최대 500개까지 15분 동안 예약하고 예약은 Lambda 실행 역할, 수동은 main 실행자가 OIDC로 발행한다.
본문 합계는 14,000바이트 이내로 묶는다. 매 실행의 임시 공개키로 본문을 봉인하고
실행자 메모리에서만 열어 SNS SDK 또는 수동 발행 명령의 표준 입력으로 넘긴다. SSM과 실행 로그에
고객 원문을 출력하지 않는다. API 인스턴스에 발행 권한을 추가하지 않는다. 이전 이미지는
건수만 발행하고 명령이 없으면 발행을 생략한다. 배포 후 발송과 구독 고정을 켜고
`dry_run=true`로 실행하면 구독 검증과 합성 문의의 연락처 표시, 인증번호 가림,
봉인·복호화·본문 조립을 확인한다.
실제 예약·발행·완료 기록은 하지 않는다.
SNS 접수 성공 후에만 해당 예약에 완료 시각을 기록한다. 완료 응답이 유실되면
같은 예약의 완료 기록만 재시도한다. 처리 실패는 Lambda 또는 수동 실행 실패로 드러난다.
연속 실패 시 해당 실행의 전달 단계, 활성 구독, 발행 권한, API 상태를 확인한다.
미완료 예약은 만료 후 다음 정상 실행이 회수한다. 발행 성공 직후 장애로 완료 기록이
남지 않으면 같은 안내가 다시 올 수 있다. 수신 확인은 메일함의 실제 도착으로 판정한다.

### 점검 결과 읽기

`check_dev_alerts`는 최근 이틀의 자동 오류를 테넌트·요청 방식·경로·오류 유형별로
15분 단위로 묶는다. 직접 신고와 버그 게시물은 각각 별도로 센다. 점검 실행은
신고를 처리 완료로 바꾸지 않는다. 같은 사건은 조회 기간 안에서 반복 집계될 수
있으므로 여러 실행 건수를 합산하지 않는다. 과거 발송 기록으로 집계를 줄이지 않는다.

`cron.check_dev_alerts`의 성공은 검사 완료를 뜻한다. 발견 규칙 수는
`triggered_rule_count`, 규칙별 건수는 `rule_counts`, 최근 30분 동안 큐 삭제가
실패한 서로 다른 작업이나 출결 접수 실패가 두 건 이상인 경우의 건수는
`repeated_failures`에 남는다. 이전 출력과의 호환을 위해 `delivery_status` 값은
`not_attempted`로 유지한다. 감사 목록의 요약에는 발견된 규칙 이름과 건수를 표시한다.
자동 실행과 관리 화면에서 사용하는 `--silent`는 규칙 이름과 결과 행 수만 출력한다.
문의 제목·본문과 테넌트별 상세는 CI·SSM 출력과 점검 요약에 넣지 않는다.

운영 권한이 있는 사용자의 `GET /api/v1/core/dev/dashboard/`는 `latest_check`에
`cron.check_dev_alerts` 전체 점검(`rules=["all"]`, `dry_run=false`) 중 가장 최근 결과를
반환한다. 점검 시각·성공 또는 실패·요약·발견 규칙 수만 제공하며 오류 원문과 감사
데이터는 추가로 노출하지 않는다. 점검 이력이 없으면 `null`, 실패 등으로 집계하지 못한
규칙 수는 `null`이다. 점검 성공이 메일 수신 확인을 뜻하지는 않는다.
`test_dev_dashboard_billing_metrics`에서 모의·부분 점검 제외, 실패와 건수 누락을 검증한다.

알 수 없는 규칙, 규칙 평가 오류, 감사 저장 실패는 종료 코드 1로 처리한다.
일부 검사에 실패해도 다른 규칙을 점검한다. 이때 성공적으로 확인한 건수는 실패 감사에도 남긴다.
`--dry-run`도 같은 기준을 적용한다. `audit_failed_24h`는 자체 점검 실패를
집계하지 않는다. 실패한 규칙과 예외 종류를 확인해 원인을 해소하고 재검사한다.
`apps/core/tests/test_dev_alerts_command.py`와
`apps/core/tests/test_user_incident_monitoring.py`에서 무전송과 과거 설정 무시,
반복 집계, 민감정보 보호, 평가·감사 실패를 검증한다.

`work_record_date_anomalies` 룰은 최근 35일의 급여관리자 수기 생성·수정 감사를
검사한다. 생성 로컬 날짜와 다른 매월 1일에 추가됐거나, PATCH로 날짜 또는 직원이
옮겨진 결과가 같은 테넌트·같은 날짜의 서로 다른 직원 2명 이상에 남아 있는 경우에만
검토 경고를 낸다. 수정 경고에는 record ID와 이전/이후 날짜·직원 ID를 함께 싣는다.
이는 날짜 오류 확정이나 자동 정정이 아니다. 정상적인 단일 과거 입력은 경고하지
않으며, 삭제되었거나 다른 날짜로 정정된 행도 현재 상태 재확인에서 제외한다.
근무기록도 매번 현재 상태를 기준으로 집계한다. 반복 점검으로 근무기록을
변경하거나 검토 대상에서 제외하지 않는다.
이전 버전은 수기 생성·삭제 감사를 남기지 않았으므로 날짜·시간·금액만으로 실제
근무일을 추정해 복구하지 않는다. 원본 출퇴근 자료나 독립적인 사용자 확인이 있을
때만 정확한 record ID를 대상으로 정정한다. 회귀 계약은
`apps/core/tests/test_work_record_date_alerts.py`와
`apps/domains/staffs/tests/test_work_record_audit.py`가 소유한다.

Django 뷰에서 경로·객체가 없거나 권한이 없으면 기본 처리기가 각각 404와 403을 반환한다.
허용된 출처의 클라이언트도 같은 상태를 읽을 수 있다. 이 두 응답은 서버 장애 집계에서
제외한다. 예상치 못한 예외는 상관 ID를 담은 500으로 반환하고 운영 응답에 내부 오류
메시지를 싣지 않는다. 회귀 검사는 `apps/api/common/tests/test_unhandled_exception.py`에 있다.

5xx 폭주가 장애 중 DB 부하를 증폭하지 않도록 같은 테넌트·경로·오류 유형은 API
프로세스별 60초에 1건만 bounded 비동기 큐로 감사 로그에 저장한다. 사용자 응답은
DB INSERT를 기다리지 않으며 PII 없는 동일 신호를 애플리케이션 로그에도 남긴다.
원시 요청 횟수는 CloudWatch/Sentry에서 확인한다. `academy-api-UserImpact`
composite alarm은 인프라 관측 신호로 유지하지만 `Dev Alerts Cron`이 이를 휴대전화
문자로 변환하지 않는다.

```powershell
# 사용자 오류와 메시징 상태 점검. 전체 운영 룰까지 보려면 full_rules=true 추가.
gh workflow run dev-alerts-cron.yml -f dry_run=true
Start-Sleep -Seconds 3
$runId = gh run list --workflow dev-alerts-cron.yml --event workflow_dispatch --limit 1 --json databaseId --jq '.[0].databaseId'
gh run watch $runId --exit-status
```

진단 시 `OpsAuditLog`의 `user_incident.*`와 `cron.check_dev_alerts`를 확인한다.
과거 `alerts.user_incident_slack`, `alerts.work_record_date_slack`,
`alerts.user_incident_sms*`는 기존 감사 이력으로 보존하며 재발송하지 않는다.

---

## 0-A. 제품 알림톡 오수신·대량 발송

모르는 수신자 제보가 오면 먼저 원 업무 tenant를 `MESSAGING_DISABLED_TENANT_IDS`에,
정확한 제보 번호를 `MESSAGING_RECIPIENT_DENYLIST`에 넣고 API와 messaging worker가
새 값을 읽었는지 확인한다. 연락처 수정만으로 이미 생성된 outbox/SQS가 사라지지 않으므로
tenant hold와 recipient denylist를 모두 유지한 채 아래 read-only 진단을 실행한다.

tenant hold는 고객 설정이나 온보딩 승인에 쓰지 않는 긴급 사고 전용이다. 두 SSM JSON을
손으로 따로 편집하지 말고 아래 스크립트로 같은 값을 원자적 순서로 반영한다. 스크립트 성공은
SSM 갱신까지만 뜻한다. API와 messaging worker를 공식 런타임 절차로 각각 refresh한 뒤 두
프로세스의 exact hold set과 health를 readback해야 적용 완료다. 해제도 동일한 절차와 검증을
거치며, 고객이 직접 끈 `Tenant.messaging_is_active` 값은 변경하지 않는다.

```powershell
pwsh scripts/v1/set-messaging-tenant-hold.ps1 `
  -TenantId <tenant-id> `
  -Mode hold `
  -AwsProfile <approved-operator>

# 해제 전 아래 진단과 active queue/provider 확인을 끝낸 뒤에만 실행
pwsh scripts/v1/set-messaging-tenant-hold.ps1 `
  -TenantId <tenant-id> `
  -Mode release `
  -AwsProfile <approved-operator>
```

```powershell
python manage.py diagnose_messaging_incident `
  --tenant-id <tenant-id> `
  --recipient <exact-phone> `
  --origin-id <excel-or-batch-job-id> `
  --since-hours 72 `
  --provider
```

결과의 `outbox.statuses`, `delivery_log.statuses`, `linkage`, `provider.status_codes`를
함께 본다. 출력에는 번호·본문·계정 비밀·provider ID가 없으므로 incident evidence로
보존할 수 있다. provider 조회 범위는 KST 달력 날짜이며 외부 HTTP 요청 URL 로그도
억제된다. `outbox.sent`는 SQS 접수일 뿐 최종 전달 성공이 아니고,
`delivery_log.sent`도 provider 접수 성공이다. provider 결과가 `sending`/`ambiguous`이거나
조회 오류이면 중복 피해 방지를 위해 자동 재발송하지 않는다.

공급자 계정 일일 안전 한도는 KST 기준 기본 900건이다. 한도 도달 행은
`provider_daily_dispatch_quota_deferred`로 다음 날 00:05에 이월되므로 failed로 수동
재생성하지 않는다. 계약 한도가 바뀌면 `MESSAGING_PROVIDER_DAILY_DISPATCH_LIMIT`을
실제 provider 한도보다 안전 여유를 둔 값으로 조정하고 API runtime readback,
`operations/status.rate_limit_provider_daily`, 다음 due claim을 확인한다.

hold 해제 전에는 연락처 정본, active outbox, SQS visible/inflight/delayed, provider pending,
최근 tenant log, denylist readback을 모두 확인한다. 제보 번호 denylist는 incident 보존과
사업자 확인이 끝날 때까지 별도로 유지할 수 있다.

---

## 1. API 500 급증

### 증상
- 사용자가 "서버 오류" 화면을 보고 보고
- `/health` 또는 `/healthz` 실패
- CloudWatch에서 5xx 급증

### 즉시 확인 (30초)
```bash
# 헬스체크
curl -s https://api.hakwonplus.com/healthz
curl -s https://api.hakwonplus.com/health

# 최근 배포 확인
gh run list -w "v1-build-and-push-latest.yml" -L 3
```

### 즉시 조치 (5분)

**경우 A: /healthz 실패 (앱 자체 다운)**
```bash
# ASG 인스턴스 상태 확인
RUN_ENV aws autoscaling describe-auto-scaling-groups \
  --auto-scaling-group-names academy-v1-api-asg \
  --query "AutoScalingGroups[0].Instances[*].{Id:InstanceId,Health:HealthStatus,State:LifecycleState}" \
  --output table

# 인스턴스가 Unhealthy → ASG가 자동 교체함. 기다린다.
# 인스턴스가 없음 → ASG min 확인
RUN_ENV aws autoscaling describe-auto-scaling-groups \
  --auto-scaling-group-names academy-v1-api-asg \
  --query "AutoScalingGroups[0].{Min:MinSize,Desired:DesiredCapacity}" \
  --output table
```

**경우 B: /healthz 200, /health 실패 (DB 연결 문제)**
→ **§ 5. DB 장애** 참조

**경우 C: 최근 배포 직후 발생**
→ **§ 6. 배포 실패/롤백** 참조 (이미지 롤백)

### 복구 확인
```bash
curl -s https://api.hakwonplus.com/healthz   # 200
curl -s https://api.hakwonplus.com/health     # 200
```

### 에스컬레이션 기준
- 5분 내 자동 복구 안 되면 롤백 실행
- 롤백 후에도 복구 안 되면 AWS Support 케이스 오픈

---

## 2. 메시징 중복/미발송

### 증상
- 학부모가 같은 문자를 여러 번 수신
- 발송 예정 메시지가 미발송

### 즉시 확인 (30초)
```bash
# SQS 큐 깊이 확인
RUN_ENV aws sqs get-queue-attributes \
  --queue-url https://sqs.ap-northeast-2.amazonaws.com/{ACCOUNT}/academy-v1-messaging-queue \
  --attribute-names ApproximateNumberOfMessages,ApproximateNumberOfMessagesNotVisible \
  --output table

# DLQ 확인
RUN_ENV aws sqs get-queue-attributes \
  --queue-url https://sqs.ap-northeast-2.amazonaws.com/{ACCOUNT}/academy-v1-messaging-queue-dlq \
  --attribute-names ApproximateNumberOfMessages \
  --output text

# 워커 인스턴스 확인
RUN_ENV aws autoscaling describe-auto-scaling-groups \
  --auto-scaling-group-names academy-v1-messaging-worker-asg \
  --query "AutoScalingGroups[0].Instances[*].{Id:InstanceId,Health:HealthStatus,State:LifecycleState}" \
  --output table
```

### 즉시 조치 (5분)

**미발송 (큐에 메시지 쌓임):**
```bash
# 워커 살아있는지 확인 — 인스턴스 0개면:
RUN_ENV aws autoscaling set-desired-capacity \
  --auto-scaling-group-name academy-v1-messaging-worker-asg \
  --desired-capacity 1
```

**중복 발송:**
- SQS visibility timeout이 처리 시간보다 짧으면 중복 발생 가능
- 워커 로그에서 동일 message_id 처리 여부 확인
- 근본 원인 파악 전까지 **워커를 중지하지 말 것** (미발송이 중복보다 위험)

**DLQ에 메시지 있음:**
- DLQ 메시지 내용 확인 후 원인 파악
- 단순 일시 오류면 DLQ에서 원래 큐로 재전송 (AWS 콘솔 > SQS > DLQ redrive)

### 복구 확인
```bash
# 큐 깊이 0으로 수렴 확인
RUN_ENV aws sqs get-queue-attributes \
  --queue-url https://sqs.ap-northeast-2.amazonaws.com/{ACCOUNT}/academy-v1-messaging-queue \
  --attribute-names ApproximateNumberOfMessages --output text
```

### 에스컬레이션 기준
- DLQ 메시지 10개 이상 누적
- 30분 이상 큐 깊이 감소하지 않음

---

## 3. 영상 인코딩 실패

### 증상
- 관리자가 업로드한 영상이 "처리 중" 상태에서 멈춤
- 영상 상태가 FAILED

### 즉시 확인 (30초)
```bash
# Django 관리 명령으로 stuck 영상 확인
RUN_ENV aws ssm send-command \
  --document-name "AWS-RunShellScript" \
  --targets "Key=tag:Name,Values=academy-v1-api" \
  --parameters 'commands=["docker exec academy-api python manage.py scan_stuck_video_jobs"]' \
  --output text --query "Command.CommandId"

# 위 명령 결과 확인 (CommandId 사용)
RUN_ENV aws ssm get-command-invocation \
  --command-id {COMMAND_ID} \
  --instance-id {INSTANCE_ID} \
  --query "StandardOutputContent" --output text
```

### 즉시 조치 (5분)

**PENDING 상태에서 멈춘 영상 (stuck):**
```bash
# stuck 영상 복구 (PENDING → NEW로 리셋)
RUN_ENV aws ssm send-command \
  --document-name "AWS-RunShellScript" \
  --targets "Key=tag:Name,Values=academy-v1-api" \
  --parameters 'commands=["docker exec academy-api python manage.py recover_stuck_videos"]' \
  --output text
```

**FAILED 상태 영상 재시도:**
```bash
# 실패 영상 재인큐
RUN_ENV aws ssm send-command \
  --document-name "AWS-RunShellScript" \
  --targets "Key=tag:Name,Values=academy-v1-api" \
  --parameters 'commands=["docker exec academy-api python manage.py enqueue_uploaded_videos --include-failed"]' \
  --output text
```

**비디오 데몬 워커 자체가 죽은 경우:**
- 비디오 워커는 전용 인스턴스에서 동작 (ASG 아님, 별도 관리)
- SSH 접속하여 docker 컨테이너 상태 확인

### 복구 확인
- 관리자 페이지에서 영상 상태가 COMPLETED로 변경 확인
- 학생 앱에서 영상 재생 가능 확인

### 에스컬레이션 기준
- 같은 영상이 3회 이상 실패
- 30분 이상 경과 후에도 PENDING 상태

---

## 4. 비용 급증

### 증상
- AWS Billing 알림 수신
- 예상 비용 대비 비정상적 증가

### 즉시 확인 (30초)
```bash
# EC2 실행 중인 인스턴스 수 확인
RUN_ENV aws ec2 describe-instances \
  --filters "Name=instance-state-name,Values=running" "Name=tag-key,Values=Name" \
  --query "Reservations[*].Instances[*].{Name:Tags[?Key=='Name']|[0].Value,Type:InstanceType,State:State.Name}" \
  --output table

# ASG desired capacity 확인
RUN_ENV aws autoscaling describe-auto-scaling-groups \
  --auto-scaling-group-names academy-v1-api-asg academy-v1-messaging-worker-asg academy-v1-ai-worker-asg \
  --query "AutoScalingGroups[*].{Name:AutoScalingGroupName,Min:MinSize,Desired:DesiredCapacity,Max:MaxSize,Running:length(Instances)}" \
  --output table
```

### 즉시 조치 (5분)

**ASG가 max까지 스케일아웃된 경우:**
```bash
# 원인 파악: 최근 스케일링 활동 확인
RUN_ENV aws autoscaling describe-scaling-activities \
  --auto-scaling-group-name academy-v1-api-asg \
  --max-items 5 --output table
```
- CPU/메모리 부하 원인 파악 후 해결
- 의도하지 않은 스케일아웃이면 desired를 min으로 재설정

**Batch 작업이 과다 실행:**
```bash
# 활성 Batch 작업 확인
RUN_ENV aws batch list-jobs --job-queue academy-v1-video-batch-queue --job-status RUNNING --output table
```

**ECR 이미지 과다 누적:**
```bash
# 이미지 수 확인
RUN_ENV aws ecr describe-repositories \
  --query "repositories[*].{Name:repositoryName}" --output table

# 특정 repo 이미지 수
RUN_ENV aws ecr list-images --repository-name academy-api \
  --query "length(imageIds)" --output text
```
- lifecycle policy 적용 여부 확인 → 미적용이면 즉시 적용

### 복구 확인
- 인스턴스 수가 정상 수준으로 복귀
- 다음 날 billing 추이 확인

### 에스컬레이션 기준
- 일일 비용이 평소 2배 이상
- 원인 불명의 인스턴스 증가

---

## 5. DB 장애

### 증상
- `/healthz` 200이지만 `/health` 실패 (DB 연결 불가)
- API 응답에서 "database" 관련 에러
- 모든 데이터 조회 실패

### 즉시 확인 (30초)
```bash
# 헬스 엔드포인트로 DB 상태 확인
curl -s https://api.hakwonplus.com/health

# RDS 상태 확인
RUN_ENV aws rds describe-db-instances \
  --query "DBInstances[*].{Id:DBInstanceIdentifier,Status:DBInstanceStatus,Class:DBInstanceClass}" \
  --output table

# 연결 예산 경보 확인
RUN_ENV aws cloudwatch describe-alarms \
  --alarm-names academy-rds-DatabaseConnectionsHigh \
  --query "MetricAlarms[0].{State:StateValue,Reason:StateReason}" \
  --output table
```

### 즉시 조치 (5분)

**RDS 상태가 "available"이 아닌 경우:**
- `modifying` → 진행 중인 변경 완료 대기
- `backing-up` → 자동 백업 중. 일시적. 대기
- `storage-full` → RDS 스토리지 즉시 증설:
  ```bash
  RUN_ENV aws rds modify-db-instance \
    --db-instance-identifier {DB_INSTANCE_ID} \
    --allocated-storage {NEW_SIZE_GB} \
    --apply-immediately
  ```

**RDS 정상인데 연결 실패:**
- Security Group 규칙 변경 여부 확인
- API 인스턴스의 네트워크(VPC/서브넷) 확인
- 최근 인프라 변경이 있었는지 확인
- 로그에 `remaining connection slots are reserved`가 있으면 RDS를
  재부팅하지 말고 먼저 API 컨테이너의 PostgreSQL 소켓 점유와
  `DB_CONN_MAX_AGE` readback을 확인한다.
- 단일 API 컨테이너가 연결을 포화시키고 `DB_CONN_MAX_AGE`가 `0`이
  아니면 `/academy/api/env`의 해당 키만 `0`으로 변경하고
  `pwsh scripts/v1/refresh-api-env.ps1 -AwsProfile default`로
  롤백 보호 교체를 실행한다. SecureString 전체 값은 터미널이나
  보고서에 출력하지 않는다.
- SSM readback, `/healthz`, database-backed `/health`, API 컨테이너의
  PostgreSQL 소켓 감소를 모두 확인한다. 설정이 이미 `0`인데 포화가
  반복되면 관리자 연결로 `pg_stat_activity`의 사용자·클라이언트·상태
  분포를 수집하고 점유 서비스를 격리한다.

**RDS 재시작 필요 시:**
```bash
RUN_ENV aws rds reboot-db-instance \
  --db-instance-identifier {DB_INSTANCE_ID}
```
> 주의: 재시작은 1-5분 다운타임 발생. 최후의 수단.

### 복구 확인
```bash
curl -s https://api.hakwonplus.com/health   # 200 + "database": "connected"
```

`/healthz`는 DB를 확인하지 않으므로 단독 복구 증거로 사용하지 않는다.
`academy-rds-DatabaseConnectionsHigh`는 설정된 평가 기준에 따라 `OK`로
복귀할 때까지 감시한다.

### 에스컬레이션 기준
- RDS 상태가 10분 이상 비정상
- storage-full이 반복 발생
- 데이터 손실 의심

---

## 6. 배포 실패/롤백

### 증상
- GitHub Actions 워크플로우 실패
- 배포 후 `/healthz` 또는 `/health` 실패
- 배포 후 기능 장애

### 즉시 확인 (30초)
```bash
# CI/CD 실행 상태
gh run list -w "v1-build-and-push-latest.yml" -L 3

# 실패한 run 로그
gh run view --log-failed

# 현재 헬스 확인
curl -s https://api.hakwonplus.com/healthz
curl -s https://api.hakwonplus.com/health
```

### 즉시 조치 (5분)

**경우 A: 빌드/푸시 실패 (이미지가 바뀌지 않음)**
- 코드 수정 후 다시 push. 기존 서비스에 영향 없음.

**경우 B: Migration 실패**
- 배포가 자동 중단됨 (deploy-api가 migration에 의존)
- migration 오류 수정 후 다시 push

**경우 C: 배포 후 서비스 장애 → 롤백 필요**

API와 Messaging은 신규 결제·메시징 상태를 구버전 바이너리가 오해할 수 있고
ASG 교체 중 writer를 완전히 멈출 수 없어 image-only rollback을 실행 전에
`STATEFUL_IMAGE_ROLLBACK_BLOCKED`로 차단한다. 원하는 소스를
revert/cherry-pick한 새 커밋으로 빌드·배포하는 roll-forward가 복구 절차다.
AI/Tools/Video처럼 state-machine 호환성 경계가 분리된 서비스만 아래 digest
rollback 절차를 사용한다.

```powershell
# API 예시는 정책을 출력하고 mutation 없이 차단된다.
pwsh scripts/v1/rollback-api.ps1 -AwsProfile default

# 지원 서비스는 -Sha 생략 시 바로 이전 digest, 명시 시 tag -> digest를 검증한다.
pwsh scripts/v1/rollback-ai.ps1 -Sha sha-XXXXXXXX -AwsProfile default
```

롤백 스크립트는 `:latest`를 읽거나 재태깅하지 않는다. 실제 LT/Batch digest에서 출발해 이전 digest를 선택하고, ASG refresh의 `Successful` 종결과 모든 InService 컨테이너 digest를 검증하지 못하면 실패한다.

- API/Messaging: image rollback 차단, 새 immutable image roll-forward
- AI: `rollback-ai.ps1`
- Tools: `rollback-tools.ps1`
- Video Batch: `rollback-video.ps1` (8개 필수 job definition과 CE를 함께 검증)

**Migration rollback:** 기본 금지. 신규 상태값이나 데이터 backfill을 구버전 schema로
되돌리면 데이터 손실과 old/new binary 혼재가 발생할 수 있다. migration별로 검증된
reverse contract, writer quiesce, RDS snapshot, dry-run 결과가 모두 있는 별도 runbook이
없는 경우 schema도 수정 migration을 새로 배포하는 roll-forward로 복구한다. 일반
incident 대응에서 임의의 `manage.py migrate {이전 번호}`를 실행하지 않는다.

### 복구 확인
```bash
# ASG refresh 완료 대기 (5-10분)
RUN_ENV aws autoscaling describe-instance-refreshes \
  --auto-scaling-group-name academy-v1-api-asg \
  --query "InstanceRefreshes[0].{Status:Status,Progress:PercentageComplete}" \
  --output table

# 헬스 확인
curl -s https://api.hakwonplus.com/healthz   # 200
curl -s https://api.hakwonplus.com/health     # 200
```

### 에스컬레이션 기준
- 롤백 후에도 서비스 복구 안 됨
- ASG instance refresh가 실패 또는 10분 이상 진행 없음
