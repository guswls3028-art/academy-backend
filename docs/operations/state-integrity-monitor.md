# 읽기 전용 상태 detector

## 목적과 실행 경계

`check_state_integrity --tenant <정확한 tenant ID>`는 저장된 차시 시험 통과
projection과 현재 정본 계산을 비교하는 운영자 명령이다. API, 학생/교사 화면,
worker, 자동 수정 작업이 아니며 스케줄러에 자동 연결되지 않는다. 실행 권한은
관리 명령을 수행할 수 있는 운영자에게만 있다. 프런트엔드 변경은 없다.

```powershell
python manage.py check_state_integrity --tenant 123 --dry-run
python manage.py check_state_integrity --tenant 123 --limit 1000
```

첫 명령은 검사 결과만 출력하며 DB에 쓰지 않는다. 두 번째 명령은 내부 감사
로그에 상태 전이와 불완전한 검사를 기록한다. 운영자가 Slack 오류 알림을
사용하지 않기로 해 외부 전송과 수신처 설정을 제거했다. 운영자는 명령의 JSON과
감사 로그에서 결과를 확인한다. 제품 알림톡, SMS/LMS, outbox, SQS를 사용하지 않는다.

## 첫 규칙: `session_exam_projection_v1`

소유 코드는 `apps/support/progress/state_detector_dependencies.py`이다.
기존 `SessionProgress`만 읽고 다음 정본에 따라 `exam_passed`를 비교한다.

- 수강·학생·강의·차시·시험의 정확한 tenant/관계 그래프.
- `ProgressPolicy`의 정규 차시 범위 및 정책/시험별 합격 기준.
- `get_target_exam_ids_for_session_enrollment`의 명시적 대상 명단. 대상 명단이
  없는 legacy 시험만 기존 차시 명단 계약을 따른다.
- `SessionProgressCalculator._aggregate_exam_results`의 대표 `Result`, 대표
  `ExamAttempt`, `NOT_SUBMITTED`, 강의별 `ExamLecturePolicy` 기준. 여러 시험은
  모든 대상 시험을 통과해야 한다. `Result` 없는 미응시와 nullable attempt의
  legacy snapshot은 기존 계산 계약을 그대로 따른다.

`calculate`, progress pipeline, 클리닉 해소 서비스는 호출하지 않는다. 정책이나
projection이 없는 경우 새로 만들지 않는다. 이 규칙의 `healthy`는 검사한 기존
projection의 범위에만 해당하며, 미생성 projection이나 제품 전체의 정상 판정이 아니다.

### 정상 예외와 비대상

보강/정책 범위 밖 차시, 명시적 비대상 시험, 비활성/대기 수강, 삭제 학생은
`excluded`로 센다. 해당 시험 또는 출처 없는 legacy 차시의 명시적 클리닉 해소
`MANUAL_OVERRIDE`, `WAIVED`, `CARRIED_OVER`, `SOURCE_REMOVED`, `NOT_SUBMITTED`,
`BOOKING_LEGACY`도 보수적으로 차시 전체를 제외한다. 같은 출처의 최신 차수만
해소 예외를 결정한다. 이전 면제 뒤 새 차수가 열렸으면 과거 면제로 숨기지 않는다.
과제 해소는 숫자 ID가
시험과 같아도 시험 예외로 취급하지 않는다. 이는 점수 합격 인정이 아니다.

과거 실패 attempt, stale `exam_meta`, 최초 완료 이력인 `completed_at`, 예약 취소,
등원 기록 없이 명시적으로 처리된 하원, 자율학습 완료/취소는 점수 통과의 근거가
아니다. detector는 이 필드를 조합해 새로운 제품 규칙을 만들지 않는다.
관련 정본: [시험](../domain/exam-grading.md),
[클리닉](../domain/clinic-booking.md).

### 비동기 갱신과 불완전 검사

