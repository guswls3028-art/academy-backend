# 학생 생명주기 SSOT

**상태:** Active
**최종 점검:** 2026-10-09
**코드 기준:** `apps/domains/students/services/lifecycle.py`, `apps/domains/enrollment/services/lifecycle.py`, `apps/domains/students/views/student_views.py`

## 1. 상태

| 상태 | 판정 | 진입 |
|------|------|------|
| Active | `Student.deleted_at IS NULL` | 학생 생성 또는 복원 |
| Soft-deleted | `Student.deleted_at IS NOT NULL` | `soft_delete_student()` |
| Restored | 다시 Active | `restore_student()` |
| Permanently deleted | DB row 제거 | `permanently_delete_students()` |

학생 삭제/복원/영구삭제 신규 코드는 view나 management command에 직접 구현하지 않는다.
HTTP와 운영 명령은 생명주기 서비스를 호출하는 compatibility facade다.

교직원 `bulk_delete`·`bulk_restore`·`bulk_permanent_delete`는 객체 본문의 비어 있지
않은 `ids` 배열을 받는다. 각 ID는 양의 bigint 범위 정수 또는 공백을 제거한
1~19자리 ASCII 숫자 문자열이어야 한다. 불리언·소수·객체·누락값·범위 초과가
하나라도 섞이면 학생 조회/변경 전에 전체 요청을 400으로 거부한다. 잘못된 항목을
버리고 나머지만 변경하지 않는다. 중복 ID는 한 번만 처리하며 기존 소프트 삭제의
요청당 200건 제한, 현재 학원 역할·학원/삭제 상태 범위, 반복 요청의 0건 응답은 유지한다.
내부 `permanently_delete_students`도 같은 검증을 사용하고 잘못된 선택은
`StudentLifecycleError(code=invalid_student_ids)`로 거부한다. 내부의 빈 선택은
기존처럼 0건이며, 사용자 데이터·마이그레이션 변경은 없다.

영구삭제의 예상 밖 오류는 500과 `student_permanent_delete_failed` 및 재시도 안내를
반환한다. 내부 예외·저장소 키는 서버 로그에만 남긴다. 기존 관리자/강사 선택 및
오류 UI 계약은 유지하며, 정상 삭제→목록 제외→복원→상세 재조회→영구삭제와
중복 재시도·다른 학원 보존은 `test_bulk_lifecycle_inputs.py`의 실제 JWT API 회귀로
확인한다. 파일 정리·동시성 회귀는 기존 생명주기 및 tenant 격리 검사가 소유한다.

서로 혼동하면 안 되는 상태 축은 다음과 같다.

| 축 | 저장값 | 의미 |
|---|---|---|
| 학생 삭제 | `Student.deleted_at` | 학생 계정·업무 접근 정지와 복구 가능 상태. 모든 학원에서 자동 만료 없이 보관 |
| 계정 접근 | `User.is_active` + 현재 tenant의 `TenantMembership.is_active` | 현재 tenant 로그인 가능 여부 |
| 관리 대상 | `Student.is_managed` | 교직원 목록/업무 분류이며 로그인·수강 권한을 바꾸지 않음 |
| 강의 수강 | `Enrollment.status` | 강의별 `ACTIVE`/`PENDING`/`INACTIVE` 권한 |

## 2. Soft Delete

SSOT: `soft_delete_student(student, tenant=...)`

- `deleted_at`을 기록하고 `ps_number`를 `_del_{student.id}_{old}`로 보존한다.
  정상 입력 아이디는 기존 DB 한계와 같은 50자이다. 삭제용 내부 저장은 원본
  50자 + `_del_` 5자 + 양의 bigint ID 최대 19자 + `_` 1자를 모두 보존하도록
  `Student.ps_number`, Inventory 폴더·파일의 `student_ps`를 75자로 확장한다.
  원본을 자르거나 해시로 대체하지 않아 단일/일괄 삭제 후 동일 번호 복원·재사용과
  저장소 소유권 판정이 유지된다. 기존 50자 컬럼에서는 유효한 긴 아이디의 삭제가
  PostgreSQL DataError/HTTP 500으로 실패할 수 있었다. 생성 serializer와 내부 생성
  경로에서 50자 초과를 명시적으로 거부하여 기존 DB 오류도 필드 검증으로 바꾼다.
  기존 학생 자가 변경 `PATCH /students/me/`의 `username`도 기존 공백 제거 후
  50자를 검사한다. null/누락은 기존처럼 변경하지 않으며, 그 외 비문자열이나
  50자 초과는 계정/프로필 변경 전에 400으로 거부한다. 정상 50자 입력과
  tenant 내부 username 동기화·계정 안내/실패 시 rollback은 유지한다.
