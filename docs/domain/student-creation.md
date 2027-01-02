# 학생 생성 SSOT

**상태:** Active  
**최종 점검:** 2026-09-12
**코드 기준:** `apps/domains/students/services/creation.py`, `apps/domains/students/services/registration_approval.py`, `apps/domains/students/services/import_students.py`, `apps/domains/students/services/import_passwords.py`, `apps/domains/students/services/custom_fields.py`, `apps/domains/students/views/student_views.py`, `apps/domains/students/views/registration_views.py`, `apps/domains/students/services/lecture_enroll.py`, `apps/domains/students/services/bulk_from_excel.py`

## 정성원영어 등록 예외

[정성원영어 학생 연락처](student-core.md#정성원영어-학생-연락처)를 먼저 적용한다.
직원 수기와 공개 가입·JSON 일괄 등록은 `phone`, 교사용 사진 등록의 확인 행은
`student_phone`을 사용한다. 휴대폰이 없는 학생만 `no_phone=true`와 유효한
`parent_phone`으로 제출한다. 본인 번호 뒤 4자리를 초기 비밀번호로 사용할 수 없으면
직접 입력 또는 랜덤 번호를 선택한다. 부모 번호로 학생 초기 비밀번호를 만들지 않는다.

- 학생 등록·강의 수강 엑셀은 명시적인 학생 전화번호 열을 사용한다.
  학부모 번호 열을 생략할 수 있다. 휴대폰이 없는 학생은 학생 번호 칸만 비우고
  별도 학부모 번호 열을 채운다. 두 칸이 같거나 모두 비면 해당 행을 고쳐 다시 등록한다.
- 수강은 학생번호가 있으면 우선 일치시킨다. 없으면 이름과 학생 번호를 함께 확인하고
  휴대폰 없는 학생 행만 이름과 학부모 번호로 확인한다. 대상을 찾지 못하면 생성하지 않는다.
- 삭제 이력의 학부모 번호가 공란이면 학생 이름과 학생 번호가 모두 일치해야 한다.
  기존 학생 번호와 다르면 자동 복원하지 않는다. 학부모 번호를 새로 연결·복구해도
  학부모 계정 정보를 자동 발송하지 않는다. `tests/test_jsw_contacts.py`로 검증한다.

## 1. 책임 경계

학생 생성의 계정 그래프 SSOT는 `create_student_account()`다.

이 서비스가 소유하는 것:

- `ensure_parent_account_for_student()` 호출과 Parent 연결
- 학생 `User` 생성
- 학생 비밀번호 설정 또는 가입 신청의 기존 password hash 이전
- `Student` 생성
- `TenantMembership(role="student")` 활성화
- 학부모의 실제 로그인 가능한 안내 값 반환
- 첫 수강 전 학생·학부모 계정 안내값 암호화 staging

학생이나 신규 학부모의 초기 비밀번호를 이 요청에서 직접 설정한 경우, 저장 시 로그인 값과
일치하는지 검증하고 첫 수강 안내를 준비할 때 계정 잠금 아래에서 다시 확인한다.
두 단계 사이에는 검증한 값을 재사용한다. 형제·자매 등록으로 기존 학부모를
연결할 때는 비밀번호를 바꾸지 않고 기존 안내값을 조회·복구한다. 가입 신청의 기존
해시나 별도의 안내값이 있는 경로는 기존 검증·복구 절차를 유지한다. 검증에
실패하면 계정 생성 트랜잭션을 되돌린다. 최초 수강 전에는 안내를 발송하지 않는다.
`test_account_notice_credentials.py`와 격리 개발 시나리오에서 저장한 안내값으로
학생과 학부모 각각의 계정에 로그인되는지 확인한다.

이 서비스가 소유하지 않는 것:

- serializer/API 입력 검증
- 활성/삭제 학생 중복 정책
- 삭제 학생 복원 또는 delete-and-recreate 결정
- 가입 신청 상태 전이(`approve_registration_request()`가 소유)
- Excel/R2/AI job dispatch
- HTTP 응답 모양

가입 신청 승인의 durable orchestration SSOT는 `approve_registration_request()`다. 이 서비스는 `pending -> approved` 전이와 학생 계정 생성 그래프 호출을 하나의 트랜잭션으로 처리한다. 승인만으로 알림톡을 보내지 않으며, 첫 수강 확정 후 발송할 실제 로그인 가능한 학생·학부모 값을 독립적으로 암호화해 staging한다.

가입 신청 목록의 자동 승인 설정은 `GET/PATCH /api/v1/students/registration_requests/settings/`가 소유한다. 인증된 현재 테넌트의 활성 owner/admin/staff/teacher만 조회·수정할 수 있다. `PATCH`의 `auto_approve`는 기존 `parse_bool` 계약을 따르며, `false`는 해제이고 `null` 또는 필드 생략은 변경하지 않는다. 실제 DB 저장을 완료한 경우에만 `200 {"auto_approve": bool}`을 반환한다. 저장 중 예외가 발생하면 해당 저장을 rollback하고 요청의 테넌트 객체도 이전 값으로 복원한 뒤 `503`, `code=registration_settings_save_failed`, 재시도 안내를 반환한다. 예외 상세는 응답에 노출하지 않고 서버에 같은 오류 코드·tenant ID·exception traceback을 기록한다. 관리자 가입 신청 목록 화면은 실패 응답에서 기존 조회 캐시를 유지하고 오류를 표시하므로 저장되지 않은 설정을 성공으로 표시하지 않는다. 재시도 성공 후 GET/새로고침은 저장값을 읽으며, 이후의 신규 가입만 그 값에 따라 승인 또는 대기 처리된다. 설정 변경 자체는 기존 대기 신청을 승인하거나 계정을 만들거나 알림톡을 보내지 않는다. 테넌트별 공개 가입 허용 정책과 타 테넌트 접근 금지는 변경하지 않는다.

설정 회귀 검증의 진입점은 `apps/domains/students/tests/test_registration_settings.py`다. 실제 DRF 요청으로 저장 전 실패·저장 후 예외 rollback·안전 오류 및 서버 로그·재시도 후 GET과 신규 가입 승인·해제 후 대기·bool/null·역할/테넌트 경계를 검증하며, 기존 SQLite 및 PostgreSQL 전체 CI의 `apps/domains` 수집 경로에 포함된다. 실제 화면 검증은 가입 신청 목록에서 토글 → 저장 결과 → 새로고침 → 합성 신규 가입의 승인/대기 결과를 확인한다. 로컬 API 테스트만으로 이 화면 검증이나 운영 반영을 완료 처리하지 않는다.

학생 등록 Excel/import/JSON bulk row orchestration SSOT는 `import_students_from_rows()`, `resolve_student_import_row()`, `resolve_student_import_conflicts()`다. 이 서비스는 학생 등록 행의 중복/복원/생성 판단, school_level_mode 검증, 계정 그래프 호출, 첫 수강용 계정 안내 staging, delete-and-recreate conflict resolution을 소유한다. R2 업로드, AI job dispatch, HTTP 응답 모양은 여전히 view/worker compatibility boundary다. [강의 통합 등록](student-core.md#강의에서-학생과-수강-함께-등록)은 검토에서 확정한 신규 행만 이 생성 경계에 전달한다. 기존 학생 전용 강의/차시 Excel 수강등록은 이 생성 경계를 호출하지 않고 `lecture_enroll_from_excel_rows()`가 같은 테넌트의 활성 학생만 조회한다. 학생번호가 있으면 같은 tenant의 exact `ps_number`를 최우선 사용하며, 공란일 때만 exact 이름과 숫자로 정규화한 학부모 전화번호 조합을 사용한다. `김지우a/b/1/2` 같은 이름 suffix는 서로 다른 이름이고, 형제·쌍둥이가 학부모 전화번호만 공유하는 것은 중복이 아니다. 정성원영어를 제외하면 학생 전화번호는 이 매칭 조건에 사용하지 않는다. 후보 행을 잠근 상태에서 정확히 한 명일 때만 등록하며 같은 fallback 식별자의 활성 학생이 복수이면 임의 선택하지 않는다. 학생-only Excel과 강의/차시 Excel 파일은 dispatch 직전에 tenant별 R2 Excel key로 업로드한다. Dispatch가 동기적으로 거절되거나 예외로 끝나면 각 view는 자신이 방금 업로드한 exact key를 즉시 삭제하고, cleanup 자체가 실패해도 원래 dispatch 실패를 성공으로 바꾸지 않는다. DB 커밋 후 큐 게시가 거절되면 작업자가 인수하지 않은 대기 작업의 실패가 확정된 경우에만 해당 업로드를 삭제한다. 수강 등록과 학생 명단 등록 모두 학원·저장 버킷과 `excel/<tenant>/<32자 hex>.xlsx` 형식이 일치해야 한다. 학생 명단은 추가로 강의·차시·원본 ID가 없고 저장된 작업 ID·학원·`students` 출처·요청 내용·`excel:<파일 키>`가 모두 일치해야 한다. 인수가 끝난 작업, 재실행한 학생 명단, 실패 기록을 확인할 수 없는 작업의 원본은 보존한다. 접수 뒤 실패한 작업은 상태 조회에서 실패를 확인하고 파일을 다시 올릴 수 있다. 기존 저장 파일에 소급 적용하지 않는다. 회귀 검사는 `apps/domains/ai/tests/test_dispatch_job_contract.py`에서 수행한다. 정상 publish가 수락된 파일의 후속 삭제는 worker lifecycle이 계속 소유한다.

강의 엑셀에서 차시를 생략하면 일반 등록은 첫 차시를 사용하고, 첫 차시 출결이 퇴원이면 강의만 등록한다. 교직원이 차시를 지정하면 해당 차시의 기존 퇴원 출결을 미입력으로 복구한다. 다른 차시의 출결과 교사 메모는 보존한다. 잘못된 차시 번호는 업로드 접수 전에 거절한다. 처리 결과의 `enrolled_count`는 강의 등록 수, `session_enrolled_count`는 차시에 등록된 수, `withdrawn_session_preserved_count`는 기존 차시 퇴원을 유지한 수다. 마지막 경우에는 해당 행의 `session_registration`이 `withdrawal_preserved`다. [차시 퇴원과 복구 정책](attendance.md)

Tools 워커는 엑셀로 지정한 차시를 복구할 때 출결 API와 같은 트랜잭션에서 학생·수강·출결을 잠그고 기존 자동 수납 항목을 재활성화한다. 학원·강의가 일치해야 하며, 차시 복구나 학습 대상 반영이 실패하면 그 파일의 출결·수납 변경도 함께 취소된다. 처리 결과를 확인한 뒤 같은 파일로 재시도할 수 있다. 워커 설정의 파일 처리·재시도·원복 검증은 `tests/test_tools_excel_roster.py`에 있다.

초기 비밀번호 설정의 정본은 [계정 초기 비밀번호 SSOT](../ssot/account-initial-password-policy.md)다.
Excel의 최종 확인창에서도 학생·학부모 방식을 각각 명시 선택한다. `fixed`(원문 4자 이상 직접 입력),
`phone_last4`(각자의 유효 본인 번호), `random`(6자리 숫자)을 전달하며 미설정·누락 전화번호를 임의
선택으로 대체하지 않는다. 기존 클라이언트의 `tenant`는 실제 저장된 학생 설정이 있을 때만 호환한다.
강의/차시 Excel 수강등록은 비밀번호 입력을 받거나 job payload에서 복구하지 않는다.
학생·학부모 직접 입력값은 암호화한 별도 job 필드로 전달하고 작업 종료 시 제거한다. 평문 legacy
job payload는 복구하지 않는다. 랜덤 학생 결과는 직원 전용 tenant-scoped 조회에서 완료 후 한 시간만
복호화하며 Redis에는 평문을 캐시하지 않는다. 학생 생성과 암호화된 작업 결과는 같은 트랜잭션으로 커밋한다.

Excel 충돌 검토에서 삭제 학생을 복원할 때 Parent/User가 누락됐다면, 같은 확인
요청의 개별 학부모 초기 비밀번호 또는 학원 학부모 정책으로 한 계정을 원자적으로 복구한다. 복원
실패 시 계정 생성도 rollback한다. 새 Parent/User가 생기면 해당 학부모 계정 안내만
같은 작업에서 발송하며, 발송 실패도 복원과 계정 생성을 모두 rollback한다. 일반
일괄 복원도 누락·사용불가 학부모 계정만 같은 정책으로 복구하며 정상 기존 계정은 보존한다.
충돌 검토의 `delete` 선택은 기존 학생 영구삭제와 새 계정 생성을 한 트랜잭션으로
묶고, 새 계정은 검토 화면의 명시적 로그인 ID를 사용하며, 학생·학부모 개별 입력값 또는 각 학원 정책을 독립 적용한다.
응답은 생성·복원된 exact 학생 ID와 상태를 `resolved`에 반환해 클라이언트가 다시
읽어 확인할 수 있게 한다.

교사 사진 업무 도우미도 최종 확인창에서 신규·누락 역할의 비밀번호 방식을
명시 선택해야 한다. 사진·OCR에서 비밀번호를 추측하지 않는다. 계정 비밀번호는
서명된 분석 proposal이나 실행 감사 로그에 넣지 않는다.

Excel 파서의 학생 행 판별은 유효한 학부모/학생 전화번호가 있으면 이름 50자까지 허용한다. 긴 이름을 무조건 비학생 행으로 버리면 실제 외국 이름, 관리 접두어, QA 태그가 있는 정상 행이 `등록할 학생 데이터가 없습니다.`로 실패할 수 있다.

전화번호 셀에서 공백·하이픈·점·괄호를 제거하며 Excel 숫자 저장으로 앞의 0이 빠진
`10XXXXXXXX`는 `010XXXXXXXX`로 복구한다. 글자·전각 숫자가 섞인 값은 다른 번호로
변환하지 않고 해당 행을 실패 처리한다. 학생 번호는 공란, 기존 8자리 식별번호 또는
010 포함 11자리만 허용한다. 형식이 틀린 학생 번호를 공란으로 바꿔 새 계정이나 다른
중복 매칭 결과를 만들지 않는다. 학생·학부모가 같은 번호이면 기존 무휴대폰 정책을 유지한다.
중고등 학원(`middle_high`, 기본 포함)의 주 대상과 학생 개인의 학교급을 구분한다.
관리자·등록 권한이 있는 강사는 초등 영재반도 개별·일괄 등록하고 학교명 없이
초등 1~6학년을 저장·수정할 수 있다. 학교명이 없는 초등학생은
`school_type=ELEMENTARY`와 빈 `elementary_school`로 구분한다. 가입 신청·프로필도
같은 학교급 범위를 쓰며 경로별 필수 입력과 승인·권한은 유지한다.
초중등 학원(`elementary_middle`)은 기존대로 초·중등만 허용한다.
학원 설정 변경, 이전 명단 일괄 변환, DB 마이그레이션은 없다.

Excel의 `학교유형`/`학교급`/`school type` 열은 초등·중등·고등과 기존
ELEMENTARY/MIDDLE/HIGH를 읽는다. 명시한 유형 오타는 행 오류다.
학교명·유형이 모두 비면 4~6학년은 초등으로 판별하고 나머지는 기존 HIGH 기본값을
유지한다. 이름만으로 학교급을 구분할 수 없는 초등 1~3학년은 유형을 적는다.
엑셀 검토부터 학생 신규 등록·수강 등록·삭제 학생 복원까지 학교명 끝의
초등학교/초, 중학교/중, 고등학교/고로 판정한다. ‘중앙초’는 초등, ‘고양중학교’는
중등이다. 학교명 중간의 글자는 무시하므로 ‘중앙’에 학교급을 초등으로 적으면
초등으로 저장한다. 기존 학생을 일괄 변경하지 않으며, 삭제 충돌 해결 시 학교명과
학교급을 변경하지 않으면 저장된 분류를 유지한다.
학생 목록에서 학교명이 없어도 `school_type`과 `grade`로 찾을 수 있다. 학교명 검색은
초등도 포함하며 `elementary_school`, `middle_school`, `high_school` 필터는 각 이름의
부분 일치로 현재 학원의 목록을 좁힌다(`test_student_list_ordering.py`).
미리보기와 등록 결과가 일치하는지, 실패 행 재등록과 타 학원 분리, 개별 등록 후
수정과 범위 오류 보존은 `test_student_import_followup.py`에서 확인한다.
화면 흐름은 [학생 등록](https://github.com/guswls3028-art/academy-frontend/blob/main/docs/USER-GUIDE-ADMIN.md)을 참조한다.
JSON/import도 명시한 전화번호 0·불리언·문자 오타를 번호 없음이나 다른 번호로 바꾸지 않는다.
학년은 정수만 허용하며 소수·불리언·비유한 수를 학년으로 저장하지 않는다.
Excel은 목록 내보내기 형식인 `1학년`과 전각 숫자도 정수로 읽으며, 초등 1~6·중고등
1~3 범위를 미리보기와 서버 파서에서 확인한다. 학교명이 유형을 식별하면 최종 등록과
같이 학교명을 우선한다(예: 중동고는 HIGH). 성별은 공란 또는 M/F, male/female,
남/여·남자/여자·남성/여성을 M/F로 정규화한다. 모르는 성별을 첫 글자로 추측하거나
공란으로 버리지 않고 실제 행 번호와 함께 오류로 돌려준다. 원본 파일을 수정해 같은
이름으로 다시 선택할 수 있으며, 최종 tenant 학교급 허용 정책은 서버 등록 단계에서
적용한다. 기존 학생의 활성 프로필 갱신은 아래 명시적 선택에만 적용한다.
강의·차시 수강등록은 기존 학생 이름·연락처만 매칭하며 학년·성별을 쓰지 않으므로
이 두 프로필 필드의 신규 등록 검증을 적용하지 않는다.
업로드 재시도는 기존 same-tenant 중복 규칙을 유지하여 학생·학부모 비밀번호를 재발급하지
않고 형제는 별도 학생/User와 동일 Parent를 유지한다.
검증은 실제 `.xlsx` 숫자 셀·혼합 오류 행, 파싱→계정 생성→재업로드→비밀번호 보존·tenant
격리 테스트와 exact 후보의 격리 개발 Excel smoke 및 frontend 계정 실사용 검수로 수행한다.

#### 학생 명부 엑셀에서 기존 학생 정보 유지·갱신

학생 등록 권한이 있는 관리·강사 화면에서 `POST /api/v1/students/bulk_create_from_excel/`에
선택한 파일과 `existing_student_mode`를 보낸다. 생략하거나 `keep`이면 기존 활성 학생의
정보를 그대로 둔다. 이전 화면과 대기 중이던 작업도 이 동작을 유지한다. `update`를 명시한
경우에만 Tools 작업이 프로필을 갱신한다. 다른 값은 업로드 전에 거절한다. JSON 등록,
강의 통합 등록과 수강·차시 명단은 이 옵션을 사용하지 않는다. 신규 생성과 삭제 이력
복원은 각 기존 절차를 유지한다. 소급 변경이나 마이그레이션은 없다.

- 학원 안에서 계정 잠금 후 입력 전 활성 명부를 기준으로 학생 본인 번호 또는 정확한 이름과
  학부모 번호를 대조한다. 한 명만 일치하고 이름과 입력한 연락처가 모두 같아야 한다.
  후보가 여럿이거나 서로 다른 학생을 가리키거나 한 학생이 여러 유효 행에 있으면 해당
  행을 갱신하지 않는다. 형제는 보호자 번호만으로 합치지 않는다.
- 학교명·학교급·학년·고등 반과 계열·성별·메모 및 학원이 정의한 맞춤 항목에 한해
  입력한 값만 반영한다. 이름·연락처·로그인·비밀번호·학부모 연결·안내 대기·수강은
  바꾸지 않는다. 빈 칸과 누락 열은 유지하고 맞춤 항목의 숫자 0은 값으로 처리한다.
  학교명·학교급이 없으면 신규 등록 기본값 대신 기존 학교급으로 학년을 검증한다.
  학교급을 바꿀 때 기존 학년이 맞지 않으면 함께 입력하도록 안내한다. 이전 학교급의 저장 값은
  보존하되 명부·복원·[설문 학생 검색](surveys.md)·[성적표 취합](school-report-collection.md)은
  현재 학교급의 학교명을 사용한다. 현재 학교명이 비어 있어도 이전 학교명으로 대체하지 않는다.
- 작업함과 학생 작업 조회에서 실제 변경은 `updated[]`, 유지·같은 값 재업로드는
  `duplicates[]`, 오류는 `failed[]`로 원본 행 번호와 함께 확인한다. 갱신한 학생에게는
  새 계정 정보를 만들지 않는다. 실패한 행만 수정해서 다시 올릴 수 있다. 작업 결과 저장에
  실패하면 해당 작업의 변경도 취소한다.
- `test_student_import_identity.py`, `test_excel_worker_claim_fence.py`와
  [격리 개발 명부 검증](../operations/persistent-development-runtime.md)에서 보존·충돌·재시도,
  실제 파일 업로드와 명부 재조회를 확인한다. [화면 안내](https://github.com/guswls3028-art/academy-frontend/blob/main/docs/EXCEL-WORKFLOWS.md)

학생-only Excel 등록은 구조 오류(파일 손상, 헤더 없음)는 작업 전체를 실패시키되, 학생 행의 전화번호·학교/학년·맞춤 컬럼·중복 충돌 같은 행 단위 오류는 `failed[]`에 실제 Excel 행 번호와 사유를 기록하고 정상 행을 계속 처리한다. 작업 결과의 `total`은 정상 처리 대상과 행 단위 실패를 모두 포함한다. 강의/차시 Excel 수강등록은 명부에서 찾지 못한 행을 생성·복원하지 않고 건너뛰며 `not_found_students_count`로, 같은 식별자의 활성 학생이 복수인 행은 `ambiguous_students_count`로 반환한다. 매칭된 학생이 하나도 없으면 학생 선등록 또는 중복 명부 정리를 안내하고 작업 전체를 실패시킨다. 일부 행만 제외되면 작업박스가 등록·명부 없음·명부 중복 수를 구분해 경고한다.

학생 등록과 기존 학생 강의·차시 수강 등록에서 교직원이 확인한 명단 시트명은
원본 파일과 함께 `worksheet_name`으로 접수해 해당 학원 작업에 보존한다.
Tools 워커는 표시된 시트 중 이름이 정확히 일치하는 시트만 읽는다.
없거나 숨겨진 시트인 경우 학생·수강을 저장하기 전에 전체 작업을 중단한다.
기존 요청처럼 시트명을 생략하면 표시된 시트에서 명단이 하나일 때만 자동으로
선택한다. 여러 명단이면 시트 선택 후 다시 요청한다. 활성 탭이나 전화번호 열,
행 수에 따른 추정은 이전 명단을 잘못 등록할 수 있어 중단했다. 기존 자료는 유지한다.

학생/보호자 연락처 의미 표식을 일반 `연락처` 별칭보다 먼저 적용하며, 학생 번호만 있는
열을 학부모 번호로 승격하지 않는다. 한 명짜리 명단도 유효한 010 번호가
하나뿐이고 학생 번호로 표시되지 않았을 때는 학부모 연락처로 처리한다.
복수의 일반 전화 열처럼 규칙만으로 모호한 경우에만 마스킹된 샘플을 AI에
보내고, 신뢰도 0.8 미만 또는 AI 장애 시 추측하지 않고 구조 오류로 실패한다.
전화번호 열에서 헤더나 그 아래에 병합된 셀이 있으면 시트명과 위치를 알리고
전체 등록을 중단한다. 학생별 번호를 확인해 병합을 풀고 필요한 행마다 직접
입력한 뒤 재업로드한다. 헤더 위에 있는 제목과 안내문 병합은 허용한다.

테넌트 맞춤 학생 컬럼은 `StudentCustomFieldDefinition`의 안정적인 `key`와
`Student.custom_fields` JSON 값으로 저장한다. Excel 파서는 기존 핵심 헤더를
먼저 매핑하고, 나머지 헤더/값을 `_extra_columns`로 import 서비스까지
전달한다. import 서비스만 현재 테넌트의 활성 컬럼 라벨/별칭을 해석한다.
정의 이름을 바꾸면 이전 이름은 별칭으로 남으며, 컬럼 숨김은 기존 값을
삭제하지 않는다. 맞춤 컬럼이 없는 테넌트의 기존 Excel/JSON 계약은
변경되지 않는다.

계정 안내 암호문은 `Student.pending_account_notice_*`에만 보관한다. 신규 학생의 첫 ACTIVE 수강이 커밋된 뒤 `apps/domains/students/services/account_notice.py`가 계정 안내 outbox를 만들고, 학생·학부모 등 모든 유효 수신자 outbox가 확보된 경우에만 암호문과 대기 시각을 제거한다.

## 2. 현재 진입점

Excel 충돌 해결의 `student_id`도 [생명주기 ID 검증](student-lifecycle.md)을 따른다.
소수·불리언·범위 밖 값을 기존 학생 ID로 바꾸지 않고 해당 행을 `failed`로 반환한다.
행 단위 부분 성공 정책은 유지하므로 뒤의 정상 행은 계속 처리한다. 정상 숫자 문자열
ID와 복원/삭제 후 재등록은 호환된다. 생명주기 충돌의 사용자용 사유는 보존하며,
예상 밖 예외의 내부 내용은 응답 대신 서버 로그에만 남긴다. 실제 API의 잘못된 행
무변경→다음 정상 행 복원 및 재조회 회귀는 `test_bulk_lifecycle_inputs.py`에 있다.

| 진입점 | 위치 | 생성 그래프 처리 |
|--------|------|----------------|
| 단건 생성 | `StudentViewSet.create` | `create_student_account(password=...)` |
| JSON 일괄 생성 | `StudentViewSet.bulk_create` -> `import_students_from_rows` | 학생 도메인 import row SSOT로 중복/복원/생성 판단 |
| 충돌 delete-and-recreate | `StudentViewSet.bulk_resolve_conflicts` -> `resolve_student_import_conflicts` | 영구삭제+재생성 conflict resolution을 학생 도메인 import row SSOT로 처리 |
| 가입 신청 승인 | `approve_registration_request` + view facade | `pending -> approved`와 `create_student_account(password_hash=reg.initial_password)`를 atomic 처리 |
| 강의/차시 Excel 기존 학생 매칭 | `lecture_enroll_from_excel_rows` -> `active_student_by_import_identity` | 동일 테넌트의 활성 학생을 학생번호 exact 우선, 없으면 exact 이름+정규화 학부모 전화번호로 조회하고 수강 등록; 생성·복원·계정 변경 없음 |
| 학생 Excel worker | `ExcelParsingService` -> `import_students_from_rows` | 학생 도메인 import row SSOT로 생성, 첫 수강 전 계정 안내값만 staging |

## 3. 불변 조건

### 최초 계정 안내 접수 확인과 복구

교직원은 학생 상세의 계정 안내 내역에서 `initial_notice`를 조회한다.
`awaiting_enrollment`는 첫 ACTIVE 수강 전, `action_required`는 ACTIVE 수강이
있지만 최초 안내 접수가 완성되지 않은 상태다. `not_pending`는 최초 안내 대기가
없다는 의미이며 수신 성공 증거가 아니다. 기존 학생의 추가 수강은 자동 재발송하지
않는다. 발송 내역의 공급사 접수와 최종 전달은 별도로 확인한다.

같은 학원 교직원만 `POST students/{id}/account-notifications/`의 `target=initial`로
미완료 최초 안내를 다시 요청할 수 있다. 활성 수강이 없거나 이미 접수된 요청은
409, 접수 실패는 연락처·설정 확인 안내와 503을 반환한다. 학생/학부모 계정 잠금과
학생 잠금으로 동시 요청을 직렬화하며, 대기 시작 이후 해당 계정의 기존 outbox를
재사용한다. 이미 큐에 접수됐거나 공급사 결과가 불명확한 건을 다시 발송하지 않는다.
새 학생/학부모 outbox 중 하나라도 확보하지 못하면 이번에 만든 부분 outbox와
on-commit 큐 작업을 롤백하고 암호화된 대기를 유지한다. 모든 outbox 확보 후에만
대기를 제거한다. 기존 계정 비밀번호·세션과 과거 발송 이력을 보존하며, 운영의
과거 대기를 일괄 자동 재발송하지 않는다.

검증: `test_account_notice_recovery.py`의 활성 수강 경계, 부분 실패 롤백,
기존 부분 접수 재사용, 반복 요청·학원 격리 및 계정 비밀번호 보존 회귀.
화면 동선과 390px 확인은 frontend `docs/MESSAGING-OPERATIONS.md`를 따른다.

- `tenant`는 반드시 caller가 resolve해서 전달한다. tenant fallback은 만들지 않는다.
- `student_data.ps_number`는 caller 또는 serializer가 확정한다.
- `password`와 `password_hash`는 동시에 전달하지 않는다. 둘 다 없으면 실제 저장된 학원 학생 정책만 적용하며 미설정은 오류다.
- 학생 전화번호가 비어 있어도 학생 `User`와 `TenantMembership(student)`는 생성된다. 학부모 계정과 공유 계정이 되는 것이 아니다.
- 신규 학부모는 별도의 `parent_password` 입력 또는 학원 학부모 정책을 사용한다. 가입 승인도 학생의 확정 hash/암호화된 선택값을 유지하면서 학부모 규칙을 독립 적용한다.
- 기존 학부모 계정은 hash와 세션을 보존하며 실제 로그인 가능한 값을 재안내한다. 과거 원문을 모르는 경우의 안전한 추가 credential은 [계정복구](account-recovery.md)를 따른다.
- 학생 마스터 생성, 가입 승인, 학생-only Excel/JSON 등록은 알림톡을 발송하지 않는다.
- 신규 학생 생성 시 학생 초기 비밀번호 안내값과 `parent_password_for_notice`를 서로 다른 암호문으로 staging한다. 평문 비밀번호는 DB에 저장하지 않는다.
- 첫 ACTIVE 수강 확정 후 계정 안내는 SYSTEM_AUTO다. 생성 API와 작업 payload에는 발송 여부 옵션이 없으며 발송 시점을 호출자가 바꿀 수 없다.
- 첫 수강 outbox가 완전하지 않으면 암호문을 보존해 동일 수강 요청에서 재시도한다. outbox가 모두 확보되면 암호문을 즉시 지우므로 같은 수강 재시도와 이후 추가 수강은 조용하다.
- 마이그레이션 기본값은 빈 값이므로 배포 전부터 있던 학생은 새 수강을 추가해도 과거 가입 안내를 받지 않는다.
- 학생 전화번호를 나중에 최초 등록하면 기존 학생 계정의 아이디 안내를 새 학생 번호로 발송한다. 비밀번호 변수에는 실제 로그인 가능한 값이 들어간다.
- 정상 학부모 계정의 복원은 비밀번호를 재발급하지 않고 계정 안내도 다시 보내지 않는다.
- 공개 계정복구는 누락 학부모 계정을 생성하지 않고 generic 응답으로 닫는다. 교직원 삭제
  학생 복원은 누락·사용불가 학부모 계정에만 개별 입력 또는 학원 학부모 정책을 적용하고
  알림톡을 예약한다. 알림톡 예약 실패는 해당 복원 전체를 rollback한다.
- Excel 비밀번호 방식이 학생별로 달라지는 경우 학생별 암호문에 해당 값을 staging한다.
- 강의/차시 Excel 수강등록은 기존 학생의 `User.username`, 비밀번호 hash, `token_version`, 학생번호와 pending credential 암호문을 변경하지 않는다. 다른 테넌트·삭제 학생·미등록 학생도 생성하거나 복원하지 않는다.
- 첫 수강 계정 안내 실패는 이미 커밋된 학생/수강 생성을 API 실패로 되돌리지 않는다. 암호문을 보존하고 재시도한다.

## 4. Frontend 계약

- [명단 미리보기](../../../frontend/docs/EXCEL-WORKFLOWS.md)는 숨김 시트를 제외한다.
  학생 우선 학원에서 학부모 번호가 있는 행과 없는 행이 섞이면 학부모 번호가
  있는 행에서 새로 만드는 학부모 계정에만 선택한 초기 비밀번호 방식을 적용한다.
  학교급은 학교명 끝의 초·중·고 또는 정식 명칭을 우선하며 그 외에는 학교유형 열을 사용한다.
- 영문 `Student Name/Student Mobile/Guardian Phone`과 기존 한글 헤더를 지원한다.
  `Guardian Name`·`학부모성명`은 학생 이름이나 전화 컬럼으로 추정하지 않는다.
  학생 이름이 없는 파일은 오류이며 보호자 이름으로 학생을 만들지 않는다.
  표지와 빈 행이 있어도 오류 번호는 선택된 시트의 원래 행 번호다.

- 학생 생성 API 호출은 `src/shared/api/contracts/students.ts`의 `createStudent()`가 canonical mapper다.
- teacher 모바일 생성 시트는 role-local raw `/students/` POST를 쓰지 않고 shared contract를 호출한다.
- admin/teacher Excel 업로드에는 계정 안내 on/off 옵션이 없다. 학생-only 등록에서는 발송하지 않고 첫 수강 확정 시 SYSTEM_AUTO 계정 안내가 발송된다.
- admin/teacher Excel 업로드는 최종 확인창에서 선택되지 않은 학생·학부모 방식을 각각 직접 입력·본인 전화번호 뒤 4자리·랜덤 번호 중 명시 선택해야 등록할 수 있다.
- teacher 모바일 Excel 업로드도 파일 선택 직후 즉시 업로드하지 않는다. `StudentListPage`의 Excel import bottom sheet에서 초기 비밀번호 방식을 명시 확정한 뒤 shared upload contract를 호출한다.
- 학생-only Excel 업로드는 일부 행에 오류가 있어도 등록 버튼을 허용한다. 완료 작업에는 신규/복원/갱신/유지/실패 수와 실패한 실제 Excel 행 번호·이름·사유를 표시한다.
- `random` 작업 완료 시 작업박스에서 비밀번호 목록을 자동 다운로드하며, 완료 항목의 `비밀번호 목록` 버튼으로 다시 받을 수 있다.
- 강의/차시 Excel 수강등록 화면은 초기 비밀번호 방식을 묻지 않으며 `password_mode`·`initial_password`를 전송하지 않는다. 미등록 학생은 학생 등록 화면에서 먼저 등록해야 한다.
- admin의 맞춤 컬럼 관리에서 만든 활성 컬럼은 단건 등록/수정, 목록 컬럼
  선택, 상세, teacher 모바일, Excel 양식/내보내기에 동일한 안정 키로
  투영한다.

## 5. 검증 기준

학생 생성 경로 변경 시 최소 검증:

- `python -m pytest apps\domains\students\tests -q`
- `python -m pytest apps\domains\messaging\tests\test_messaging_service.py -q`
- `python manage.py check --settings apps.api.config.settings.test`
- `python manage.py makemigrations --check --dry-run --settings apps.api.config.settings.test`
- frontend focused ESLint for touched student files
- `pnpm typecheck`
- `pnpm build`
- `pnpm guard:legacy-api`

Excel 파서 변경은 표지+명단 다중 시트, 영문/한글 헤더, 한 명짜리 명단,
학생/보호자 전화 분리, 숨김·복수 명단 선택, 병합 위치와 수정 후 재시도를 확인한다.
`tests/test_jsw_contacts.py`에서 혼합 명단의 학부모 비밀번호를,
`tests/test_tools_excel_roster.py`에서 선택한 시트의 수강 등록과 재시도를 검증한다.

운영 QA는 최소 하나의 disposable 학생을 명부에 생성해 알림톡이 발송되지 않음을 확인하고, 첫 ACTIVE 수강 확정 후 계정 안내 알림톡 발송과 로그인을 확인해야 한다. 이어서 수강·강의와 학생을 cleanup(soft delete + permanent delete)하고 잔여 데이터가 없는지 확인한다.

초기 설정 GET/PATCH·단건 역할별 입력·암호화 보관·기존 계정 보존은
[학부모 계정](parent-account.md)의 현재 계약을 따른다. 설정 변경은 신규 계정부터
적용하며 공개 가입자의 선택값은 유지한다. 등록/수강/재안내의 실제 JWT 검증은
`test_account_notice_credentials.py` 및 첫 수강·공개 복구·PostgreSQL 잠금 회귀에 있다.
