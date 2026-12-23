# 클리닉 개설 방식과 예약 정책

## 참여자 명단과 개인정보

`GET /clinic/participants/`와 참여자 상세는 요청 학원의 학생만 포함한다.
세션이나 수강이 연결되어 있으면 같은 학원이어야 하고 수강은 같은 학생의
것이어야 한다. 연결이 없는 신청은 기존 규칙대로 표시한다. 불일치 건은 조회에서
제외하고 원본은 보관하므로 연결을 바로잡은 뒤 다시 조회한다. 교직원 권한은
현재 요청의 직렬화 과정에서 재사용한다. 학생·학부모에게는 본인·선택 자녀만
표시하고 교직원 메모, 완료 이력, 발송 연락처는 반환하지 않는다.
`tests/test_clinic_participant_onsite_filter_api.py`에서 명단·권한·쿼리 수를 확인한다.

## 학생 예약 마감과 담당자 참조

대표·관리자는 `GET/PATCH /clinic/settings/`에서 학원 공통 마감 규칙을 저장한다.
같은 학원의 활성 교직원은 설정을 조회하고 패스카드 색상·매일 자동 색상·자동 승인 여부를
변경할 수 있다. 예약 방식·간격·최대 체류 시간과 아래 마감 정책은 대표·관리자만 변경한다.
PATCH에 생략한 설정은 유지한다. GET과 PATCH 성공 응답은 모두 현재 설정 전체와
호출자별 `capabilities`를 반환한다. `saved_colors`, `multi_slot_booking_default`,
`capabilities`는 이 경로에서 읽기 전용이다. 권한이 없으면 403, 값이 잘못되면
400이며 함께 보낸 변경도 저장되지 않는다.
`booking_cutoff_mode`가 `none`이면 기존 자동 승인 설정을 따른다.
`previous_day`는 실제 예약 시작일 전날의 `booking_cutoff_time`(한국 시각),
`before_start`는 실제 시작보다 `booking_cutoff_minutes`분 앞선 시각에 닫는다.
두 방식의 초기 입력값은 21:00과 120분이다. 새 학원과 기존 학원 모두 기본 모드는 `none`이다.
세션 응답에는 정책과 개설 시각 기준 `booking_cutoff_at`이 포함된다.
자유지정 회차는 학생이 선택한 실제 시작일·시간으로 마감을 다시 계산한다.

마감 정각부터 학생·선택 자녀의 신청은 `allow_late_requests`가 켜져 있을 때만
기존 승인 대기 명단에 들어간다. 마감 규칙을 적용한 시간대의 실제 시작 이후에는 학생 신청을 닫는다.
교직원은 직접 등록할 수 있다. 정원·수강 자격·동일 시간 중복·일괄 요청의 전체 롤백은
일반 신청과 같다. 학생의 대기 예약 변경도 목적지 회차의 마감을 적용하고, 실패하면 이전 예약을 보존한다.
정책 변경은 이미 저장된 예약의 상태를 바꾸지 않는다. 서버는 접수 당시 마감 후 요청이었는지
`requested_after_cutoff`에 저장하여 재조회 시에도 같은 접수 경위를 표시한다.

학생·선택 자녀의 예약 달력은 운영 종료 시각이 지난 회차를 목록과 건수에서 제외한다.
열려 있는 회차에서도 학생의 신청·예약 변경은 **선택한 이용 구간의 종료 정각**부터 거절한다.
마감 규칙이 없는 학원에서는 자정을 넘긴 회차를 포함해 아직 끝나지 않은 구간을 신청할 수 있다.
직원의 당일 사후 등록과 기존 예약 이력은 유지한다. 학생이 일정을 선택한 뒤 마지막 강의가
종료됐다면 전체 강의용 회차도 새로 신청하거나 변경할 수 없다. 강의 복원 후 다시 신청하면 된다.

교직원은 회차 생성·일괄 생성·수정 시 `notification_teacher_id`로 이 회차의 예약 알림을
받을 교직원 한 명을 지정하거나 null로 해제할 수 있다. 기존 회차는 미지정이다.
`GET /clinic/sessions/notification-teachers/`는 같은 학원의 활성 교직원 중 휴대전화가
등록된 사람의 ID와 표시 이름을 반환한다. 학생은 담당자 설정과 목록을 조회할 수 없다.
담당자가 지정된 회차에 학생이 신청하면, 활성화된 예약 알림톡의 승인 양식으로 해당
교직원에게 참조 한 건을 만든다. 직원 직접 등록·본인이 누른 승인에는 담당자 사본이 없다.
수신번호·소속과 예약 상태는 공급자 호출 직전 재확인한다. 발송이 지연되거나 참조 수신이
취소되어도 예약 상태와 앱 명단은 서버에 저장된 예약을 따른다.
기존 알림 설정과 편집 문구의 처리는 [메시징 정책](../ssot/messaging-policy.md)을 따른다.

새 학원의 `Tenant.clinic_use_daily_random` 기본값은 `True`다. 따라서 새 학원은
패스카드 합격 화면에 날짜 기준 자동 3색을 사용한다. 기존 학원 행의 저장된
`True`/`False`는 변경하지 않으며 관리자는 `/clinic/settings/` GET/PATCH로
선택을 확인하고 바꿀 수 있다. 실제 자동 색상은 서버의 날짜별 결정 함수가
계산하고 `/clinic/idcard/`의 합격 화면에만 적용된다. 예약 확정·승인 대기·예약
필요 상태는 기존 판정과 배경을 유지한다. PATCH 실패는 기존 값을 보존하며
GET을 다시 읽어 확인할 수 있다. 새 인스턴스 기본값과 명시적 `False` 저장
테스트, 패스카드 GET의 상태별 응답으로 검증한다.