- 같은 학생의 Inventory 폴더·파일 `student_ps`도 삭제용 번호로 함께 옮긴다.
  원본 R2 key/내용은 바꾸지 않는다. 원래 번호를 새 학생이 사용해도 이전 자료를
  조회하거나 자기 자료로 가져갈 수 없으며, 복원하면 원래 학생의 metadata만 되돌린다.
  기존 번호에 소유자를 확인할 수 없는 자료가 남아 있으면 신규 생성·복원은
  `student_storage_namespace_conflict` 또는 아이디 필드 오류로 중단한다. 기존 행을
  새 학생에게 자동 배정하거나 삭제하지 않는다.

이 변경의 학생/Inventory expand migration을 새 코드보다 먼저 적용한다. 기존
이미지는 확장된 문자열을 기존 `_del_{id}_{original}` 계약으로 읽으므로 이미지
롤백 시 75자 DB를 유지한다. 명시적인 스키마 역적용과 과거 migration 호환 검사에서는
모든 대상 값이 50자 이하일 때만 축소를 허용한다. 각 migration은 같은 원자적 transaction을
요구하며, PostgreSQL에서는 길이 검사 전에 대상 테이블에 `ACCESS EXCLUSIVE` 잠금을 잡아
뒤따르는 축소 DDL까지 유지한다. Inventory의 두 테이블은 정해진 테이블명 순서로 한 번에
잠근 뒤 검사한다. 50자를 넘는 값이 하나라도 있으면 DDL 전에 `IrreversibleError`로
중단하므로 검사 후 동시 쓰기가 끼어드는 경합도 없다. PostgreSQL의 varchar 축소 cast로
원본을 절단하거나 사용자 자료를 지워 롤백하지 않는다. 데이터 복사·R2 key 변경은 없다.
`test_deleted_identifier_storage.py`는 실제 JWT bulk 삭제/반복/복원, 최대 bigint와
40/50자·한글 아이디, 계정/학부모/성적/수강/저장소 key 보존·다른 학원 보호를 검사한다.
PostgreSQL에서는 실제 50→75 확장, 50자 이하 역적용·재확장, 잠금→검사→DDL 순서와
긴 값의 역적용 차단도 검증한다. 기존 가입 이력 migration 검사도 원래 기대값대로 유지한다.
- `Parent` 직접 연결을 끊는다.
- 순수 학생 계정이면 해당 테넌트의 `student` 멤버십을 비활성화하고, 남은 활성 멤버십이 없을 때만 `User.is_active=False`로 둔다.
- 같은 사용자에게 다른 테넌트 멤버십이나 같은 테넌트의 staff/teacher/admin/owner/parent 역할이 남아 있으면 전역 계정을 잠그지 않는다.
- 각 enrollment의 현재 상태를 `status_before_student_deletion`에 먼저 기록한 뒤
  `INACTIVE`로 일시 정지한다. enrollment, 차시 명단, 출결, 성적, 과제, 영상 진도
  행을 이동·복제·삭제하지 않는다.
- `status_before_student_deletion`은 lifecycle 내부의 일회성 DB marker이며 학생·수강
  API 응답이나 OpenAPI 계약에 노출하지 않는다.
- 자동 배정 수강료는 enrollment 비활성화와 같은 트랜잭션에서 비활성화한다.
- clinic 예약 취소는 clinic lifecycle hook을 통해 수행한다.
- 삭제된 학생은 수강 bulk 등록, enrollment 활성/대기 전환, 차시 명단 추가 경로에서
  fail-closed로 거절한다.

## 3. Restore

SSOT: `restore_student(student, tenant=..., profile_data=None, parent_initial_password=None)`

- `_del_` 접두사에서 원래 `ps_number`를 복원한다.
- 같은 테넌트 활성 학생과 아이디 충돌이 있으면 실패한다. 이미 사용 중인 번호 오류를
  먼저 반환하며, 학부모 계정 복구나 자료 이동은 수행하지 않는다.