v1은 projection/차시/정책/시험/attempt/Result/제출/해소/강의별 정책 갱신과 대상
명단 생성 중 최신 시각부터 5분 동안 재계산 정착을 기다린다. 이 시간은 detector의
보수적 관측 유예이며 worker 완료 SLA나 예약 reminder의 발송 유효시간이 아니다.
최신 또는 대표 attempt가 pending/grading이거나 해당 제출이 아직 처리 중이면
시간 경과와 무관하게 `deferred`다. 처리 지연 자체는 이 규칙의 탐지 대상이 아니다.

정책 누락, 알 수 없는 상태/정책, 불완전 tenant 관계, 잘못 연결된 대표 attempt,
계산 시각 누락, 쿼리 오류와 한도 초과는 검사 실패다. 실패/유예 검사를 `healthy`로
표시하거나 복구로 기록하지 않는다. 이미 확인한 모순은 검사 실패와 별개로 보존한다.

`--limit`은 **페이지당 projection 수**이며 기본 200, 최대 1000이다. 이전 전체
중단 한도와 달리 작은 값을 주어도 샘플 검사로 끝내지 않는다. 한 tenant의 기존
projection을 PK keyset(`id > last_id`, `id ASC`)으로 끝까지 순회한다. OFFSET,
페이지별 새 snapshot, 임의 행 생략은 사용하지 않는다. 최초 snapshot의
`source_count`와 실제 `scanned`가 같을 때만 완전 검사가 가능하며 JSON은
`page_size`, `page_count`, `elapsed_ms`도 제공한다. 페이지 중 실패하면 완료한
prefix의 checked/excluded/deferred와 모순을 보존하지만 전체 healthy/복구를 금지한다.
동시 생성·삭제·수정은 이번 snapshot에 섞이지 않고 다음 검사에서 관측한다.

PostgreSQL snapshot은 전체 페이지를 감싸는 REPEATABLE READ / READ ONLY이며
쿼리별 timeout은 5초다. 페이지 원본 조회 전후, 행 사이 및 검사 종료 시 30초
전체 budget을 확인한다. 실행 중인 쿼리는 최대 statement timeout까지 걸릴 수
있지만 초과 결과를 성공으로 취급하지 않는다. ORM SQL 쓰기도 별도 거부한다.
`state_detector_page.py`는 페이지 안에서 정책·대상·결과·attempt·제출·클리닉·OMR 대기 상태·
강의별 기준을 묶어 읽으며 tenant/page/snapshot 사이에 cache를 공유하지 않는다.
개별 원본 묶음은 기존처럼 500행, 페이지의 원본 종류별 총 메모리 상한은 10000행이다.
초과는 `source_limit_exceeded`/`page_source_limit_exceeded`로 실패하며 샘플 성공으로
바꾸지 않는다. 운영자는 더 작은 페이지 크기로 재검사할 수 있지만 시간·원본
상한을 제거하지 않는다.
복구 안전성 확인용 covered/finding subject 지문 배열은 총 검사행·모순 수에 비례해
유지된다. 따라서 원본 객체의 페이지 제한을 전체 메모리의 상수 크기 보장으로
표현하지 않는다. 실행 전체는 동일한 30초 예산에 묶인다.

합격 계산은 여전히 `SessionProgressCalculator._aggregate_exam_results` 하나가
소유한다. 페이지에서 검증한 `ExamAggregationReadSources`를 전달해 중복 SELECT만
줄이고 정책·명시/legacy 대상·대표/미응시·MAX/AVG/LATEST 계산은 복제하지 않는다.
기존 제품 호출은 인자 없이 같은 ORM 계산 경로를 유지한다. batch/direct 결과의
응시여부·집계점수·합격·전체 metadata 동등성을 테스트한다.
SQLite는 테스트와 `--dry-run`만 지원한다. 감사 기록에는 PostgreSQL autocommit이
필요하며 제품 행은 잠그지 않는다.

## 상태 전이와 감사 기록