마감 후 신청과 승인 알림은 격리 개발에서 합성 계정으로 재현한다. 역할별 승인 양식, 중복 요청·큐 재수신 및 공용 발신 로그 정리 절차는 [개발 실사용 검증](../operations/persistent-development-runtime.md#클리닉-마감-후-예약-알림톡의-개발-실사용-검증)을 따른다.

## 회차별 접수 기간과 강의별 정원

회차를 개설하거나 편집할 수 있는 교직원이 대상 강의를 고르고 접수 기간과 좌석을 설정한다.
일반 회차는 기존처럼 학원 마감 정책과 전체 정원만 적용한다. 학생과 학부모는 로그인한
학생 또는 `X-Student-Id`로 선택한 활성 자녀의 수강 중에서 신청한다. 승인 대기는 이미
좌석을 점유한다. 별도 대기열, 상담 예약, 접수 시각 자동 알림은 만들지 않는다.

- `POST /clinic/sessions/`, `POST /clinic/sessions/bulk-create/`, `PATCH /clinic/sessions/{id}/`가
  `booking_opens_at`, `booking_closes_at`과 `lecture_limits`를 받는다. 생략한 설정은 유지한다.
  시각은 오프셋을 포함한 ISO 8601로 보내며 한국 시각으로 확인한다. 각각 `null`로 해제할 수 있다.
  여러 날짜를 한 번에 만들면 모든 날짜에 같은 절대 시각이 적용된다.
  회차 마감은 시작보다 늦어야 한다. 접수 시작을 지정하거나 회차 시각을 변경할 때는 모든 날짜에서
  학생이 신청할 수 있는 시간이 있어야 한다. 학원 마감이 없으면 운영 종료 전, 마감이 있으면
  고정 시작 또는 자유 지정 마지막 입실에 적용한 학원 마감 전이어야 한다. 늦은 요청이 가능하면
  그 입실 시각 직전까지 허용한다. 겹치지 않으면 400과 해당 날짜·한계 시각을 보고 시작을
  앞당기거나 비운다. 별도 시작 없는 직원 운영과 직접 배정에는 이 제약을 적용하지 않는다.
- 접수 시작 정각부터 신청할 수 있고 마감 정각부터 신청과 예약 변경을 막는다.
  학원의 마감 후 승인 대기 허용도 회차 마감을 연장하지 않는다. 기간 안에서도 학원 마감 정책과
  선택한 구간의 종료 시각을 별도로 검사한다. 직접 취소, 기존 확정과 승인 대기 상태는 유지한다.
  교직원 직접 등록과 일정 변경에는 접수 기간 제한이 없다. 기존 수강·정원·중복 검사는 적용한다.
- `lecture_limits`는 `[{lecture_id, max_participants}]` 배열이다. 빈 배열은 배정을 해제한다.
  지정할 경우 운영 중인 대상 강의 전체를 한 번씩 포함하고 각 정원은 양의 정수이며 합계는 전체
  정원과 같아야 한다. 예컨대 8석을 수학 5석과 물리 3석으로 정하면 수학 5명이 승인 대기 중일 때
  물리 자리가 남아도 수학을 추가할 수 없다. 자유지정은 선택한 모든 구간에서 강의와 전체 정원을
  각각 지킨다. 고정 회차는 승인 대기·확정, 자유지정은 등원까지 포함하는 기존 집계를 따른다.
- 설정을 바꿀 때는 조회한 `updated_at` 전체를 `expected_updated_at`으로 보낸다.
  회차·대상 강의·좌석 귀속은 함께 저장한다. 기존 점유의 강의를 확인할 수 없거나 이미 배정된
  수보다 줄인 경우, 변경 중 다른 교직원이 먼저 저장한 경우는 409이며 기존 설정을 보존한다.
  최신 회차와 참가자의 수강을 확인한 뒤 수정한다. 잘못된 시간이나 합계는 400으로 거절한다.

목록·상세·교직원 트리와 `GET /clinic/sessions/{id}/availability/`는 회차 기간과
`booking_window_state`(`before`, `open`, `closed`), `lecture_limits`, `lecture_availability`를 제공한다.
접수 상태는 회차별 기간만 나타낸다. 강의별 응답은 `lecture_id`, `lecture_title`, `enrollment_id`,
`max_participants`, `remaining_capacity`를 포함한다. 자유지정 회차의 요약은 구간 중 가장 많은
잔여석이며, 실제 선택 범위는 `slots[].lecture_remaining`의 강의 ID별 잔여석을 모두 확인한다.
학생·학부모에게는 본인의 유효한 수강에 해당하는 좌석 정보만 제공한다.

교직원 기본 조회는 전체 배정과 잔여석을 반환하고 `enrollment_id`는 `null`이다.
교직원 전용 `?student_id=12`는 해당 학생의 수강별 좌석을 조회한다. `?student_ids=12,34`는
공통 잔여석에 `eligible_enrollments: [{student_id, lecture_id, enrollment_id}]`를 추가한다.
두 옵션을 함께 쓸 수 없다. 목록은 최대 100명으로 제한한다. 학원 밖이거나 삭제된 학생이
포함되면 404, 학생·보호자의 임의 지정은 403이다. 강의별 정원이 있는 회차의 대상 중 학년과
학교 유형이 맞고 강의·수강이 활성인 경우에만 수강을 반환한다. 신청 시점에 다시 검사한다.

단건 신청과 `change-booking`에서는 대상 강의를 하나만 수강하면 자동 배정하고, 여러 개라면
`enrollment_id`로 명시한다. 학생·보호자 일괄 신청은 `session_enrollments`에 회차 ID별 수강 ID를
보낸다. 교직원 다중 등록은 기존 `enrollment_ids`를 사용한다. 회차마다 다른 수강이 필요하면
회차를 나누어 신청한다. 만석이거나 자격이 바뀌면 다른 강의로 옮기지 않고 전체 요청을 돌려놓아
기존 예약을 유지한다. 좌석을 차지하는 상태로 복구할 때에도 학생·회차를 잠그고 중복·좌석을
다시 검사한다. QR 등원은 이미 확보한 좌석을 쓰며 별도 좌석을 추가하지 않는다.

마이그레이션 `clinic.0024`는 기본값 없는 nullable 열 네 개만 추가한다. 과거 데이터는
변경하지 않는다. 배정을 처음 활성화할 때 같은 학원·학생의 수강에서 확인한 강의 ID를
`seat_lecture_id`로 보존하므로 수강 연결이 사라져도 기존 좌석이 풀리지 않는다.
영구 삭제는 기존 학생별 참가자 정리 경로를 그대로 따른다. 구 API 인스턴스 교체가 끝난 뒤
이 설정을 사용한다. 구 API로 복귀해야 한다면 활성 설정과 예약을 먼저 확인한다.
회귀 검사는 `tests/test_clinic_session_limits.py`에서 접수 경계·좌석 격리·복구·일괄 실패·선택 자녀·
기존 수강 귀속·교직원 조회 비용을 확인하고, PostgreSQL에서는 마지막 자리 동시 요청도 검증한다.

## 당일 합격과 기존 예약

학생·선택 자녀의 패스카드 조회는 한국 날짜와 학생에게 배정된 실제 수업일을
기준으로 당일 판정을 제공한다. 확정 예약이 있고 미해결 대상이 모두 이전
수업에 속할 때, 오늘 배정된 모든 차시에 시험·과제 통과 진도가 있고 실제
응시·제출·채점 근거가 있으면 `today_assessments_passed`가 참이다. 과제는
강의 정책상 통과했거나 모든 배정 과제에 실제 1차 통과 점수가 저장되어야 한다.
후자의 경우 교사가 명시적으로 미완료 처리한 과제가 하나라도 있으면 당일
합격을 표시하지 않는다. 0점도 실제 점수이므로 저장된 통과 판정을 따른다.
점수가 비어 있으면 파일을 제출했거나 교사가 그 파일을 인정했어도 점수 통과
근거로 쓰지 않는다. 점수로 당일 합격을 표시해도 제출·검사 기록은 그대로다.
일정이나 결과가 미확정이면 기존 예약 판정을 유지한다. 이 값은 패스카드 표시 전용이며 `current_result`,
보강 대상 목록·예약·퇴실 권한은 각자의 기존 판정을 따른다.

## 목적과 사용자 흐름

### 수동 통과 복구와 점수 보존

교직원은 전체 미통과 목록의 **해결 완료 포함**에서 직접 수동 통과한 항목을
다시 찾아 취소할 수 있다. 원점수·기존 처리 이력은 보존하고 해당 학생/차시의
클리닉 필요 여부와 학생 성적의 보충 완료 표시를 다시 계산한다. 자동 시험/숙제
통과와 성적 교정에서 만들어진 해소는 이 복구 버튼의 대상이 아니다.

UI는 `POST /progress/clinic-links/{id}/unresolve/`에 목록에서 읽은 원문
`expected_resolved_at`을 보낸다. tenant/교직원 권한 검증 뒤 서비스의 행 잠금 안에서
처리 시각, `MANUAL_OVERRIDE`, 성적 교정 근거 부재를 확인한다. 다른 처리로 바뀌었거나
이미 취소된 항목은 데이터·이력·후속 계산을 바꾸지 않고 `409 clinic_resolution_conflict`를
반환한다. 화면은 새 결과를 조회해 사용자가 다시 확인하도록 안내한다. 잘못된 시각이나
null은400이다. 기존 내부 재시험 처리와 token 없는 API 호출은 기존 계약을 유지한다.

`tests/test_clinic_resolution_progress.py`는 조교의 정상 취소, 원점수/학생 결과/
다른 학생 보존, 반복 요청·자동 통과·성적 교정·시각 변경의 거부, 학생/다른 tenant
차단을 검증한다. 프런트의 PC/390px 흐름과 공식 격리 실사용은 별도 검증한다.

### 개설과 예약

클리닉을 새로 만들 때 교직원은 세부 입력보다 먼저 두 개설 방식 중 하나를
명시적으로 고른다.

- **시간지정 클리닉**(`fixed_slot`): 17:00–18:00처럼 정해진 한 타임을 개설하고
  학생은 그 타임 전체를 예약한다. godmin·tchul의 기존 운영 방식이다.
- **자유지정 클리닉**(`time_range`): 15:00–22:00처럼 운영 범위를 한 번 열고
  학생은 그 안에서 16:00–19:00처럼 실제 등원·하원 시각을 시각적인 시간 축으로
  선택한다. limglish의 독서실형 운영 방식이다.

선택 뒤에만 날짜·운영시간·정원 같은 세부 입력을 보여 주며, 생성 화면의 짧은
설명과 예시가 두 방식의 차이를 전달한다. 수정·복사는 저장된 세션 snapshot을
그대로 열어 기존 일정의 의미를 바꾸지 않는다.

학생이나 교직원이 같은 날짜의
고정 세션 여러 개를 한 번에 선택하면, 각 시간대마다 독립적인
`SessionParticipant`를 만든다. 예를 들어 17:00–18:00과 18:00–19:00을 함께
선택하면 화면에는 17:00–19:00 이용으로 요약하지만 데이터와 정원은 두 세션에서
각각 관리한다.

- 학생은 자신의 계정에 연결된 학생 한 명과 같은 날짜의 시간대 여러 개를
  선택해 신청한다.
- 교직원은 활성 학생 여러 명과 같은 날짜의 시간대 여러 개를 선택해 일괄
  추가한다.
- 기존 단일 생성 `POST /clinic/participants/`와 일정 변경 API는 호환을 위해
  유지한다. 일정 변경은 계속 하나의 새 세션만 받는다.
- 시간대가 하나일 때만 `preferred_start_time`과 `preferred_end_time`을 받을 수
  있다. 여러 세션의 부분 구간을 하나의 희망 시간으로 추정하지 않는다.
- 세션의 `allow_multi_slot_booking`이 `false`이면 학생 한 명은 해당 날짜에
  `pending` 또는 `booked` 예약을 하나만 가질 수 있다. `true`인 세션끼리만
  같은 날짜의 여러 시간대를 예약할 수 있다.
- 여러 시간대를 한 요청으로 선택할 때는 시작 시각 순으로 앞 세션의 종료 시각과
  다음 세션의 시작 시각이 정확히 이어져야 한다. 중간 공백이나 겹침이 있으면
  참가자를 하나도 만들지 않고 `400`으로 실패한다.

프론트엔드 상호작용 계약은 학생 앱
`src/app_student/domains/clinic/README.md`와 선생님 앱
`src/app_teacher/domains/clinic/README.md`가 소유한다.

## API 계약

학생·학부모의 `GET /clinic/idcard/`는 현재 과제 대상에
`can_submit_homework_files`를 함께 반환한다. 유효한 강의의 해당 과제가 제출 가능한
경우에만 온라인 제출을 연결한다. 재개된 과제라도 기존 통과 기록이 파일을 잠근
경우 클리닉 대상은 유지하고 온라인 제출 버튼은 표시하지 않는다. 파일 잠금은
[성적표와 파일 변경 계약](student-grade-report.md)이 소유하며, 기존 클라이언트는
이 필드를 무시할 수 있다. 선택 자녀의 테넌트 범위에서 읽고 실패한 상태를 통과로
만들지 않는다.

`GET /student/sessions/me/`의 클리닉 일정은 학생·선택 자녀와 클리닉 세션이 모두
현재 테넌트에 속한 예약을 읽는다. 개인 예약 시간이 저장돼 있으면 실제 시작일과
시각을 사용하며 자정을 넘는 예약에도 같은 계산을 적용한다. 전체 예약은 개설
시각을 사용한다. 등원, 학습 완료 및 하원은 저장된 상태와 시각을 반영하며, 날짜
기준 숨김도 같은 실제 시작일을 사용한다. 조회는 예약이나 출결을 변경하지 않는다.
실제 예약 및 역할별 재조회는 `test_session_tenant_isolation.py`의 교차 테넌트·자정
경계 검증과 `apps/domains/clinic/tests.py`의 클리닉 대상·제출 가능 여부로 확인한다.

### 교직원 미통과 대상 목록

`GET /api/v1/results/admin/clinic-targets/`는 요청 tenant의 활성 수강과 현재
유효한 자동 ClinicLink를 읽는다. 시험·과제 원본, 강의별 시험 커트라인,
대표 성적·최초 응시·재응시 이력·신뢰도 근거를 요청 단위로 일괄 조회하므로
대상 행마다 같은 정보를 다시 조회하지 않는다. 신뢰도는 최초 응시 meta와
정확한 시험·수강·응시의 meta가 있는 최신 200개 ResultFact 경계를 유지한다.
과제별 커트라인 우선/차시 정책 fallback과 source 없는 legacy 링크의 가장
작은 live regular 시험 표시도 유지한다. 이 조회는 점수·수동 해소·미제출 이력을
쓰거나 재계산하지 않으며, tenant 누락과 다른 tenant 원본은 노출하지 않는다.

자동 링크와 명시적 미응시 시험 모두 `session_label`에 강의명 없이 차시를 표시할
문구를 제공한다. 정규 차시는 정규 번호로 시작하며 별도 제목이 있으면
`3차시 · 분수`처럼 함께 표시한다. 보강 차시는 보강 제목을 쓰고, 반별 차시는
`(A반)` 같은 반 정보를 덧붙인다. 기존 `session_title`은 종전과 같은 형식이다.

`tests/test_clinic_target_bulk_reads.py`는 시험·과제 2행과 700행의 조회 수가
같은지, 최초 점수·재응시·최신 200개 경계와 수동 해소 이력 보존을 검사한다.
기존 대상 목록/미응시 면제/수강 범위 회귀가 권한·미제출·원본 제거 계약을 검증한다.

### 일괄 예약 생성

`POST /api/v1/clinic/participants/bulk-create/`

```json
{
  "session_ids": [701, 702],
  "student_ids": [801, 802],
  "student_request_memo": "두 시간 연속 참여"
}
```

성공하면 `201`과 생성된 참가자 목록을 돌려준다.

```json
{
  "count": 4,
  "participants": []
}
```

- `session_ids`는 중복 없는 1–20개이며 모두 현재 테넌트의 같은 날짜여야 한다.
- 학생 요청은 `student_ids`를 받지 않고 인증된 학생만 사용한다.
- 교직원 요청은 중복 없는 활성 학생 1–100명을 `student_ids`로 명시하거나,
  대상자 목록에서 고른 정확한 활성 수강 1–100개를 `enrollment_ids`로 명시한다.
  두 ID 배열은 서로 다른 식별자이므로 한 요청에 섞지 않는다. `enrollment_ids`를
  사용하면 생성된 참가자의 수강과 미해결 시험·과제 사유도 그 수강 기준으로
  보존한다. 현재 응시·제출 대상에서 빠진 원본 링크와 이미 완료된 차시는 사유
  계산에서도 제외한다. 선택 수와 시간대 수가 늘어도 같은 사유를 참가자마다 다시
  조회하지 않고 선택 전체를 한 번에 판정한다.
- 한 요청의 학생 × 시간대 조합은 최대 500개다.
- 학생 신청은 세션 대상 강의·학년·학교·정원 규칙을 기존 단일 예약과 동일하게
  적용한다. 교직원 추가도 기존 수동 추가 권한과 상태 규칙을 유지한다.
- 세션 또는 학생이 없거나 다른 테넌트에 속하면 존재를 추정하지 않고 실패한다.
- 여러 시간대를 선택했는데 하나라도 `allow_multi_slot_booking=false`이면 아무
  참가자도 만들지 않고 `409`로 실패한다.
- 같은 날짜의 허용 세션들이어도 서로 연속하지 않으면 아무 참가자도 만들지 않고
  `400`으로 실패한다.

## 세션 정책과 초기값

새 세션은 두 예약 방식 중 하나를 생성 시점 snapshot으로 고정한다.

- `fixed_slot`(기본값)은 기존처럼 세션 전체를 한 자리로 예약한다. 기존 tenant,
  session, participant는 migration에서 모두 이 값이므로 기존 동작과 데이터가
  바뀌지 않는다.
- `time_range`는 한 개의 긴 운영 세션 안에서 학생이 실제
  `booking_start_time`/`booking_end_time`을 선택한다. 시작·종료는 둘 다 있어야
  하고 세션 시작 기준 30분 또는 60분 간격, 세션 운영 범위, 최대 체류 시간을
  모두 만족해야 한다. `preferred_*` 희망 시간과는 별도 사실이다.
- 분 단위에 맞춰 시작하는 세션은 초·마이크로초를 버리지 않고 세션 시작과의 정확한 차이를 검사한다.
  예를 들어 09:00 시작인 세션의 10:00:01 예약은 400이며, 최대 체류 시간에
  추가 초를 붙여 저장할 수 없다. 시작에 초·마이크로초가 있는 기존 세션은
  과거 API 입력 호환을 위해 기존 분 단위 버림 검증을 유지한다. 기존 예약 데이터는 변경하지 않는다.
  단, availability의 격자에 맞는 `HH:MM` 시작·종료 쌍은 세션의 초·마이크로초를
  복원한 뒤 날짜·간격·정원을 검사하고 정확한 시간으로 저장한다. 따라서 09:00:30
  세션에서 표시된 09:00–09:30은 09:00:30–09:30:30으로 예약되며 자정 이후에도
  같은 실제 날짜를 유지한다. 이미 초를 명시한 API 입력은 그대로 해석한다.
- 운영 범위는 0분보다 길고24시간보다 짧아야 하며 다음 날까지 이어질 수 있다.
  예를 들어23:00–다음 날02:00 운영에서23:30–01:00과 다음 날00:30–01:30을
  예약할 수 있다. 예약 시작이 세션 시작 시각보다 이르면 다음 날이고, 종료가
  예약 시작보다 이르면 그 다음 날짜다. 같은 시작·종료 시각은 빈 구간으로 거절한다.
  이 해석으로 시간만 저장한 기존 데이터는 보존하며 날짜는 세션에서 파생한다.
- 자정 종료 write는 reader-first 배포 경계다. 첫 reader/DB 배포는
  `CLINIC_MIDNIGHT_TIME_RANGE_WRITES_ENABLED=false`로 단일·일괄 세션 생성과
  학생/교직원 예약의 새 `00:00` write를 차단한다. 모든 API/worker가 호환 reader와
  0022 제약을 사용하는 정확한 release로 수렴한 뒤에만 별도 활성화 release를 승격한다.
  활성화 release의 기본값은 `true`이며 기존 환경의 명시적인 `false`는 우선한다.
  같은 immutable candidate의 개발·preprod·health-gated rolling 배포와 runtime 설정
  readback을 완료해야만 write와 limglish 전환을 진행한다.
  이미 저장된 자정 세션의 읽기와 비시간 필드 수정은 플래그를 다시 내린 상태에서도
  막지 않는다.
- 다음 날00:00 이후 종료에는 별도 `CLINIC_OVERNIGHT_TIME_RANGE_WRITES_ENABLED`
  reader-first 경계를 적용한다. 첫 reader release는 기본값false로 새 reader와0022
  제약 확장을 배포한다. 모든 API/worker의 exact digest 수렴을 확인한 다음 활성화
  release에서 기본값true로 바꾼다. 이미 명시된false는 보존하므로 runtime의 두 플래그가
  실제true인지 확인해야 한다. 두 플래그가 활성화되어야 자정 종료를 포함한 전체 예약
  흐름을 검증할 수 있다. 활성화 release를 reader release보다 먼저 배포하지 않는다.
  플래그가 꺼져 있으면 새 단일·일괄 개설과 예약을 거절하되 기존 읽기·비시간 수정은
  유지한다. 활성화 후 rollback은 writer를 차단하고 새 reader/확장 제약을 유지한다.
  다음 날 예약을 저장한 상태에서 구 reader나 좁은 제약으로 내리지 않는다.
  0022는 기존 행을 수정하지 않으며5초 lock/30초 statement 제한과 원자적 DDL로
  잠금 실패 시 기존 제약을 보존한다. limglish 전용 과거 일괄 전환 도구의 대상은
  기존 같은 날/정확한 자정 범위를 유지하며 일반 개설의 지원 확대로 자동 확장하지 않는다.
- 단일·일괄 세션 생성은 요청에 예약 정책이 생략돼도 tenant 기본값을 먼저 적용한
  유효 정책으로 간격·최대 체류·운영 종료 경계를 검사한다. 따라서 저장 뒤에야
  `time_range`가 되는 호출도 길이·reader-first 경계를 우회할 수 없다.
- tenant 기본값 `clinic_booking_mode`, `clinic_booking_interval_minutes`,
  `clinic_booking_max_stay_minutes`는 owner/admin만 바꾼다. 모든 직원 역할은 값을
  읽을 수 있고, session의 snapshot은 이후 기본값 변경에 따라 바뀌지 않는다.
- 활성 예약이 있는 session의 예약 방식·간격·최대 체류는 바꿀 수 없다.
  `time_range` 세션은 기존 실제 예약을 운영 범위 밖으로 밀어내지 않도록 날짜·시작
  시각·운영 시간도 바꿀 수 없다.
  `time_range`는 다중 session 선택과 섞지 않으며 반복 생성도 한 날짜씩 한다.

`GET /api/v1/clinic/sessions/{id}/availability/`는 요청 tenant와 세션 대상 자격을
통과한 사용자에게 운영 범위, 간격, 최대 체류, 각 구간의 남은 정원만 반환한다.
운영 `window`와 각 `slots`는 실제 `start_date`/`end_date`도 반환한다.
세션 `end_date`와 참가자 `booking_start_date`/`booking_end_date`도 파생 읽기 필드다.
`session_date`와 날짜 목록 필터는 운영 세션이 시작한 날짜를 유지한다.
참가자 신원은 반환하지 않는다. 간격의 배수가 아닌 운영 길이를 가진 과거 세션의 마지막 불완전 구간은
예약 간격 검증을 통과할 수 없으므로 `slots`에 넣지 않으며 운영 `window`는 보존한다.
시간 범위 정원은 session row lock 아래
`pending`/`booked`/`attended`의 반열린 구간(`[start, end)`) 겹침을 각 간격마다
검사한다. 따라서 10:00–11:00과 11:00–12:00은 겹치지 않으며 동시 요청도 같은
구간 정원을 초과할 수 없다. 고정 시간대 정원 계산은 기존 pending/booked 계약을
그대로 유지한다.

학생 신청과 교직원 직접 등록은 같은 실제 구간 검증·정원·중복 경계를 사용한다.
직접 등록도 시간 범위 모드에서는 시작·종료를 명시해야 하며 임의 기본 구간을 채우지 않는다.
날짜가 다른 세션이라도 실제 예약 구간이 겹치면 학생 row lock 아래409로 거절하고
기존 같은 운영 날짜의 단일/연속 예약 정책은 유지한다. 자정이 지난 뒤에도 전날
시작한 세션이 아직 끝나지 않았다면 신청할 수 있다. 패스카드는 남아 있는 실제
예약 종료까지 표시하고 실제 시작 날짜·시간을 안내한다. 완료하지 않은 등원 상태와
시험 기준일 이후 예약만 인정한다. 패스카드와 교사 하이라이트는 모두 실제 예약
시작 날짜를 학생에게 배정된 실제 평가 수업일과 대조한다. 분반 수업일을 설정하지 않은
차시는 차시 기본일을 사용한다. 실제 수업일을 알 수 없는 과락의 기준은 기존대로
최초 대상 기록의 한국 날짜다. 수업일을 변경하면 다음 조회에서 새 날짜로 다시 판정하며
출석·예약·평가 기록은 유지한다.
예약 알림은 실제 시작 날짜·시간으로 origin과 안내 날짜를 만들고 전송 전에 같은
참가자·세션·tenant·예약 구간을 다시 대조한다. 다음 날 시각을 이전 날짜로 보내거나
취소/변경된 예약 알림을 되살리지 않는다.

검증 소유: `test_clinic_overnight_time_range.py`의 개설·직접 등록·학생 신청·실제 날짜
정원·패스카드·다른 운영 날짜 중복, 기존 midnight/policy/passcard/conversion 회귀와
PostgreSQL `test_clinic_overnight_migration_lock_timeout.py`. 실제 사용자 PC/390px
개설→신청/등록→역할별 재조회→취소는 같은 산출물 격리 실사용 게이트에서 검증한다.

목록·상세·운영 tree의 `is_full`도 같은 구간별 계산을 사용한다. `time_range`는
모든 구간이 마감일 때만 전체 마감이고, `available_slots`는 구간 중 가장 큰 잔여
정원이다. 누적 예약 인원이 동시 정원을 넘더라도 열린 구간을 숨기지 않는다.
운영 tree는 예약 방식·간격·최대 체류 snapshot을 함께 내려주고, 화면은 시간 범위
수업의 누적 예약 인원과 동시 정원을 구분한다. 목록 조회는 tenant-scoped 활성
예약을 한 번에 prefetch하므로 세션 수나 시간 구간 수만큼 추가 쿼리가 발생하지 않는다.

`Tenant.clinic_allow_multi_slot_booking_default`는 새 세션의 기본값이고,
`Session.allow_multi_slot_booking`은 생성 시점에 그 값을 복사한 snapshot이다.
세션 생성 요청이 값을 명시하면 명시값이 우선하며, 이후 테넌트 기본값을 바꿔도
이미 생성된 세션은 바뀌지 않는다.

- 기본값은 `false`다.
- 최초 다중 고정시간대 도입 시 운영값은 `tchul=false`, `godmin=false`,
  `limglish=true`였고 그 이력은 기존 migration에 보존한다.
- 현재 자유지정 전환 뒤에는 `tchul=false`, `godmin=false`를 유지하고,
  `limglish`는 긴 `time_range` 세션 하나 안에서 실제 시간을 고르므로 기본값과
  전환 대상 세션을 `false`로 둔다. 여러 고정 세션 점유 허용과 한 운영 범위 안의
  연속 체류 선택을 같은 정책으로 취급하지 않는다.
- 세션을 `true`에서 `false`로 바꿔도 기존 참가자 행은 보존한다. 이후 같은 날짜의
  충돌하는 새 예약만 막는다.
- `cancelled`, `rejected`, `no_show`는 활성 충돌로 보지 않는다.

날짜 비교의 기준은 tenant로 격리된 `Session.date`다. 이 값은 클리닉 운영의
현지 날짜를 직접 저장하는 `DateField`이므로 서버 UTC 시각에서 날짜를 다시
추정하지 않는다. tenant나 session을 현재 요청 범위에서 확인할 수 없으면 다른
tenant를 추정하지 않고 실패 폐쇄한다.

### 일정 tree 날짜 범위 조회

교직원 전용 `GET /api/v1/clinic/sessions/tree/`는 기존 `year`+`month` 조회와
`date_from`+`date_to` inclusive 조회 중 정확히 하나만 받는다. 날짜 범위는 최대
31일이며 일부 누락, 역순, 잘못된 날짜, 월 조회와의 혼합을 `400`으로 거부한다.
범위는 tenant-scoped `Session.date`에 직접 적용하므로 8월 31일~9월 6일처럼
월말·월초를 건너도 양 끝 날짜를 모두 포함하고 서버 시각대 변환을 하지 않는다.

이 조회는 존재하는 세션 행을 반환한다. 참가자의 `cancelled` 여부는 세션 자체를
숨기지 않으며 예약·출결 수치는 상태별 집계로만 구분한다. 삭제된 세션 행과 다른
tenant의 세션은 반환하지 않는다. 이전 주 복사에 필요한 제목·날짜·시간·장소·정원,
대상 학년/학교유형/강의/반, 희망시간 접수, 다중 시간대, 예약 방식·간격·최대 체류
snapshot을 함께 반환하지만 참가자 명단은 반환하거나 복사하지 않는다.

## limglish 현재·미래 일정 전환

기존 limglish 일정은 일반 migration에서 모든 tenant와 함께 추정 변환하지 않는다.
배포된 코드와 migration이 먼저 적용된 뒤, 전용 명령이 정확한 `limglish` tenant의
기준일 이후 일정만 잠그고 전환한다.

```powershell
python manage.py convert_limglish_clinic_time_ranges --from-date 2026-09-10
python manage.py convert_limglish_clinic_time_ranges --from-date 2026-09-10 --execute --confirm <dry-run-token>
```

- 첫 명령은 변경 없이 session ID·참가자 수·정책 지문·확인 토큰만 JSON으로
  출력하며 이름·전화번호·메모 같은 개인정보를 출력하지 않는다.
- 실행은 같은 기준일로 다시 계산한 확인 토큰이 정확히 일치할 때만 진행한다.
  tenant·session·participant를 transaction 안에서 잠가 dry-run 뒤 대상이
  달라졌으면 실패 폐쇄한다. 일반 단일·일괄 session 생성과 PATCH도 먼저 같은 tenant
  정책 row를 잠그며, PATCH는 잠근 session을 다시 읽는다. 요청 validation 이후 정책이나
  session `updated_at`이 바뀌었으면 옛 객체를 저장하지 않고 새로고침·재시도를 요구한다.
  tenant 다음에 session을 잠그는 변환과 session 쓰기는 tenant를 `FOR NO KEY UPDATE`로
  잠가, 기존 session을 잡은 신규 예약의 tenant FK `KEY SHARE` 커밋과 교착하지 않는다.
  예약 정책 설정 PATCH도 tenant row를 먼저 잠그고 최신 정책 조합을 다시 읽는다. 요청에
  포함된 정책 필드만 저장하므로 변환과 겹친 간격 전용 PATCH가 새 mode나 최대 체류시간을
  옛 값으로 되돌리지 않는다.
  변환 write 뒤에는 같은 잠금 안에서 계획을 다시 계산해 대상이 0인지 확인하며 하나라도
  남으면 transaction 전체를 롤백한다.
- 자정 종료 대상이 하나라도 있으면 reader-first release의 API/worker 수렴과
  `CLINIC_MIDNIGHT_TIME_RANGE_WRITES_ENABLED=true`가 먼저 필요하다. 플래그 기본 OFF인
  첫 reader 배포에서 변환 명령을 실행해 rolling overlap을 우회할 수 없다.
- 60분 단위의 고정 일정만 변환하고, 같은 날 종료 또는 정확한 다음 날 `00:00`
  종료만 허용한다. 모든 기존 참가자의 현재 또는 변환 후 실제 범위도 세션 안에 있고,
  세션 시작 기준 60분 경계에 맞으며, 새 최대 체류 600분 이하여야 한다. 하나라도
  어긋나면 dry-run과 실행 모두 아무 행도 바꾸지 않고 실패한다. 이미 부분 실제시간이
  기록됐거나 형식이 섞인 참가자, 자정 이후 운영, 중복 tenant code도 임의 보정하지 않는다.
- 예약·취소·거절 등 기존 참가자 행은 삭제하지 않고 원래 세션 전체 범위를 실제
  `booking_start_time`/`booking_end_time`으로 채운다. 상태와 알림 이력은 유지한다.
- 대상 session은 `time_range`, 60분 간격, 최대 600분, 여러 고정 세션 예약 OFF로
  바꾸고 tenant의 새 일정 기본값도 동일하게 맞춘다. godmin·tchul과 과거 일정은
  건드리지 않으며, 같은 명령을 다시 실행하면 변경 없는 상태로 끝난다.

자정 종료를 허용하는 참가자 DB 제약 교체 migration은 PostgreSQL에서 같은 원자
transaction 안에 `lock_timeout=5s`, `statement_timeout=30s`를 먼저 설정한다. 테이블
잠금을 제시간에 얻지 못하거나 제약 검사 scan이 예산을 넘으면 migration 기록과 제약
변경을 함께 롤백하므로 기존 순서 제약과 참가자 행은 그대로 남는다. 운영자는 트래픽을
우회해 수동 DDL을 실행하지 않고, 잠금 경쟁이 사라진 뒤 동일 migration을 재시도한다.

## 학생별 통과·면제와 진도 갱신

교직원의 통과·면제·되돌리기·이월은 해당 `ClinicLink`의 학생과 차시만
커밋 후 동기 재계산한다. 시험 연결이나 레거시 `meta.exam_id`가 있어도 전체
응시자·연결 차시를 다시 계산하지 않는다. 한 학생의 판정은 다른 학생의 답안이나
점수를 바꾸지 않기 때문이다. 해당 학생의 차시·강의 진도와 위험도 계산은 유지하며,
정답 변경 후 시험 전체 재채점은 별도의 시험 재계산 경로를 그대로 사용한다.
원래 점수·답안과 수동 해소 이력, tenant·교직원 권한은 보존한다. 재계산 실패는
기존 구조화 오류 로그에 남으며, 저장 응답 뒤 새로고침한 상태와 학생 성적의
클리닉 통과 표시를 함께 확인한다.

회귀 검증: `apps/domains/progress/tests/test_resolution_dispatch.py`,
`tests/test_clinic_resolution_progress.py`.

## 원자성·동시성·알림

단일 생성과 bulk는 학생을 먼저 잠그며, bulk와 limglish 변환은 여러 세션을 모두
날짜·시작 시각·ID 순으로 잠근다. 따라서 역순으로 생성된 두 세션에서도 session 간
교착이 없다. 일정 변경은 변환과 충돌하는 tenant row를 가장 먼저 `FOR NO KEY UPDATE`로
잠근 뒤 학생·기존 예약·새 세션을 처리한다. 이 잠금은 변환의 `FOR NO KEY UPDATE`와는
직렬화되지만 정상 신규 예약의 tenant FK `KEY SHARE`와는 호환되므로, 신규 예약 커밋과
일정 변경이 같은 학생에서 서로 기다리지 않는다. 단일 생성, 학생 bulk, 교직원 bulk,
일정 변경이 모두 같은 학생 row lock을 사용하므로 서로 다른 세션을 향한 동시 요청도
같은 날짜 정책을 우회하지 못한다.
이후 기존 단일 참가자 생성 규칙을 학생 × 세션 조합마다 적용한다.
정원 마감, 비연속 시간대, 잘못된 대상, 권한 오류가 하나라도 발생하면 요청 전체를 롤백한다.
따라서 2명 × 2시간대 요청이 일부만 저장되는 상태는 없다.

이미 같은 학생·세션의 활성 예약이 있거나 같은 날짜 정책이 충돌하면 단일 생성과
bulk 모두 `409`로 거부하고 요청 전체를 롤백한다. 일정 변경은 기존 예약을 충돌
검사에서 제외한 뒤 새 세션을 확보하고 기존 행을 취소하므로 OFF 세션 간의 정상적인
1:1 변경은 허용한다. 알림은 트랜잭션 커밋 뒤 각 참가자별
`clinic_reservation_created` 이벤트로 요청하며, 승인된 알림톡 템플릿이 없으면
기존 메시징 정책대로 실패 폐쇄한다.

기존 세션의 교직원 **학생 추가** 화면은 bulk 실패의 `detail`을 사용자에게 그대로
설명하고 선택 모달을 닫지 않는다. 따라서 `이미 해당 세션에 예약된 학생입니다.`,
같은 날 단일 시간대 정책, 정원 마감 같은 충돌을 숫자만으로 숨기지 않으며, 서버가
아무 행도 쓰지 않은 상태에서 선택을 확인하고 즉시 다시 시도할 수 있다.

다중 예약은 기존 `SessionParticipant` 행들의 집합이므로 조회·출석·취소·패스카드
규칙을 그대로 따른다. 학생 직접 예약 생성·일정 변경·취소 알림은 기존 계약대로
학생과 학부모 모두에게 보내며, 교직원 수신자 선택 규칙은 변경하지 않는다.

### 학생·학부모 직접 취소

학생과 선택된 자녀를 이용하는 학부모는 자신의 `pending` 또는 `booked` 예약을
**내 일정**에서 직접 취소한다. 취소 가능 여부는 API의 `can_self_cancel`과
`self_cancel_reason`이 소유하며 화면이 미통과 항목이나 예약 수를 다시 추측하지 않는다.

- 패스카드와 같은 현재 유효·미해결 자동 `ClinicLink`가 없으면 마지막 예약도 취소할 수 있다.
- 현재 필수 대상이면 취소할 예약의 `Session.date`가 속한 월요일~일요일에
  취소 대상 이외의 `pending|booked` 예약을 최소 1개 남겨야 한다. 남는 예약은 현재
  시각에 아직 종료되지 않았고 `checked_out_at`·`completed_at`이 없는 활성 일정이어야
  한다. 이미 끝난 session/time, 하원·완료 예약과 다른 주 예약은 이 수에 포함하지 않는다.
- 해소된 링크, 원본 시험·과제가 차시에서 제거된 stale 링크, 비활성 수강 또는
  완료된 차시의 링크는 필수 대상으로 세지 않는다.
- self-service 취소는 학생 row를 먼저 잠근 뒤 주간 활성 예약 수를 다시 읽으므로
  두 예약을 동시에 취소해도 하나만 성공하고 하나는 `409`로 끝난다. 차단된 요청은
  참가자·오늘 계획·미발송 리마인더·알림 outbox를 전혀 바꾸지 않는다.
- 성공한 직접 취소는 참가자 상태·계획/리마인더 정리와 학생/학부모 각각의
  `clinic_cancelled` durable outbox 두 행을 같은 DB transaction에 저장한다. 둘 중 하나라도
  접수할 수 없으면 `503 clinic_notification_outbox_unavailable`로 전체를 롤백한다.
  transaction commit 뒤 SQS/provider 경로가 실패하면 취소는 유지되고 outbox가
  `pending`과 다음 재시도 시각을 보존하므로 조교의 정상 수동 개입을 요구하지 않는다.
  같은 취소 PATCH 재시도는 `200`으로 현재 취소 상태를 반환하고 outbox를 중복 생성하지
  않는다. 응답의 `notification.targets`가 최초 두 접수 또는 이미 접수된 재시도를
  대상별로 표시한다. SMS/LMS 대체는 없다.
- 림글리쉬도 같은 계약을 사용한다. 큐에는 공용 owner tenant와 승인된
  `clinic_change` template ID를 넣고, `source_tenant_id`와 서명으로 림글리쉬를 보존한다.
  worker는 provider 호출 직전에만 활성 channel binding과 `APPROVED`·동일 지문 template
  binding을 림글리쉬 채널/템플릿으로 치환한다. 합성 QA는 두 수신자 enqueue·서명·라우팅만
  확인하고 provider 실수신과 SMS/LMS를 발생시키지 않는다. persistent development는
  `MESSAGING_DRY_RUN_TRIGGERS`를 비워 outbox 생명주기를 실제로 통과시키되 API와 전용
  Messaging worker 모두 `SOLAPI_MOCK=true`를 강제해 외부 공급자 호출과 비용을 막는다.
- 교직원의 행정 취소 권한과 교직원 수신자 선택은 유지한다.

### 교직원 예약 검색·재촉과 등원 정정

- 참가자 API의 `manual_reminder_until`은 해당 예약을 재촉할 수 있는 종료 경계다. 고정 시간대는
  회차 종료, 개인 이용 구간은 개인 종료와 회차 종료 중 이른 시각을 한국 시간대 오프셋과 함께
  반환한다. 자정을 넘는 구간은 다음 날 날짜를 포함한다. 회차에 연결되지 않은 희망 날짜·시각에는
  종료 시각이 없어 `null`이다. 적용은 승인 예약 중 등원·하원·완료 기록이 없는 학생에게 한정한다.
- 종료 정각부터 단건 재촉은 `409 booking_closed`다. 회차 일괄 재촉은 아직 유효한 학생에게
  실제 예약 날짜·시각을 보내고 끝난 개인 구간은 `skipped`에 센다. 회차 전체가 끝나면 `409`다.
  반복 시각은 기존 당일 제한과 개인 종료 경계 안에서만 접수한다. 새 시간대가 필요하면 교직원이
  실제 보충 일정을 등록한 뒤 재촉한다. 이전 예약·출결·발송 기록은 유지된다.
  반복 발송 시각이 하나도 남지 않으면 즉시 알림도 저장하기 전에 `400 invalid_schedule`을 반환한다.
  회차 시간·장소·제목이나 예약이 바뀌면 대기 중이던 재촉은 종료되고, 교직원은 현재 예약으로
  다시 요청할 수 있다. 동일한 회차·예약·안내 내용으로 일괄 재촉을 재시도하면 중복 발송을 건너뛴다.
  검증은 `tests/test_clinic_participant_status_api.py`의 자정 전후 접수·큐·worker 경로와
  `apps/support/clinic/tests/test_clinic_reminder_service.py`의 반복 시각·재시도 회귀를 사용한다.
- 교직원은 예약 목록의 기존 tenant 범위에서 학생 이름·장소로 검색한다.
  결과에는 일정과 등록 시각을 함께 표시한다. 학생·학부모 조회는 자신의 예약으로 제한된다.
- 운영 콘솔의 **미등원 재촉**은 선택한 날짜·시간대 명단에서 예약이 승인됐고 등·하원
  기록이 없는 학생을 선택한다. 같은 학생의 예약이 여럿이면 정확한 한 시간대를 고른다.
  확인한 각 참가자에 대해 기존 `POST /clinic/participants/{id}/remind/`를 호출한다.
  한 번 보내기의 선택적 `request_id`(UUID)는 같은 작업을 재시도할 때 그대로 보낸다.
  서버는 테넌트의 예약 행을 잠그고 상태를 재검사한 뒤 참가자·요청 키·수신자별
  기존 알림 요청을 재사용한다. 접수된 요청은 새 outbox를 만들지 않는다.
  요청은 접수·부분 접수·미접수·상태 변경을 구분한다. 접수되지 않은 수신자만 재시도할 수 있고
  이미 종료된 발송 결과는 알림 이력에서 확인한다. 시간 범위 예약에는 해당 학생의 실제
  예약 시작 날짜·시각을 사용한다. 승인된 공용 알림톡만 사용한다.
- 하원 전 **등원 취소**는 `PATCH /clinic/participants/{id}/set_status/`에
  `status=booked`와 화면에서 확인한 `expected_checked_in_at`을 전달한다.
  교직원만 가능하며 잠금 안에서 현재 등원 기록과 시각이 같고 아직 하원하지 않았을 때만
  등원 시각·지각 표시를 지운다. 예약 시간, 메모, 오늘 할 일, 자율학습 결과는 유지한다.
  하원이나 취소 알림을 만들지 않으며, 이미 접수된 등원 알림은 회수하지 않는다.
  다른 교직원의 변경은 409로 최신 명단을 다시 확인하게 한다. 기존 상태 API 요청과
  학생·학부모의 예약 취소 계약은 유지한다.
- API 회귀는 상태 변경 후 읽기, 오래된 등원 시각·하원·학생 권한 거부, 예약 보존을
  검증한다. 재촉 검증은 같은 UUID 재시도의 outbox 수, 수신자 분리 및 하원 제외를 확인한다.

### 자동 시작 리마인더

교직원이 예약의 장소·제목을 바꾸면 발송 대기 중인 이전 안내는 종료된다. 발송기는
원래 예약의 시각·장소·제목과 현재 예약을 다시 대조한다. 기준 분이 양수인 시작 전
안내는 실제 예약 시작 정각에 마감한다. 관리자가 0분을 선택하면 정각 도착 안내로
접수하고, 분 단위 실행의 지연 보정 창과 실제 이용 마감 중 이른 시각까지만 전달한다.
기본 보정 창은 5분이다. 보정 창을 0으로 실행한 경우 정각 접수 건은 그 1분 안에 전달한다.

발송 원본 행의 nullable `clinic_reminder_guard`에 예약 식별값·안내 내용의 해시와
자동 안내 전달 마감을 저장한다. 기존 큐 본문과 멱등성 키는 그대로 읽을 수 있다.
과거 행은 원래 접수 시각과 현재 예약·상태·회차 변경 시각을 대조한다. 기존 행에
대한 일괄 갱신은 없고, 이전 앱 버전으로 복귀할 때 추가한 열은 유지할 수 있다.

`send_clinic_reminders`는 기존 tenant의 `clinic_reminder` enabled 및
`minutes_before` 설정을 그대로 사용한다. `fixed_slot`은 기존 세션 시작시각과
세션+학생 중복방지 키를 유지한다. `time_range`만 실제 예약의
`booking_start_time`에서 설정된 분 수를 뺀 시점에 학생에게 보낸다. 긴 세션의
개방시각이나 희망시각으로 대체하지 않으며, 자동 수신자를 부모나 교사로 바꾸지 않는다.

- 기본 5분 지연 보정 창 안에 도달한 `booked` 예약만 평가한다. 시작 전 안내는
  예약 시작 전에만 전달하고, 정각 안내는 위 보정 창 안에서만 전달한다.
- 범위 시작·종료가 없거나 세션 운영 범위를 벗어나거나, 학생·세션·예약 tenant가
  다르거나 학생이 삭제됐거나 하원한 경우에는 발송하지 않는다.
- 실제 예약별 `clinic_booking:<participant>:<session>:<date>:<start>` origin을
  durable outbox에 저장한다. 반복 tick은 같은 occurrence를 새로 만들지 않고,
  기존 세션 기준 알림 이력도 보존하여 시간 보정이 과거 발송의 재생이 되지 않게 한다.
- dispatcher와 worker의 공급자 호출 직전에 현재 예약·날짜·시작시각·tenant를
  다시 확인한다. 취소/이동/시간변경/삭제/시작시간 경과로 닫힌 occurrence는
  외부 발송하지 않는다. 공급자 전 차단은 확정 실패로 처리하고 중복 재시도하지 않는다.
  기존에 명시 설정된 참관 사본에도 같은 예약 생명주기를 적용한다.
- `--dry-run`은 동일한 due/dedup 건수를 계산하지만 outbox나 외부 전송을 만들지 않는다.
  수신 실패 및 SQS 재시도 정책은 [메시징 정책](../ssot/messaging-policy.md)을 따른다.

검증은 `apps/support/clinic/tests/test_clinic_reminder_service.py`,
`apps/domains/messaging/tests/test_scheduled_notifications.py`,
`tests/test_messaging_worker_failures.py`의 실제 시간범위/고정시간 호환,
재실행·취소·시간변경·tenant 격리·공급자 호출 0 회귀를 사용한다.

참가자와 보충 대상의 상태 변경은 일반 detail `PATCH/PUT/DELETE`로 허용하지 않는다.
예약 생성·일정 변경·상태 변경·완료·완료 취소·하원·오늘 계획 action만 각 service의
잠금과 감사 규칙을 통과한다. 일정 변경은 이전 참가자의 반복 알림을 취소하고, 이전
오늘 계획 행을 `booking_changed`로 닫은 뒤 새 세션의 대상 강의에도 유효한 항목만 새
참가자에게 원자적으로 이어 준다. 취소·거절은 오늘 계획을 각각
`booking_cancelled`/`booking_rejected`로 닫는다. 세션 삭제도 cascade 전에 해당
참가자의 미래 반복 알림을 취소·redact한다. 예약 알림 dispatcher는 lifecycle 정리가
누락된 과거 행도 현재 tenant의 `booked` 참가자인지 다시 확인하고 아니면 발송하지 않는다.

자율학습 완료와 완료 취소는 `completion_history`에 actor와 시각을 append-only로
남긴다. 완료 취소는 현재 `completed_at/by`만 비우며 기존 완료 감사와 이미 생성된
알림 이력을 삭제하지 않는다. 별도 승인된 정정 템플릿이 없으므로 다른 trigger를
대용하지 않는다.

## 등원 기록 없는 하원 감사 계약

`POST /api/v1/clinic/participants/{id}/checkout/`은 정상 등원 후 하원과, 현장에서
등원 처리를 놓친 예약 학생의 하원을 모두 기록한다. 두 경로 모두 기존
`checked_out_at`, `checked_out_by`를 사용하며 자율학습 `completed_at`은 건드리지
않는다.

- 정상 등원(`status=attended`, `checked_in_at` 존재)은 기존 빈 payload도 허용하고
  `checkout_mode=arrival_recorded`를 기록한다.
- 등원 기록이 없는 예약 확정 학생은 `confirm_without_arrival=true`와 현재
  `expected_session_id`, `expected_student_id`를 모두 보내야 한다. 이때
  `checkout_mode=arrival_not_recorded`를 기록하며 `status`나 `checked_in_at`을
  생성·추정하지 않는다.
- 예상 session/student가 바뀌면 `409`, 다른 tenant 참가자는 `404`, pending·취소·
  거절·결석·세션 미연결 행은 실패 폐쇄한다.
- 같은 참가자의 반복 하원 요청은 `200`으로 기존 결과를 돌려주고 하원 시각·처리자를
  다시 쓰지 않는다.
- 최초 하원은 `clinic_check_out` 이벤트를 만들고 직원이 선택한 학생/학부모/둘 다에게
  승인된 공용 `clinic_info` 봉투로 하원 전용 본문과 실제 시각을 요청한다. 같은 참가자의
  반복 하원은 기존 기록만 반환하며 알림을 다시 요청하지 않는다.

## 구현과 검증

- 입력·응답 직렬화: `apps/domains/clinic/serializers.py`
- 트랜잭션·잠금: `apps/domains/clinic/services/lifecycle.py`
- API 액션·커밋 후 알림: `apps/domains/clinic/views/participant_views.py`
- tenant/session 정책: `apps/core/models/tenant.py`, `apps/domains/clinic/models.py`
- 집중 API 회귀: `tests/test_clinic_multi_slot_booking_api.py`
- 직접 취소·부작용 0·학생/학부모·PostgreSQL 동시성 회귀:
  `tests/test_clinic_self_cancellation.py`
- 월 경계·tenant·복사 설정 범위 회귀:
  `tests/test_clinic_session_tree_date_range_api.py`
- 시간 범위·권한·연락처·알림 이력 회귀: `tests/test_clinic_time_range_policy_api.py`
- 자정 종료·구간 정원·리마인더·DB 제약 회귀:
  `tests/test_clinic_time_range_midnight_api.py`
- 자정 제약 migration 잠금 예산·원자 롤백·기존 행 호환 회귀:
  `tests/test_clinic_midnight_migration_lock_timeout.py`
- limglish dry-run/token/잠금/전환/tenant 격리 회귀:
  `tests/test_convert_limglish_clinic_time_ranges_command.py`
- 하원·등원 독립 회귀: `tests/test_clinic_operations_workflow_api.py`
- 상태 소유권·오늘 계획·패스카드·완료 감사 회귀:
  `apps/domains/progress/tests/test_generic_write_boundaries.py`,
  `tests/test_clinic_participant_plan_api.py`, `apps/domains/clinic/tests.py`

```powershell
$env:DJANGO_SETTINGS_MODULE='apps.api.config.settings.test'
python -m pytest tests/test_clinic_multi_slot_booking_api.py -q
python -m pytest tests/test_clinic_time_range_midnight_api.py -q
python -m pytest tests/test_convert_limglish_clinic_time_ranges_command.py -q
python manage.py test tests.test_clinic_time_range_policy_api --noinput
python manage.py makemigrations --check --dry-run
python manage.py check --settings apps.api.config.settings.test
```

집중 회귀는 ON/OFF 단일·bulk 경로, 혼합 정책 원자성, 비활성 상태, ON→OFF,
일정 변경, tenant 격리, 초기 tenant/session 값과 PostgreSQL 동시 쓰기를 검증한다.


### 미응시 처리와 시험 대상 변경

직원이 명시적으로 미응시 처리한 시험도 현재 응시 대상에 속할 때만 미통과
목록과 면제 처리에 나타난다. 시험에 명시적인 대상자 명단이 있으면 그 명단이
차시 수강 명단보다 우선한다. 대상자 명단이 전혀 없는 기존 시험은 연결된
차시 수강 명단을 계속 따른다. 학생을 대상에서 제외해도 기존 성적·미응시
기록·예약 이력은 삭제하지 않는다. 종료 강의를 복원해도 제외된 시험의 미응시
항목은 다시 나타나지 않으며, 학생을 시험 대상에 다시 추가하면 기존 미응시
항목을 정상적으로 조회·면제할 수 있다.

대상 변경과 면제 쓰기는 같은 시험 행의 트랜잭션 잠금을 사용한다. 면제 API도
채점과 동일하게 시험 행을 먼저 잠근 뒤 결과를 잠가 동시 실행의 역순 잠금을 방지한다. 제외된
학생에 대한 오래된 면제 요청은 `404 MISSING_EXAM_TARGET_NOT_FOUND`로 응답하고
새 면제 이력을 만들지 않는다. 화면을 새로 조회하거나 응시 대상 설정을
수정한 뒤 계속할 수 있다. tenant·활성 수강·강의·차시 완료 경계는 유지한다.
`test_admin_clinic_missing_exam_waiver.py`는 대상 제외 API 이후 목록·면제 거부,
강의 종료/복원, 재추가 후 면제 성공, 성적 보존을 검증한다.