- `User.is_active`, 학생 전화번호, 테넌트 멤버십, Parent 연결을 복원한다.
- `status_before_student_deletion`이 있는 enrollment만 삭제 전 상태로 복원하고 marker를
  비운다. 원래 `INACTIVE`였던 수강은 계속 `INACTIVE`, 원래 `PENDING`은 계속
  `PENDING`이다.
- 복원 시점에 `Lecture.is_active=False`이거나 `end_date`가 지난 강의는 삭제 전 상태가
  `ACTIVE`/`PENDING`이어도 `INACTIVE`로 유지한다.
- 활성으로 돌아온 enrollment의 수강료 연결은 다시 계산하지만, 기존 enrollment를
  복원하는 동작만으로 첫 계정 안내를 재발송하지 않는다.
- 정상 학부모 계정이 있으면 복원은 그 비밀번호를 바꾸거나 계정 안내를 재발송하지
  않는다. legacy 데이터에 학부모 계정이 없거나 비밀번호를 사용할 수 없으면 임의값을
  만들지 않고 `parent_account_password_required`로 실패한다.
- 교직원 `bulk_restore`는 선택 입력 `parent_initial_password`를 받을 수 있다. 이 값은
  누락·사용불가 학부모 계정에만 적용되며 정상 계정에는 적용되지 않는다. 새 자격 증명을
  만든 경우 학부모 알림톡도 같은 transaction에서 예약하고, 예약 실패 시 해당 학생
  복원과 계정 생성을 함께 rollback한다.

`enrollment.0002_student_deletion_status_snapshot` 적용 전에 이미 삭제되어 있던 학생의
원래 수강 상태는 과거 `INACTIVE` 덮어쓰기로 복원할 수 없다. 마이그레이션은 이를
추측하지 않고 현재 수강을 `INACTIVE`, 삭제 전 상태 snapshot도 `INACTIVE`로 기록한다.
따라서 legacy 삭제 학생 복원은 계정과 데이터 연결을 복구하되 수강을 임의로 열지
않으며, 필요한 강의만 교직원이 명시적으로 재등록한다.

무중단 롤링 교체 중에는 마이그레이션이 설치한 PostgreSQL trigger가 구 런타임의
`QuerySet.update(status="INACTIVE")`도 보완한다. 학생이 이미 soft-deleted이고 기존
수강 상태가 `ACTIVE`/`PENDING`이며 marker가 비어 있을 때만 `OLD.status`를 marker에
원자 기록한다. 신 런타임의 명시적 dual-write가 있으면 trigger는 개입하지 않는다.
reverse migration은 같은 이름의 trigger와 function만 정확히 제거한다.

수강·차시 명단 batch write는 요청 순서와 무관하게 중복 제거한 Student ID 오름차순으로
먼저 잠근다. 차시 명단은 Student 행을 선점한 뒤 Enrollment 행도 오름차순으로 잠그고,
DB에서 다시 읽은 tenant/lecture/status만으로 등록 여부를 결정한다. API가 전달한 오래된
Enrollment 인스턴스의 상태는 권한 판정에 사용하지 않는다.

차시 명단 조회는 과거 명단 보존을 위해 비활성 수강 행도 반환할 수 있으며, 각 행의
현재 수강 상태를 `enrollment_status`로 함께 제공한다. 직전 차시 복사와 시험·과제
자동 배정처럼 현재 쓰기 대상을 만드는 소비자는 `ACTIVE` 행만 사용한다. 누락되거나
알 수 없는 상태는 활성으로 추측하지 않고 제외하며, 최종 write는 위 잠금 가드에서
다시 검증한다.

## 4. Permanent Delete

영구 삭제는 해당 학생의 복습영상 누적시간과 연결된 재생 권한도 함께 삭제한다.
영상 소유 학원이 다르면 전체 영구 삭제를 중단한다. 휴지통 이동과 복구에서는 누적시간을 보존한다.

SSOT: `permanently_delete_students(tenant=..., student_ids=[...])`

현재 facade:

- `StudentViewSet.bulk_permanent_delete`는 이미 보관한 학생만 영구 삭제한다.
- `StudentViewSet.bulk_permanent_delete_active`는 재원생만 영구 삭제한다.
- `StudentViewSet.bulk_resolve_conflicts`의 delete 후 재등록 경로
- `StudentViewSet.deleted_duplicates_fix`
- `check_deleted_student_duplicates --fix`

인증된 같은 학원의 교직원은 학생을 보관하거나 즉시 영구 삭제할 수 있다.
개별 DELETE는 기존처럼 퇴원 보관 후 학부모 퇴원 알림을 요청한다.
`bulk_delete`는 알림 없이 보관한다. 둘 다 기존 복구 경로를 유지한다.

즉시 영구 삭제는 `POST /api/v1/students/bulk_permanent_delete_active/`에
중복 없는 양의 정수 배열 `ids`(1~200명)와 확인 인원 `confirmed_count`를 보낸다.
잘못된 수량이나 ID는 400이다. 학원·계정·학생을 잠그고 재원생 명단과 대조한다.
누락·타 학원·보관 중인 학생이 한 명이라도 있으면 409 `student_selection_changed`로
전체를 거부한다. 목록을 새로 읽고 대상을 다시 확인한다. 보관 처리와 기존 영구 삭제를
같은 트랜잭션에서 수행하며 퇴원 알림은 요청하지 않는다. 생성 중인 오답노트나
보관 자료의 소유권 충돌 등으로 거부되면 보관과 접근 정지까지 모두 되돌린다.
성공 응답의 `deleted`와 `storage_cleanup.pending/failed`로 삭제 수와 후속 정리 상태를 확인한다.
`test_bulk_lifecycle_inputs.py`에서 권한·명단·반복 요청과 롤백을 검증한다.

정리 범위:

- enrollment 및 enrollment child
  - 주간 안내의 학생별 초안·확정 전문과 출결 알림의 학생별 접수 행은 해당 수강과 함께 삭제한다.
    공통 안내와 다른 수강생의 기록은 유지한다. 차시·수강 또는 연결된 출결 outbox의
    학원이 다르면 삭제를 중단한다. 대기 중인 알림은 워커가 수강과 접수 행을 다시 확인한다.
  - 학부모 공개 평가 코멘트(`ParentAssessmentComment`)와 모든 수정 이력은
    삭제 대상 수강에 한해 함께 삭제한다. 직접 SQL로 수강을 삭제하기 전에
    ORM cascade로 코멘트와 revision을 정리하며 작성자 계정은 삭제하지 않는다.
    코멘트 tenant 또는 연결 차시의 강의 tenant가 다르면 기존 그래프 검증에서
    `409 cross_tenant_reference`로 전체 작업을 중단하고 원본과 이력을 보존한다.
  - 학생 영구 삭제 시 과제 검사(`HomeworkInspection`)의 풀이 수·코멘트는
    삭제 대상 수강에 한해 정리한다.
    동명이인의 수강 기록과 과제 원본은 보존한다. 검사 기록·검사 차시·과제·과제 차시의
    학원 중 하나라도 대상 수강의 학원과 다르면 전체 삭제를 중단한다.
    일반 수강 삭제는 ORM으로 검사 행을 함께 정리하며, 작성자 계정 삭제는
    검사 기록을 유지하고 작성자 참조만 비운다.
  - 주간지 OMR은 대상 수강의 코멘트 이력과 모든 응시 시도를 사진·수강보다 먼저 삭제한다. 학원·강의·과제와 사진 제출의 수강·학생 소유권을 확인한다. 남겨야 할 응시 시도가 같은 사진을 참조하거나 소유권이 어긋나면 영구삭제 전체를 되돌리고 파일 정리도 보류한다. 소유권을 복구한 뒤 같은 학생으로 재시도한다. 반의 Day·정답표·문항 유형, 다른 수강생의 답안·사진·채점 기록은 보존한다. 대상 사진의 실제 파일은 기존 커밋 후 정리 절차를 따른다.