`apps/core/services/state_detector.py`는 tenant와 규칙별 PostgreSQL session
advisory lock으로 검사, 직전 상태 비교, 감사 로그 저장을 직렬화한다.
`OpsAuditLog`의 `monitor.state_integrity.transition`에는 상태가 바뀔 때마다
한 건을 저장한다. `monitor.state_integrity.check`에는 검사 실패나 유예를 기록한다.
테넌트가 없거나 잠금을 얻지 못하면 검사를 중단하고 로그를 쓰지 않는다.

| 상황 | 결과 |
| --- | --- |
| 첫 검사에서 모순 없음 | 전이 없음, `audit_status=not_required` |
| 첫 모순 또는 복구 후 재발 | 새 event ID로 `opened` |
| 직전 전이와 같은 상태와 지문 | 기존 event ID 반환, `suppressed` |
| 모순 집합 변경 | `changed` |
| 전체 검사 완료, 직전 모순 대상 모두 검사 또는 명시적 제외, 모순 없음 | `recovered` 한 번 |
| 직전 모순 대상이 사라졌거나 대상 지문 누락 | `previous_subject_missing` 검사 실패, 복구 금지 |

과거 전송 이력은 수정·삭제하거나 재발송하지 않는다. DB 이전 작업은 없다.
종전 `pending`, `unknown`, `failed`, `delivered` 전이도 마지막 관측 상태와
대상 확인에 사용한다. 당시의 전송 결과는 새 검사를 차단하지 않는다.
기존 수신처 누락 기록은 실패한 검사 이력으로 남고 상태 전이를 대신하지 않는다.

`recovered`는 모순이 해소되었거나 대상에서 제외되었다는 뜻이다. 명령은 원본을
수정하지 않는다. 감사 로그에는 tenant 숫자 ID, 규칙명, 상태, 건수, 검사 시간,
오류 코드, SHA-256 지문과 event ID를 남긴다. 학생 이름, 연락처, 점수와 제출
본문은 기록하지 않는다.

JSON에서 `inspection_status`는 complete/deferred/failed, `state`는
healthy/contradiction/unknown으로 유지한다. `audit_status`는 기록 시 `recorded`,
쓰기 실패 시 `failed`, 미시도 시 `not_attempted`이며 나머지 값은 위 표를 따른다.
종전 출력과의 호환을 위해 `delivery_status`는 항상 `not_attempted`로 반환한다.
검사 또는 감사 저장 실패 시 종료 코드는 1이다. 쓰기 오류를 해결한 뒤 같은
테넌트로 다시 실행하면 이미 저장된 전이는 중복 생성하지 않는다. 모순이나 유예도
종료 코드 0일 수 있으므로 검사 완료와 정상 여부는 JSON에서 확인한다.

## 검증

`apps/core/tests/test_state_detector.py`는 원본 불일치, 정상 예외, tenant 경계,
읽기 전용 SQL, 불완전 검사와 복구 금지, 변경·재발·중복 억제, 이전 이력 호환성,
외부 호출 부재, 감사 저장 실패와 재시도, PostgreSQL 읽기 전용 snapshot과
별도 connection의 잠금 경합을 검사한다.
`apps/core/tests/test_state_detector_pagination.py`는 페이지 끝 모순, 중간 실패/timeout,
동시 source 삽입·삭제·수정, 복구 금지, batch/direct 정책 동등성, 메모리 상한과
2256행/12페이지 전체 검사(30초 예산, SELECT600회 이하)를 검증한다.

```powershell
python -m pytest apps/core/tests/test_state_detector.py apps/core/tests/test_state_detector_pagination.py -q --tb=short
```

`apps.api.config.settings.test_pg`와 격리 PostgreSQL/pgvector fixture를 사용하는
공식 quality gate가 migration을 포함한 최종 검증이다. 로컬 모델 스키마 기반
PostgreSQL 테스트만 실행한 경우 이를 전체 migration 검증으로 표시하지 않는다.