- lecture section assignment
- fees: `StudentFee`, `StudentInvoice`, `InvoiceItem`, `FeePayment`
- submissions/results/homework/progress/video/clinic/community의 학생 참조
  - `StudentReportedScore`, 학생 지원 세션, 비활성 수강·직접 영상 권한을
    학생 행 삭제 전에 같은 tenant 범위로 정리한다.
  - 수강이 먼저 삭제되어 `Submission.enrollment=NULL`인 제출도 삭제 대상
    학생 전용 계정의 tenant-scoped submission이면 포함한다. 같은 tenant의
    Parent/Staff/비학생 역할도 가진 계정은 `Submission.user`만으로 학생 owner를
    추측하지 않고 삭제 대상 enrollment로 직접 귀속된 submission만 포함한다.
    따라서 해당 계정이 다른 학생을 위해 만든 제출과 media는 보존한다.
    제출 도메인이 `SubmissionMedia`/legacy `file_key` cleanup intent와 child 행을
    먼저 기록한 뒤 부모 `Submission`을 삭제한다. OMR batch 이력은 보존하고 해당
    submission 참조만 `NULL`로 바꾼다.
  - `WrongNotePDF.file_path`도 같은 durable intent에 Storage 버킷 대상으로 기록한다.
    제출 object는 AI 버킷 대상이므로 같은 문자열 key여도 버킷을 혼동하지 않는다.
- 해당 삭제용 학생 번호에 연결된 Inventory 폴더·파일. 학생 번호를 재사용한
  활성 학생의 자료와 연결을 추측하지 않는다. Storage 원본은 정확한 file ID와
  canonical tenant key에 대한 durable cleanup intent를 먼저 기록하고 삭제한다.
  다른 owner가 살아 있는 공유 key는 보존하며, 유효한 intent가 없는 자료를
  raw cascade로 제거하지 않는다.
- 학생 프로필 사진은 보관·복원 중에는 원본과 연결을 유지한다. 재원생 즉시 영구 삭제와
  보관함 영구 삭제에서 잠근 학생의 `profile_photo_r2_key`가 있으면 현재 업로드 경로
  `tenants/{학원 ID}/profiles/students/{학생 ID}/{소문자 16진수 8자}.{확장자}`와 정확히 대조한다.
  확장자는 `jpg`, `jpeg`, `png`, `gif`, `webp`이며 `apps/core/r2_paths.py`의
  `profile_photo_key`와 일치해야 한다. 경로나 소유권이 불명확하면
  `409 storage_cleanup_scope_mismatch`로 선택 전체를 중단한다. 연결 상태를 확인하고
  바로잡은 뒤 다시 요청한다. 기존 원본을 추측해서 찾거나 과거 삭제 건을 소급 처리하지 않는다.
  학생 행을 삭제한 뒤 같은 트랜잭션에서 다른 참조가 없는 사진만 Storage 정리 대상으로
  기록한다. 기록 실패 시 학생 삭제도 취소한다. 커밋 후 실제 삭제가 실패하면 기존 정리
  건수와 재시도 절차에 포함하며 다른 소유자가 참조하는 원본은 보존한다.
- 삭제 대상 테넌트의 student 멤버십과 pending password reset
- 다른 활성 멤버십·Parent·Staff·staff-role 멤버십이 없는 orphan `User`

안전 규칙:

- 삭제 대상 학생은 반드시 같은 tenant의 soft-deleted 학생이어야 한다.
- 같은 사용자가 다른 테넌트나 같은 테넌트의 비학생 역할로 남아 있으면 User와 해당 멤버십을 보존한다.
- 보존되는 사용자가 과거 soft delete 때문에 비활성화되어 있고 활성 멤버십이 남아 있으면 재활성화한다.
- Student, Enrollment, Submission reverse graph의 tenant-bearing 직접 FK와 소유
  exam/session/lecture/video/batch tenant가 다르면 어떤 DB/R2 변경보다 먼저
  `409 cross_tenant_reference`로 중단한다. legacy OMR batch item의 nullable
  `tenant_id`는 parent batch가 exact tenant일 때만 허용하고 submission 참조만 비운다.
- 삭제 대상 object key를 같은 owning bucket의 다른 submission/media 또는 등록된
  inventory/exam/community/student/matchup/tools/public/video owner가 참조하면 R2 object를
  보존한다. 대상 tenant·행·버킷을 키 문자열만으로 추측하지 않는다.
- DB transaction은 object를 삭제하지 않는다. `(tenant, bucket, object_key)` cleanup
  intent가 DB 삭제와 함께 commit된 다음 callback이 처리한다. provider 실패는 raw
  예외 대신 `storage_delete_failed`를 남기며 pending/failed intent는 반복 실행해도
  완료 key를 다시 처리하지 않는다. 15분 지난 PROCESSING claim만 token으로 회수한다.
- 영구삭제 API 성공 응답은 `deleted`와
  `storage_cleanup: {pending, failed}`를 반환한다. 저장 namespace 불일치 또는 진행 중
  media upload는 `409 storage_cleanup_scope_mismatch`로 전체 mutation을 중단한다.
- `SubmissionMedia.UPLOADING`은 1시간 upload lease 동안 같은 `409`로 보호한다.
  lease가 지난 row는 중단된 업로드로 회수해 durable AI cleanup intent에 넣고 DB
  삭제를 진행한다. 늦게 끝난 PUT의 finalize는 row와 cleanup intent를 다시 잠가
  확인하며, 소유권을 잃었으면 row를 되살리지 않고 key를 동일 intent로 재정리한다.
- 현재 cross-domain 정리는 guarded raw SQL graph다. 장기 목표는 각 도메인 cleanup hook/event로 분해하는 것이다.

### 과제 검사 저장과 구·신 버전 호환

1. 먼저 `results.0024_homeworkinspection`, 모델 등록 및 학생 영구 삭제
   정합성 검사를 배포한다. 이 배포의 새 검사 데이터 생성은 0건이다.
   기존 학생 영구 삭제와 수강 삭제를 확인하고, 삭제를 수행할 수 있는
   API·워커·관리 명령이 호환 버전으로 수렴한 실행 기록을 남긴다.
2. 격리 PostgreSQL에서 새 버전으로 검사 행을 저장한 뒤 호환 버전으로
   학생 영구 삭제와 수강 직접 삭제를 확인한다. 정상 삭제는 해당 수강의
   검사 행만 정리하고, 학원이 불일치하는 참조는 작업 전체를 중단한다.
   작성자 삭제는 검사 값과 코멘트를 유지하고 작성자 참조만 비운다.
   강의·차시의 물리 삭제와 과제 제거는 각 경로의 기존 차단·보존 규칙을 확인한다.
3. 호환 버전의 운영 확인과 격리 검증을 통과한 뒤 과제 검사 저장 API와
   화면을 배포한다. 운영 장애 복구에는 0024와 삭제 호환 코드를 유지한
   새 커밋을 만들어 [상태 저장 서비스의 roll-forward 절차](../../scripts/v1/README.md#안전-롤백)로 배포한다.

## 5. Retention 운영

- 학생 기록의 복구 여부를 학원이 결정하도록 30일 뒤 자동 영구 삭제를 폐지했다.
  기존 퇴원생과 새로 보관하는 학생 모두 기간과 무관하게 보관한다.
  계정과 업무 접근 정지·복구 규칙은 유지하며 이미 영구 삭제된 기록은 복원하지 않는다.
  `students.0023`은 필드 설명만 바꾸고 기존 행을 수정하지 않는다.
- EventBridge `academy-v1-purge-soft-deleted`는 매일 03:15 KST에 API 컨테이너에서
  호환 명령 `python manage.py purge_deleted_students`를 호출한다.
  이 명령은 학생을 조회하거나 삭제하지 않고 기존 저장소 정리 요청만 최대 1,000건
  재시도한다. 기존 `--days` 값은 무시하며 `--dry-run`은 저장소도 건드리지 않는다.
  영상 정리 일정은 그대로다. 수동 재시도는 `python manage.py process_submission_storage_cleanup --limit 1000`.
  이전 버전의 예약 명령은 학생을 지울 수 있으므로 롤백 시 이 보관 정책을 유지하는
  버전으로 복구한다.
- `test_bulk_permanent_delete_tenant_isolation.py`에서 장기 보관, 수강료 보존,
  명시적 영구 삭제와 저장소 재시도를 검증한다.
- 수동 점검:

```powershell
python manage.py check_deleted_student_duplicates --dry-run
python manage.py check_deleted_student_duplicates --fix
python manage.py purge_deleted_students --dry-run
python manage.py purge_deleted_students
```

## 6. 검증 기준

- soft delete, restore, permanent delete는 학생 생명주기 테스트에 포함되어야 한다.
- soft delete/restore 변경 시 `ACTIVE`/`PENDING`/`INACTIVE` 보존, 삭제 중 종료된 강의
  비활성 유지, 정상 계정의 안내 미발송, 명시 비밀번호로 복구한 학부모 계정의 필수
  안내와 실패 rollback, 삭제 학생 수강/차시 등록 차단을 함께 검증한다.
- PostgreSQL에서는 구 런타임 형태의 상태 일괄갱신→신 런타임 복원과, 역순으로 겹치는
  수강/차시 batch write가 교착 없이 끝나는지 함께 검증한다.
- `test_bulk_lifecycle_inputs.py`에서 사진의 보관·복원, 다른 학원·학생 경로 거부,
  다른 참조 보존, 정리 요청 저장 실패 시 롤백, 커밋 후 실패 건수와 중복 없는 재시도를 확인한다.
- permanent delete 변경 시 최소 검증:
  - tenant isolation
  - cross-tenant User 보존 및 재활성화
  - same-tenant parent/staff/teacher 계정 보존
  - fee/section/video-comment dependency cleanup
  - reported score/support session/video entitlement cleanup
  - detached submission media R2/row cleanup과 공유 object 보존
  - AI/Storage bucket 분리, DB rollback 전 object 미삭제, 부분 실패 재시도
  - 오답노트 PDF의 동일한 post-commit cleanup과 scheduled retry
  - OMR batch submission 참조 nulling
  - `Student`/`Enrollment`/`Submission` reverse FK graph 및 storage owner registry drift
  - corrupt cross-tenant child reference 차단
  - purge/duplicate cleanup command routing

## 5. 학생 자료 소유권과 동시성

프로필 수정에서 삭제되지 않은 현재 학생이 같은 테넌트의 동일 아이디를 유지하면,
그 아이디에 연결된 자신의 폴더·파일 때문에 아이디 중복으로 거부하지 않는다.
일반 프로필 수정과 동일 아이디를 명시한 수정 모두 저장자료의 namespace/R2 key를
보존한다. 다른 아이디로 변경할 때의 고아 자료 보호, 다른 학생·테넌트의 소유권,
다른 사용자와의 로그인 충돌 검사는 그대로 적용한다.

학생 생성·아이디 변경·삭제·복원·영구삭제와 Inventory 업로드·이동·삭제는 같은
tenant/학생 번호의 transaction advisory lock을 사용한다. 여러 번호는 정렬해 잠근다.
PostgreSQL에서 생성 경로는 Tenant/User FK-compatible reference gate를 먼저 잡아
학부모·사용자 생성과 학생 번호 변경 사이의 잠금 순서를 유지한다. 최신 초기
비밀번호 명시선택과 암호화된 첫 계정 안내 정책은 [학생 생성](student-creation.md)을 따른다.

학생 프로필 수정은 Tenant reference gate 다음에 학생 User, 현재 학부모 User,
요청한 학부모 전화번호의 기존 User(Parent가 없는 계정 포함)를 합쳐 PK 오름차순으로
잠근 뒤 Student를 잠근다. 계정 연결이 대기 중 바뀌면 변경을 롤백하고 새로고침 후
재시도를 안내한다. 잠금 후 읽은 최신 Student에 요청한 필드만 적용하며, 계정 안내는
그 결과의 실제 변경 필드와 학부모 연결·초기화 결과로 판단한다. 기존 학부모
비밀번호·학부모 전화번호 변경 권한·암호화 안내 정책은 그대로 유지한다.

삭제 학생 복구도 현재 연결과 요청한 학부모 계정을 먼저 조회하고 전체 User를
PK 오름차순으로 잠근 뒤 Student를 잠근다. 가입 승인의 기존·삭제 계정 확인은
같은 User 순서 다음에 Parent 연결을 잠가 재검증한다. 학부모 계정 생성·연결 역시
기존 User를 Parent보다 먼저 잠근다. 이미 계정을 잠근 프로필·복구 흐름은 그 집합을
생성 서비스에 전달하며, 대기 중 새로 발견한 다른 기존 계정은 저장 전에 재시도한다.

### 엑셀 일괄 등록과 계정 잠금

엑셀의 claim 검증 거래처럼 여러 행을 하나의 거래에서 처리할 때는 첫 행을
변경하기 전에 Tenant 참조 잠금과 모든 유효 행이 참조하는 기존 Student/Parent
User 잠금을 User ID 오름차순으로 확보한다. 행 입력 순서와 생성·중복·복원·실패
결과의 순서는 유지한다. 바깥 거래가 없는 직접 등록은 기존처럼 행별로 커밋한다.

행 처리와 생성 재시도에는 확보한 User 집합의 복사본을 전달한다. 성공한 행에서
직접 만든 계정만 다음 행에 재사용하며, 실패·롤백된 행의 계정을 포함하지 않는다.
복원·학부모 연결 재조회에서 예상하지 못한 기존 User가 발견되면 추가 User 잠금과
정식 데이터 변경 전에 해당 행을 실패로 보고한다. 다른 정상 행의 결과를 숨기거나
전체 성공으로 표시하지 않으며, 입력을 새로 확인한 후 실패한 행을 재시도할 수 있다.
기존 정상 비밀번호와 암호화 계정 안내는 유지한다. AI claim/결과/원본 R2 보존의
소유 규칙은 [AI 상태 전이](state-transitions.md)의 검증 경로를 따른다.

PostgreSQL 회귀: `tests/test_student_score_profile_concurrency_pg.py`의 역순 학부모
2행 등록 ↔ 프로필 수정, 서로 역순인 2개 일괄 등록, 변경된 연결/복원 참조와 행별
롤백을 검증한다. 일반 등록 결과·실제 저장 및 재조회·기존 비밀번호·암호화 안내를
함께 확인한다. provider·운영 배포 증거를 이 소스 회귀 결과로 대체하지 않는다.

업로드·이동은 원본 쓰기 후 소유자/폴더/namespace가 여전히 같은지 잠금 아래 다시
검증한다. 변경됐으면 새 metadata를 만들지 않고 이번 요청의 임시 key만 보상 정리한다.
삭제용 번호와 이전에 남은 자료의 소유권을 추측해 일괄 이관하는 migration은 없다.
기존 자료의 소유자 확인 후 명시적으로 복구하며 원본을 보존한다.

회귀: `apps/domains/students/tests/test_inventory_namespace_ownership.py`는 삭제 →
번호 재사용 → 새 학생 번호 변경 → 기존 학생 복구와 타 tenant 자료 보존을 검사한다.
`test_identity_lifecycle.py`, `test_bulk_permanent_delete_tenant_isolation.py`,
`test_lifecycle_tenant_gate_concurrency_pg.py` 및 Inventory의
`test_student_upload_lifecycle_concurrency_pg.py`를 함께 사용한다. SQLite 통과는
PostgreSQL 잠금 동시성 또는 운영 반영 증거를 대신하지 않는다.

### 구·신 API 교체 중 학생 등록

구 API의 학부모 복구가 Parent 다음 User를 잠그는 동안 새 학생 등록은 User 다음
Parent를 잠글 수 있다. 학생 생성 API는 PostgreSQL 교착 오류(`40P01`)를 받으면
생성 거래 전체가 롤백된 뒤 같은 요청을 한 번만 다시 검증·실행한다. 학생·계정·안내
쓰기와 commit callback을 부분적으로 반복하지 않는다. 이미 바깥 거래 안에서
호출됐거나 다른 DB 오류이거나 재시도도 실패하면 원래 오류를 전파한다. 대기 중 다른
요청이 학생을 생성했다면 기존 중복/삭제 학생 확인을 다시 적용한다.

이는 구 프로세스의 잠금 순서를 바꾸거나 모든 혼합 세대 요청이 오류 없이 끝난다는
보장이 아니다. 교체 완료와 구 프로세스 종료를 확인하고, 실제 PostgreSQL에서
실패 거래의 부분 쓰기 없음, 재시도 성공과 저장·재조회, 기존 학부모 계정 보존을 검증한다.

### 학원 대화의 학생 영구 삭제

학생 계정 정리에서 제거 대상으로 판정한 해당 학원의 학생 멤버십에 대해 개인방·본인
발신과 읽음 기록을 먼저 삭제한다. 다른 반 참여자의 발신 및 다른 학원 멤버십에 속한
발신은 남는다. 방과 참여자의 학원이 서로 다른 참조가 발견되면 삭제 트랜잭션 전체를
되돌린다. [대화 권한·회귀 검사](community.md#학원-대화)
