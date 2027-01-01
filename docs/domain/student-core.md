# Student Domain Core SSOT

## 정성원영어 학생 연락처

정성원영어의 활성 학원과 프로그램에서만 아래 예외를 적용한다.
`jsw_enabled`가 학원 ID와 코드 `jeongseongwon-lab`을 함께 확인한다.
격리 개발 환경에서는 전용 기능이 켜진 일회용 QA 학원으로 검증한다.
기존 계정과 발송 이력은 일괄 변경하지 않는다.

- 직원 등록·수정, 공개 가입, JSON 일괄 등록은 학생 본인 `phone`을 입력한다.
  `parent_phone`은 선택이며 생략하면 신규 학부모 계정을 만들지 않는다.
  학생에게 휴대폰이 없을 때만 `no_phone=true`, 빈 학생 번호, 유효한 학부모 번호를 보낸다.
  같은 번호를 두 칸에 입력하거나 대체 번호를 쓰면 해당 필드의 오류를 고쳐 다시 제출한다.
  학부모 번호는 학생 계정의 로그인 ID나 본인 번호로 복사하지 않는다.
- 번호 변경은 잠근 학생의 현재 정보와 합쳐 검증한다. 직원이 학부모 번호를 비우면
  이 자녀와의 연결만 해제한다. 형제자매의 연결·계정·비밀번호는 보존한다.
  학생 본인은 학부모 연결을 변경할 수 없다.
- 가입·등록·삭제 이력 확인에서 빈 학부모 번호로 동명이인을 묶지 않는다.
  엑셀의 번호 열과 복구 조건은 [학생 생성](student-creation.md)을 따른다.
- 첫 수강의 기본 안내는 학생 계정 한 건이다. 권한 있는 직원이 학부모의 이번 발송을
  선택하면 학부모 계정에 따로 안내한다. 휴대폰이 없는 학생에게는 학생 안내만
  등록된 학부모 번호로 보낸다. [알림톡 정책](../ssot/messaging-policy.md)을 적용한다.
- `tests/test_jsw_contacts.py`에서 등록·승인·수정·일괄 입력과 재조회, 형제자매 접근,
  기본·선택 발송 및 워커의 수신처 재검증과 학원 격리를 확인한다.

## 강의에서 학생과 수강 함께 등록

교직원이 강의 수강생 화면에서 한 번 선택한 파일로 신규 학생과 수강을 함께 등록한다.
학생 명부 전용 가져오기와 기존 학생 전용 강의·차시 등록은 별도 동작을 유지한다.
같은 이름의 다른 학생이나 형제자매가 잘못 배정되지 않도록 파일 이름으로 반을 결정하지 않는다.
화면 흐름은 [엑셀 사용 가이드](https://github.com/guswls3028-art/academy-frontend/blob/main/docs/EXCEL-WORKFLOWS.md)를 따른다.

1. `POST /api/v1/students/course-import-preview/`는 `file`, `lecture`, 선택한 경우
   `worksheet_name`을 받는다. Tools가 원본을 판독하고 학원과 활성 교직원 자격을 다시 확인한다.
   학생·수강·수납·알림에는 쓰지 않는다. 작업 조회의 `course_preview`에는 엑셀 행 번호와
   신규, 기존, 이미 수강 중, 제외 사유, 첫 안내 대상 학생 수와 자동 수납 항목 수가 있다.
   학생 우선 학원 여부는 검토와 결과의 `student_first`로 확인한다. 신규 중 보호자 번호가 있는
   행 수(`parent_account_row_count`)만 학부모 초기 설정에 포함한다. 번호가 없는 행에는 학부모
   계정을 만들지 않으며 학생 우선 학원에서는 별도 학부모 안내를 자동 발송하지 않는다.
2. 이름과 학부모 번호 또는 학생 본인 번호가 일치하는 후보를 같은 학원에서 찾는다.
   학생번호를 명시하면 기존 계정과도 일치해야 한다. 상충하는 정보, 복수 후보, 삭제·비활성
   학생과 퇴원·대기 수강은 자동 복원하지 않는다. 동일 행은 첫 행만 처리한다. 학생 번호가
   없는 형제자매는 이름과 보호자 번호로 구분한다. 가입·수동 생성·일괄 등록은 같은 식별값을
   정해진 순서로 잠가 동시 제출을 직렬화한다.
3. `POST /api/v1/students/course-import-confirm/`은 같은 원본과 강의·시트, `preview_job_id`,
   학생·학부모별 `student_notice`와 `parent_notice`(auto 또는 skip), 신규 학생의 초기 비밀번호
   설정을 받는다. 최초 확정은 검토 후 30분 이내다. 같은 학원·요청자·검토 ID에 하나의 확정
   작업만 연결한다. 접수가 유실되면 검토 작업의 `confirmed_job_id`로 원래 작업을 조회한다.
   이미 접수된 작업의 비밀번호를 바꾸거나 역할별 안내 선택을 덮어쓰지 않는다.
4. 두 작업 모두 `GET /api/v1/students/excel_job_status/{job_id}/`에서 확인한다.
   신규 강의 엑셀의 검토·결과와 임시 자격 정보는 제출한 교직원만 조회한다. 학생·수강·공통
   작업 및 진행률 조회는 같은 학원의 다른 교직원에게도 404를 반환한다. 종전 명부 전용
   일괄 등록의 조회 정책은 유지한다.
   각 업로드의 임시 파일은 해당 작업이 정리한다. 확정 시 파일·학원·요청자·강의·시트와
   대상 학생, 첫 안내 여부, 활성 자동 수강료 항목을 재검사한다. 검토 결과가 바뀌면 변경
   없이 중단한다. 파일을 다시 선택해 새로 검토한다.
5. 성공한 신규 계정과 기존 활성 학생의 새 수강, 자동 수납 항목, 역할별 안내 결정과 작업
   결과를 한 트랜잭션으로 저장한다. 검토 때 제외한 행과 신규 생성 실패 행은 행별로 표시한다.
   기존 계정 정보·기존 수강·차시·출결은 보존한다. 결과의 `course_registration.enrolled_count`는
   이번에 추가한 수강 수, `already_count`는 이미 수강 중인 수다. 제외 행을 수정해 재검토해도
   앞서 성공한 수강을 중복 추가하지 않는다. 첫 안내는 검토 ID로 연결된 수강 접수증을 사용한다.
   한 건도 예약 처리기가 이어받는다. skip으로 확정한 최초 안내는 이후 수강에서 자동 재발송하지 않는다.

검증은 `tests/test_course_import.py`와 격리 개발의 `verify_excel_roster`에서 수행한다.
일반 가입·학생 명부의 삭제 이력 복구와 기존 학생 전용 엑셀의 기본 1차시 동작은 유지한다.

## 수강 등록과 계정 안내

위 연락처 예외를 제외한 일반 규칙은 다음과 같다.

강의 수강을 확정하는 교직원은 학생·학부모별로 첫 수강 자동, 이번에 발송, 이번에는 미발송을 선택한다.
기본 자동은 계정 안내 대기가 있는 신규 학생의 첫 일반 강의 활성 수강에만 적용한다.
공개 영상 진도를 위한 숨김 시스템 수강은 최초 안내 대기를 유지한다. 이후 일반 강의를
처음 등록하면 학생·학부모에게 선택한 발송 방식을 각각 적용한다. 같은 번호가 두 역할에
등록돼 있으면 기본 자동은 학생 정보도 담긴 학부모 안내 한 건을 예약한다. 명시 발송은 추가 수강과
이미 수강 중인 학생에게도 새로운 안내를 요청할 수 있다. 학생 번호가 없는 경우 학생 전용 발송은
수신번호 없음으로 표시한다. 등록과 발송 직전 모두 공통 연락처 규칙을 적용한다. 식별자 전용
학생, 미입력 대체 번호, 형식이 잘못된 번호는 해당 역할의 수신 대상에서 제외한다. 학부모는
현재 연결된 계정의 번호도 일치해야 한다. 최초 안내의 미발송 선택은 이후 다른 강의 등록으로 되살아나지 않는다.

교직원용 `POST /api/v1/enrollments/register-with-notices/`는 수강 등록·수납 연계와 역할별 결정을
한 트랜잭션으로 저장한다. 수신 대상은 해당 학원의 활성 교직원(owner/admin/teacher/staff)이 선택한다.
조교가 선택해도 다른 교직원의 접수 내역과 구분한다. [알림톡 권한](../ssot/messaging-policy.md)
요청 UUID는 학원·요청자에 귀속된다. 같은 요청을 다시 전송해도 안내와 수강은 한 번만 생성되며,
이미 사용한 UUID의 조건을 바꾸면 409다. 기존 `bulk_create/` 호출자는 기존 자동 규칙을 사용한다.

`GET /api/v1/enrollments/registration-notices/`는 강의와 로그인한 요청자 범위에서 UUID로 지정한
등록 결과 또는 최근 결과를 반환한다. 선택한 학생과 역할별 수신번호 지문을 저장하며 비밀번호나
전화번호를 접수증에 저장하지 않는다. 학생 한 명은 등록 커밋 직후 발송 처리를 시작하고, 일괄 등록과
중단된 처리는 분당 예약 처리기가 같은 저장 행에서 이어간다. 계정·수강·연락처를 다시 확인하고 승인
템플릿 outbox를 만든다. 사전 접수의 일시적 오류는 최대 세 번 시도하고 종결 실패는 운영 명령
오류와 수강 결과에 표시한다. 새 발송 작업은 등록 수신자 행을 참조한다. 메시징 워커가 공급사를
호출하기 직전에도 해당 학원·학생·역할·연결 계정·현재 번호·활성 수강을 대조한다. 대기 중
정보가 바뀌거나 삭제되면 해당 건은 실패로 종료한다. 교직원은 현재 정보를 확인한 후 새로운
발송을 선택할 수 있다. 공급사 호출 이후의 재시도·미확정 처리는 기존 알림톡 정책을 따른다.

결과는 해당 요청의 outbox와 워커 기록을 기준으로 대기·처리·공급사 접수·실패·미확정을 구분한다.
공급사가 전부 거절하면 조회 ID의 유무와 관계없이 실패로 저장한다. 일부 접수나 통신 시간 초과는
미확정으로 남기며 자동 재발송하지 않는다. 명시적으로 접수된 건은 ID가 없어도 접수 상태를 보존한다.
조회 근거가 없는 과거 성공 기록은 미확정으로 유지한다. 공급사 재조회는 현재 수신 건의 메시지 ID
또는 그룹 ID를 사용한다. 혼합 그룹은 같은 수신번호에 해당하는 단일 결과를 확인한 경우에만 확정한다.
발송 이력의 최종 확인은 `POST /api/v1/enrollments/verify-registration-notice/`에서 학원·요청자·강의·
등록 UUID·발송 이력 ID를 대조한 후 그 한 건의 공급사 결과를 조회한다. 최종 성공/실패는 해당
등록에 저장되어 새로고침 후에도 보이며, 카카오 결과 4000만 전달 성공으로 표시한다.
상세 권한과 채널은 [알림톡 정책](../ssot/messaging-policy.md)을 따른다. 등록 재시도·명시
중복·미발송·연락처 변경·다른 요청자/학원·결과 재조회는 `test_registration_notices.py`에서 검증한다.

**Status:** Active
**Last checked:** 2026-09-20 KST
**Truth basis:** code inspection of `apps/domains/students/`, `apps/domains/enrollment/`, staff attendance projections, `apps/core/views/account_recovery.py`, `apps/core/services/password.py`, `apps/domains/results/services/submission_scope_guard.py`, `apps/domains/results/services/student_result_service.py`, and frontend shared student contracts.

This document is the integration SSOT for the student domain. More specific
documents still own their detailed contracts:

- creation and import: `student-creation.md`
- staff support preview and activity evidence: `student-support-audit.md`
- deletion/restore/permanent delete: `student-lifecycle.md`
- login ID and password recovery: `account-recovery.md`
- parent account graph: `parent-account.md`
- OMR scoring: `omr.md`
- messaging and Alimtalk: `messaging-alimtalk.md`

## 0. Product Rule

Student is the product spine. A feature that displays, grades, notifies,
assigns, books, or reports learning content must treat the student account
graph and tenant-scoped enrollment graph as first-class constraints.

Broad promotion or expansion launch must not proceed on a "screen loads" signal
alone. The release gate must prove the chain from student identity to the
consumer role that sees the final state.

Student state is not one boolean. `deleted_at`, tenant account access,
`is_managed`, and each `Enrollment.status` are independent axes. `is_managed`
only controls staff management classification and must never be described or
implemented as login suspension. Deletion/restore and enrollment state transfer
are owned by `student-lifecycle.md`.

Normal student login identifiers remain limited to 50 characters. The internal
deleted identifier and matching Inventory ownership metadata allow 75 characters
so the full original plus bigint deletion prefix remains reversible. Public
create/update validation does not inherit the wider storage limit. Expansion,
restore/reuse, immutable R2 keys, and safe image rollback are owned by
[`student-lifecycle.md`](student-lifecycle.md#2-soft-delete).

Tenant-scoped student, lecture-enrollment, and session-enrollment lists use
student name ascending with stable ID tie-breakers unless the user explicitly
chooses another supported ordering. Search, deleted-state, lecture, and session
scope are applied before this global ordering and pagination. PostgreSQL uses
the explicit `C` collation for the student-name expression so the production
database locale cannot replace Unicode codepoint 가나다 order; SQLite keeps its
equivalent native binary ordering. The shared list rules are owned by
`data-list-ordering.md`.

## 1. Canonical Student Graph

### Lecture handoff memo

`Enrollment.lecture_memo` is a shared staff handoff note for exactly one
tenant/student/lecture, for example “use video for every session of this course”.
Every session roster of that lecture reads the same enrollment field; another
lecture has a different enrollment and note. It does not change attendance or
video entitlement automatically. There is no new session-specific or personal
private memo. Existing `Student.memo` (student-wide) and `Attendance.memo`
(session attendance) retain their data and behavior; neither is copied into the
new field. Existing student/parent profile responses already expose `Student.memo`.

Active tenant memberships with role `owner`, `admin`, `staff`, or `teacher` use
the existing `TenantResolvedAndStaff` boundary. Parent/student roles cannot read
or write this lecture memo, including their own enrollment. The student/parent
profile API does not project the new field. Staff enrollment, session-enrollment,
and attendance serializers expose `lecture_memo` and `lecture_memo_updated_at`
(the enrollment's `updated_at`). The two roster serializers also expose
read-only `student_memo`, converting a null existing student memo to an empty
string without changing stored data. No per-row student fetch is needed.

`PATCH /api/v1/enrollments/{id}/lecture-memo/` accepts exactly
`{"lecture_memo": "text"}` plus required `X-Expected-Updated-At` from the last
read. Text is at most 2,000 characters, retains whitespace, and an empty string
clears it. Success returns `{id, lecture_memo, lecture_memo_updated_at}`.
The endpoint locks the tenant-scoped enrollment before checking the timestamp;
missing/malformed timestamps or invalid bodies return 400, stale writes return
409 with `code: stale_resource` and `current_updated_at`, and a foreign/missing
enrollment returns 404 for an otherwise authorized caller. On conflict, retain
the draft and reload the current memo before deliberate retry; never retry
silently with a new timestamp. Frontend interactions are owned by the frontend
attendance module documentation.

Only this endpoint writes the field. Generic enrollment updates cannot write
memo fields or save a stale memo incidentally; memo updates do not run fee,
account-notification, or enrollment-status side effects. The migration adds an
empty column with a persistent database default so old runtime inserts remain
compatible during rolling deployment. Old runtimes do not know or overwrite the
new column. There is no data-copy migration or new identity graph.

Inactivation/reactivation and student soft-delete/restore preserve the memo.
An explicit hard deletion of its enrollment/student/lecture removes it with that
enrollment; a fresh enrollment after hard deletion starts empty. Automated
disposable-enrollment correction refuses a nonempty memo as authored data.
Tests: `apps/domains/enrollment/tests/test_lecture_memo.py` covers distinct admin
and staff actors, role/tenant denial, profile non-disclosure, shared session
projections, other-lecture isolation, old notes, clear/reload, stale-write
protection, lifecycle preservation, cleanup protection, and old-runtime inserts.

The durable student graph is:

```text
Tenant
  -> User
  -> Student
  -> TenantMembership(role="student")
  -> Parent link, when parent_phone is present
```

Canonical creator:

- `apps/domains/students/services/creation.py::create_student_account()`

Owned by the creator:

- ensure or link the parent account;
- create the student user;
- create the student row;
- create or reactivate student tenant membership;
- return the parent password phrase for notices.

Not owned by the creator:

- duplicate/deleted-student decisions;
- serializer/API response shape;
- Excel/R2/AI worker dispatch;
- Alimtalk dispatch;
- registration status transition.

## 2. Identity Invariants

Canonical identity helper:

- `apps/domains/students/services/identity.py`

Required invariants:

- `tenant` must be resolved by the caller. No tenant fallback.
- active student means `Student.deleted_at IS NULL`.
- `Student.user` is required.
- `Student.ps_number` is tenant-unique and is the student login display ID.
- When a student phone is supplied, it is the requested login ID and any collision
  fails explicitly. A generated ID is used only when both the explicit ID and
  student phone are absent; a collision never silently changes the saved ID.
- A student login display ID must also be unique across every active login
  identity in the tenant, including parent accounts. If a no-phone student's
  requested ID equals the parent phone, creation and profile changes reject the
  collision instead of silently assigning another ID. A generated student ID is
  used only when the caller leaves the ID empty. This prevents a shared
  initial password from matching both the student and parent account and
  making login ambiguous.
- `Student.ps_number` and the inventory copies that scope student files use the
  same 50-character storage boundary; a valid student identity must not fail
  when it is mirrored into inventory metadata.
- internal username mirrors `ps_number` through `user_internal_username(tenant, ps_number)`.
- Persisting a `ps_number` change locks the account and student rows and updates
  the internal username, inventory copies, and student row in one transaction.
  A save whose `update_fields` excludes `ps_number` must not mutate either
  identity mirror. The persisted `Student.user_id` selects the account lock
  before the student row lock; an in-memory attempt to relink the account or
  tenant fails closed. Username collisions roll back every identity copy.
- The standard policy requires a parent phone on creation, import and signup.
  The JSW contact exception above requires the student phone unless the student has no device.
- phone fields are normalized to numeric `010XXXXXXXX` 11-digit strings.
- Public JWT login NFKC-normalizes and trims the submitted identifier. It removes
  spaces, hyphens, dots, and parentheses only when the compact value is exactly an
  `010` 11-digit mobile identifier; punctuation in custom IDs remains significant.
- an exact student-phone/parent-phone match means the student has no phone. The
  Excel parser, JSON import, signup approval, single create, and profile write
  store that value only as `parent_phone`; `Student.phone` and `User.phone` are
  empty and `uses_identifier=True`. The parent account remains the sole owner
  of the shared recipient number.
- `User.phone` mirrors `Student.phone`; profile changes update or clear both so
  account and notification paths cannot retain a stale student recipient.
- malformed student phone is rejected. Do not silently convert it to identifier mode.
- if student phone exists, `omr_code` is the last 8 digits of student phone.
- if student phone is absent, `omr_code` is the last 8 digits of parent phone.
- no fake student phone is created only to satisfy downstream code.
- Account notices and recovery ignore a legacy student phone on identifier-only records. An eligible registered guardian phone remains available for flows that permit it. Messaging verifies roster destinations again before external delivery (see [messaging policy](../ssot/messaging-policy.md)).
- `uses_identifier=True` means the student has no student phone and is identified by the account/OMR identifier flow.
- when staff first records a distinct real student phone for an identifier-mode
  account, the same transaction updates `Student.phone`, `User.phone`,
  `omr_code`, `uses_identifier`, `Student.ps_number`, and the internal username.
  A phone-owned login ID also follows a later phone change; an explicitly
  custom login ID remains unchanged. Passwords are never reset by this update,
  and the existing SYSTEM_AUTO account notice reports 실제 로그인 가능한 비밀번호.

Current canonical entry points:

| Flow | Canonical path |
|---|---|
| admin single create | `StudentCreateSerializer` -> `create_student_account()` |
| JSON bulk create | `import_students_from_rows()` |
| Excel/worker import | `ExcelParsingService` -> `import_students_from_rows()` |
| reviewed course roster | `run_course_import()` → 신규 행만 `import_students_from_rows()` → `record_registration()` |
| existing-only lecture/session Excel | `lecture_enroll_from_excel_rows()` |
| signup approval | `approve_registration_request()` -> reuse exact active identity or `create_student_account(password_hash=...)` |
| admin/student profile write | `update_student_profile()`; student self-service cannot change `parent_phone`/Parent linkage |
| deleted conflict restore/delete | `restore_student()` / `permanently_delete_students()` through import conflict resolver |

New-student JSON/Excel import resolves each row inside the requested tenant in
this order:

1. A non-empty normalized student phone that matches exactly one active
   `Student` resolves that existing student.
2. Otherwise, an exact name plus normalized parent phone that matches exactly
   one active `Student` resolves that existing student. The name is opaque:
   suffixes and markers such as `김지우a`, `김지우b`, `김지우1`, `김지우2`,
   or parentheses are ordinary name text and are neither stripped nor folded.
3. The existing deleted-student name-plus-parent restore policy applies only
   to a unique deleted candidate. A deleted phone collision that is not that
   restore candidate remains an explicit conflict.
4. Only when those same-tenant candidates are absent is a new account graph
   created.

Multiple candidates at any lookup boundary fail the row closed instead of
choosing the first record. No cross-tenant fallback exists. Resolving an active
duplicate never rewrites the existing student's name, phone, parent phone,
login ID, password, token version, or pending account notice. Siblings and twins
may share a parent phone. A blank parent phone never counts as a match.
The worker result must expose every source row as created, duplicate, restored,
or failed so a partial result cannot look like silent omission.
`created` remains the backward-compatible count, while `created_rows`,
`duplicates`, `restored`, and `failed` carry the Excel row and opaque student
name for the staff result dialog. Created/duplicate/restored rows may also carry
the same-tenant student ID for internal navigation, but the browser's persisted
result projection omits IDs, phones, and credentials. Known validation failures
include an allowlisted `reason_code` and user-safe message. Unexpected exceptions
are logged with their internal detail but return only the generic
`processing_error` reason; raw exception text must never enter the job result.

Student list search keeps its queryset tenant-scoped before applying filters.
A complete `010` mobile number in the general search or explicit student/parent
phone filter is compared exactly after removing presentation separators from
both the query and stored fields. Thus hyphenated and digit-only forms are
equivalent without introducing a normalized substring or cross-tenant fallback.
Non-phone general search continues to use the existing name, PS/OMR, school,
and major text fields.

Legacy active rows whose student phone exactly equals the parent phone are
audited and repaired with the dry-run-first command below. Execution requires
the complete current candidate ID set and a tenant/count confirmation, fails
closed for pending account notices or active account outboxes, and changes no
login ID, password, parent account, enrollment, or notification:

```powershell
python manage.py repair_shared_student_parent_phones --tenant <tenant-code>
python manage.py repair_shared_student_parent_phones --tenant <tenant-code> --student-ids <id,id> --execute --confirm <tenant-code>:<count>
```

Student and enrollment Excel uploads accept only the `.xlsx` extension. The
API validates a non-empty bounded upload, a supported browser MIME (including
Windows Hancom HCell's `application/haansoftxlsx`, empty MIME, and generic
`application/octet-stream`), the ZIP signature, `[Content_Types].xml`, and
`xl/workbook.xml` before R2 upload. MIME is client metadata and never replaces
the file-content checks. A renamed file, unrelated MIME, disguised ZIP, or
corrupt workbook fails closed, and the worker parser remains the final workbook
and row-validation boundary.

For both roster actions, a missing display name on an Excel cell style is
recoverable independently of the editor, template, sheet name or tenant. The
Tools worker retries opening the validated upload once with temporary style
names. It preserves number formats, original sheet data, the user's sheet
selection and all merged-contact, account and row checks. No resave is needed.
For an earlier failed job, check its final status before uploading the original
again. This change neither replays jobs nor modifies existing accounts.

Excel contacts and JSON student/enrollment imports use the same conservative
`apps/shared/utils/excel_phone.py` normalization. Fullwidth ASCII digits and
punctuation, presentation dashes, numeric cells missing the leading zero, and
one explicit relation prefix or suffix (`부`, `모`, `아버지`, `어머니`, `아빠`,
`엄마`, `부친`, `모친`, `부모`, `학부모`, `보호자`, `학생`, `본인`,
`father`, `mother`, `parent`, `guardian`) are accepted. Parentheses/brackets
and a colon following a prefix are supported. `010-0000-0000(부)` therefore
becomes `01000000000`. Arbitrary text, two contacts in one cell, malformed
groups, decimal/scientific text, and additional digits fail the row; the parser
never guesses a recipient. Existing eight-digit student identifiers retain
their parser-only legacy behavior. Names and manually authored records are
not rewritten by normalization or duplicate detection.

The worker independently validates the 10 MiB compressed/100 MiB expanded,
2,000-member OOXML archive, rejects duplicate/encrypted entries and document
type declarations, and closes all streams. Student files permit 50 sheets,
10,000 physical rows and 256 columns per selected sheet, with headers in the
first 100 rows. Selection samples at most 150 rows per sheet (100 header rows
plus 50 data rows), then reads only
the selected sheet. Untrusted worksheet dimensions neither hide actual rows
nor allocate an artificial full worksheet. Oversized input fails before any
registration. Per-row student errors preserve source row numbers for corrected
retry; ambiguous worksheet selection still requires an explicit active sheet.

Existing-student lecture enrollment also reports `enrolled_rows`,
`excluded_rows`, `excluded_count`, and `total` alongside the previous counts.
Every source row in a successful batch is accounted for as enrolled or excluded
(`invalid_row`, `not_found`, `ambiguous`, `duplicate_in_file`). `enrolled_count`
includes already-enrolled students, so replay does not imply new accounts.
Mixed valid/invalid workbooks enroll the matched valid rows and merge parser
errors into the same excluded-row ledger before atomic job completion.
An entirely unmatched batch still fails without creating an empty session.
The browser retains only its tenant-scoped safe result projection, never
phones, account passwords, or raw workbooks. See [Excel operations](../operations/excel-operations.md)
for scope, recovery, and verification; frontend interactions remain owned by
the frontend documentation.

Student app profile photos use only the tenant-scoped R2 key returned by
`profile_photo_key(tenant_id, student_id, unique_id, ext)` as the readable
production state. An R2 upload or DB key-save failure returns retryable 503 and
must not fall back to a local `ImageField` that production cannot serve. After
the new key is saved, the exact replaced R2 object is deleted best-effort; a DB
save failure cleans the newly uploaded key best-effort and preserves the old DB
key. Invalid content type, image magic bytes, or files larger than 10 MiB are
rejected before upload.

The admin student list and detail responses sign each present profile photo once per serialized
student through `profile_photo_url`; the final representation reuses that field.
Missing photos still return `null`. Pagination, tenant scope, tags, enrollments,
account state and clinic highlights are unchanged. The list regression checks a
mixed page with and without photos and verifies one signing operation per photo.
Detail regression also covers a missing photo and signing failure, preserving the
existing `null` response without a second signing attempt.

## 2.1 Tenant Custom Student Fields

Teacher-specific profile columns are a tenant-scoped extension of the canonical
`Student` row, not a second student identity or profile table.

- `StudentCustomFieldDefinition` owns each tenant's label, stable generated key,
  value type, Excel aliases/options, order, and active state.
- `Student.custom_fields` stores values by the stable definition key. Display
  label changes therefore do not migrate or orphan student values.
- definitions and values are always resolved through `request.tenant`; a key
  from another tenant or an unknown/inactive key is rejected on write.
- supported value types are `text`, `number`, `date`, and `select`.
- deactivation is non-destructive. It hides the field from active forms and
  tables but never removes definitions or existing student values. Reactivation
  exposes the preserved values again.
- profile updates merge submitted active custom values into the existing JSON
  object. Core fields and inactive custom values are preserved.
- canonical core Excel headers keep precedence. Unknown Excel headers are
  preserved by `ExcelParsingService` and the student import service maps them
  only when they match an active definition label or alias.
- renaming a definition retains its previous label as an Excel alias.
- frontend table visibility remains a per-browser teacher preference; it does
  not change tenant data or the shared definition.

Changing this boundary requires tenant-isolation, rename/alias, deactivate/
reactivate, single-create/update, and Excel round-trip tests. Do not introduce
per-teacher physical database columns or repurpose core student columns.

## 3. Signup, ID Recovery, Password Recovery

Public signup and staff single creation share the approval transaction locks
in PostgreSQL. Only requests for the same academy and overlapping student
identities wait for one another. The staff path checks active and deleted
records after locking, including when the server will generate the login ID.
An existing student or a deleted record keeps its staff-only 409 resolution flow.

Public `POST /students/registration_requests/` rechecks after locking. An active
match returns 409 `already_registered`. A pending match on login ID, distinct
student phone, or exact name and parent phone returns 409 `registration_pending`.
Sharing a parent alone does not identify siblings. Neither response includes
a record ID, name or phone, and neither sends a message. Only a fresh application
returns 201 pending or 200 after automatic approval. Rejection permits reapplication.
Existing pending rows are preserved. A staff-resolvable conflict such as a deleted
student stays pending. A server failure during automatic approval rolls back
the new request so the applicant can retry. Public creation always redacts
staff-only conflicts, even with a signed-in user. Invalid approval input rolls
back. If a blank login would reuse a number already taken as an ID, the
applicant can correct the ID without first cancelling a pending request.
The same student and guardian number is a guardian-only contact. A distinct
student number cannot claim a guardian number in a pending or active record.

The [signup dialog](../../../frontend/docs/ACCOUNT-CREDENTIAL-FLOWS.md) may
explicitly request account recovery with the applicant's own name and phone.
A generic receipt does not confirm delivery. Verify concurrent POSTs in
`test_registration_submission_concurrency_pg.py`, retries and tenant scope in
`test_registration_password_safety.py`, and recipients in
`test_password_reset_safety.py`. Compare public and staff-only conflict
responses in `test_registration_approval_identity.py`.

Detailed SSOT: `account-recovery.md` and `student-creation.md`.

Current rules:

- signup create requires write-only `initial_password` and
  `password_confirmation`. The serializer compares the exact untrimmed values
  before any request, Student, User, or membership write. A mismatch is a
  field-keyed 400 and creates nothing. Confirmation is not a model field and
  neither its plaintext nor a second hash is persisted or logged.
- a matching signup request stores the Django password hash and a tenant-bound
  encrypted password for the approved account notice; `initial_password_plain`
  remains empty. Approval/rejection clears the request ciphertext.
- signup approval keeps the exact chosen student password and stages that actual
  login value. A new parent independently uses the tenant parent rule. Legacy
  hash-only requests use a valid 30-day pending credential for the notice.
- signup approval status transition and student creation are atomic in
  `approve_registration_request()`.
- PostgreSQL approval acquires deterministic transaction locks for the
  same-tenant student phone, exact name+parent phone, and requested login ID
  before candidate lookup or account creation. Distinct pending request rows
  for one identity therefore cannot create parallel Student/Parent/User graphs.
- signup approval re-resolves the request against the current tenant before
  creating anything. One exact active student graph is reused in place: the
  request is linked and approved without changing the existing Student,
  Parent, User, membership, `ps_number`, password, `token_version`, or pending
  account-notice state. Active reuse sends no new account notice, so its internal approval result
  leaves the unused notice password fields empty.
- multiple active matches or a mismatched tenant/phone/account graph fails
  closed with 409. A deleted match is never restored automatically: the staff
  approval response returns only same-tenant candidates whose exact recovery
  identity matches, and staff must select one candidate through
  `POST /students/registration_requests/{id}/resolve_deleted/`.
- explicit deleted recovery locks Parent, related Users in ID order, Student,
  then memberships, rechecks the selected same-tenant deleted graph, and
  restores that exact Student/User. It applies the confirmed signup login ID
  and the already stored signup password hash, invalidates old tokens, and
  reactivates the existing student membership. An active collision, foreign
  tenant or membership, changed candidate, missing graph edge, or processed
  request returns 409 with no recovery write. Repeating a successful request
  also returns 409 and does not reapply password, token, profile, or history
  changes.
- recovery never clears or repoints an earlier registration audit link.
  `StudentRegistrationRequest.student` is a nullable non-unique ForeignKey with
  plural reverse relation `Student.registration_requests`; the expand-only
  migration preserves every existing link and permits the new recovery request
  to reference the same Student. Enrollment rows and links remain unchanged;
  their statuses are restored only by the canonical student lifecycle from the
  deletion snapshot. Original `ACTIVE`/`PENDING`/`INACTIVE` states return when
  the lecture still accepts restoration, ended or inactive lectures stay
  `INACTIVE`, and the internal marker is consumed and cleared. This recovery
  endpoint does not enqueue an account notice or message.
- active reuse also requires active Student and Parent
  login users with canonical internal usernames and phone mirrors plus active
  same-tenant `student` and `parent` memberships. A reused Student must already
  have a linked Parent User; only the new-student path may let the existing
  parent ensure contract repair a Parent whose `user_id` is empty. A phone match
  in another tenant is never reused or treated as a same-tenant identity.
- `godmin` and `tchul` do not use student self-registration. Public create and
  duplicate-check APIs and direct approval all fail closed with 403; existing
  login and account-recovery flows remain available.
- approval Alimtalk failure does not hide an already committed approval.
- public ID/password recovery uses `/api/v1/auth/account-recovery/dispatch/`.
- legacy public OTP password-find endpoints are sealed with 410 Gone.
- public password recovery creates `PendingPasswordReset` and changes the real
  password only when the temporary password is used to log in.
- unknown, ambiguous, and successful public recovery responses must be generic.
- public recovery sends only to the verified phone supplied by the user.
- staff/teacher password reset through `/students/password_reset_send/` is a
  privileged path:
  - authenticated active owner/admin/teacher/staff membership is required for
    `temp_password`; account-notice opt-out parameters are not part of the
    contract and cannot suppress SYSTEM_AUTO account notices;
  - student target may resolve by `student_ps_number` or verified student phone;
  - parent target resolves by student name + parent phone;
  - password changes immediately;
  - pending reset is cleared;
  - Alimtalk delivery failure rolls back the password and pending-reset state.
- password minimum length remains 4. Do not raise it.

Focused verification:

```powershell
python -m pytest apps/domains/students/tests/test_registration_approval_identity.py -v
python -m pytest apps/domains/students/tests/test_registration_request_history_migration.py -v
$env:DJANGO_SETTINGS_MODULE='apps.api.config.settings.test_pg'
python -m pytest apps/domains/students/tests/test_registration_approval_concurrency_pg.py -v
```
- automatic temporary password generation is 6 numeric digits for user handling,
  not a minimum-length policy change.

## 4. Alimtalk Boundaries

Detailed SSOT: `messaging-alimtalk.md`.

Student account Alimtalk is system-critical but still fail-closed:

- `send_alimtalk_via_owner()` is the canonical account-notification dispatcher.
- account triggers use exact approved owner templates.
- no SMS fallback.
- `password_reset_*` must not fall back to `registration_approved_*`.
- Outside the JSW parent-link exception above, a student/parent ID or password change sends a SYSTEM_AUTO account
  notice. ID-only changes, parent phone relinks, and first-time student phone
  registration use `registration_approved_*` with password phrase
  실제 로그인 가능한 비밀번호.
- student creation and registration approval stage, but do not send, the initial
  account notice. The first confirmed active enrollment dispatches it once.
- staged student and parent password notice values are encrypted separately and
  removed only after all expected durable outbox rows exist.
- first-enrollment notices use service-returned parent password phrases:
  - new parent account: parent initial password phrase;
  - existing parent account: 실제 로그인 가능한 비밀번호.
- account notification logs are linked back through `source_tenant_id`,
  `target_type="account"`, and stable target IDs.
- student detail UI may show account-notification status metadata, never the
  message body or temporary password.
- preexisting students have no pending notice marker, so adding another lecture
  after this behavior ships does not back-send a historical welcome message.

## 5. Student-Linked Content Rule

Any feature connected to learning content must resolve student scope through the
tenant and the appropriate roster object. Direct student lookup is not enough
when the feature is tied to a class/session/exam/homework/clinic context.

Required chain:

```text
Tenant
  -> active Student
  -> active Enrollment
  -> SessionEnrollment / ExamEnrollment / HomeworkEnrollment / Clinic participant
  -> Submission / Result / Achievement / Notification / Student app projection
```

Canonical active-enrollment selector for student-facing projections:

- `apps/domains/enrollment/selectors.py::active_enrollments_for_student()`
- `apps/domains/enrollment/selectors.py::active_enrollments_for_students()`
- `apps/domains/enrollment/selectors.py::active_enrollment_ids_for_student()`

Student-facing exam lists/detail/submission, exam result detail, grades summary,
homework summary, video visibility/progress, dashboard scope, clinic remediation,
wrong-note/PDF, exam-attempt history, attendance summaries, schedule mutations,
and future linked-content reads must use this selector or a narrower selector
with the same tenant + active student + active enrollment constraints.
Public video's synthetic system lecture is the only intentional exception; it
must call the same selector with `include_system=True` and keep the exception
local to public-video accounting.

Rules:

- no cross-tenant fallback;
- no deleted-student fallback;
- no inactive enrollment fallback for scored/submitted content;
- when `student_id` and `enrollment_id` are both present, cross-check both;
- when only `student_id` is present and a roster context exists, resolve the
  active enrollment with explicit ordering or fail with a user-visible error;
- OMR candidate matching is same-tenant, active roster only;
- ambiguous OMR/phone/name matches must go to manual review, not silent choice;
- student-facing projections must be verified from the student role after admin
  or teacher writes the state.

### Home schedule projection

`GET /api/v1/student/sessions/me/` without `scope` retains the complete visible
history array used by the schedule screen. Optional `?scope=home` returns
`{items: [...], has_any_sessions: boolean}` for Home: the inclusive 28 Korean
calendar dates from today minus 27 days, plus **all** future dates. Older and
undated rows are omitted from `items`; the boolean still describes whether the
unchanged complete visible schedule has any rows. An older-only or undated-only
account therefore does not become a first-use empty state. Unknown scope is400.

Both modes use the same tenant, active enrollment/session roster, explicit parent
`X-Student-Id`, configured personal schedule assignment, course dates and hidden
IDs/cutoff. A configured schedule's date takes precedence over the lecture's
legacy date. Clinic dates use the saved booking range, including a start after
midnight on the following day; existing pending/booked/attended labels are kept.
No access, booking, progress or user-authored schedule is changed by this read.

Home filters old rows in SQL and keeps the roster IDs as a scoped subquery. If
the returned slice is nonempty, the boolean needs no additional query. Only an
empty slice checks the full visible lecture/clinic scopes with bounded `EXISTS`
queries; it never loads the history solely to compute the boolean. There is no
cross-request cache or new schema/migration. The server derives the rolling
date boundary for each request; no caller-supplied date or limit changes access.

Clients must keep this projection's cache key separate from the full schedule
list and retain `has_any_sessions` for Home's learning-history empty state.
Older clients keep requesting the unchanged array. Failure/retry and selected
child invalidation follow the existing frontend
[student/parent contract](https://github.com/guswls3028-art/academy-frontend/blob/main/docs/STUDENT-PARENT-APP-CONTRACT.md).
Tests: `test_home_schedule_projection.py` covers both real JWT roles, 28-day
boundaries/rollover, all future dates, assigned/undated/hidden/older-only rows,
overnight clinic bookings, parent selection and foreign/inconsistent rosters,
plus deterministic history-size/JSON-byte/query comparisons. These are local
synthetic API measurements, not a production latency claim.

## 6. Connected Domains

| Domain | Student contract |
|---|---|
| OMR automatic grading | candidate set is same-tenant active roster; identifier is phone/parent-phone last 8 digits; unmatched/ambiguous scans remain reviewable facts |
| Results/exam scores | submission, exam, enrollment, and tenant must match before score/result writes |
| Clinic | clinic target and remediation state must resolve through enrollment/session context; `/clinic/idcard/` returns every unresolved target across active enrollments in newest-first order, with the actual source title, nullable dedicated scope, session label, and a separate tenant-local reservation/passcard projection |
| Homework | assignment/submission rows must carry tenant-scoped enrollment identity |
| Attendance | attendance status that affects secession/enrollment must call the lifecycle path, not mutate student rows directly |
| Video/progress | student visibility and progress must use tenant-scoped enrollment/session access |
| QnA/community/counseling | student author/target must be tenant-scoped and not inferred from display name |
| Messaging | recipients come from the verified student/parent phone in the resolved student graph |

Clinic source projection never guesses from an uploaded filename or copies a free-form
description into scope. `source_title` is the tenant-scoped Exam/Homework title, and
`source_scope` stays `null` until that source domain owns a dedicated unit/range value;
clients render the missing scope explicitly instead of hiding the rest of the target.
The passcard keeps the unresolved `ClinicLink` verdict in `current_result` and returns
the same selected-student projection for a student and their authorized parent.
`GET /clinic/idcard/` uses the shared student-app request resolver: a student always
reads their own active profile; a parent must explicitly select an active linked
child with `X-Student-Id`. Switching children recomputes targets, bookings and the
verdict from that child's enrollments. Missing/invalid selection, another parent's
child, another tenant, deleted students, and non-student/non-parent callers fail
with `403`; an unresolved identity must never become an empty `SUCCESS` passcard.
The existing client error/retry state handles rejection, and selecting an authorized
child restores the ordinary passcard journey. No student, grade, enrollment or
clinic records are migrated or changed by this read-side correction. Regression
coverage in `StudentClinicPermissionAPITest` verifies repeated GETs, child switching,
two unresolved homework targets, booking confirmation, resolution and isolation.
The student and selected parent see sessions from enrollments in active courses.
Closing a course removes its sessions from the passcard list and count on the next
GET. Reopening the course restores those sessions with their saved assessment state.
The course list follows the same active enrollment selector as the booking calendar.
An identified student with no active enrollment in an active course receives `403`, with
`code=clinic_no_active_enrollment`, instead of an empty passing/departure credential.
This includes an account with no enrollment history and one whose enrollments are
all inactive, even when a preserved clinic booking exists. Older clients enter
their existing error state; the updated frontend explains the empty enrollment
state and offers a fresh check. Selecting an enrolled child or restoring the
ordinary enrollment restores the existing verdict on the next GET. The read does
not alter enrollments, grades, targets or reservations. Regression coverage checks
both roles, repeated reads, child selection and recovery with unresolved evidence
preserved; active students keep the existing PASS/FAIL/booking contract.
The response also returns
the separate `passcard_state` (`PASSED`, `CLINIC_REQUIRED`, or
`BOOKING_CONFIRMED`). A `booked` reservation yields `BOOKING_CONFIRMED` until
the end of the student's reserved time range or, for a fixed slot, the end of the
session. At the exact closing time, even on the same day, the next fresh passcard
and staff highlight exclude that reservation. The same cutoff removes expired
`pending` requests. Sessionless requests have no recorded end time and remain
eligible through the requested local date, including legacy rows without a start time. Checking the time does
not change a reservation, its attendance history or any `ClinicLink`. After check-in, `attended`
keeps that state across local-date changes until `completed_at` is recorded, but only
for assessments on or before the clinic's scheduled date. Every confirming or visible
booking must be on or after the latest live unresolved assessment session date across
the student's active enrollments. A session without a date uses the tenant-local date
of its `ClinicLink.created_at`; an undated source must not permit unlimited reuse of
old attendance. Same-date clinics remain supported because the assessment schedule
owns a date, not an exam-end timestamp. An older attended clinic (including one with
checkout recorded but no completion) cannot confirm a newer assessment. The API
selects the next qualifying booking instead; no attendance, booking, score, or
`ClinicLink` history is rewritten by this read projection. A future booking scheduled
before a future assessment is also insufficient. Resolved, removed, or completed
sources do not move the cutoff. Completion
ends the booking state immediately: if any link is still unresolved, the student
returns to `CLINIC_REQUIRED` until the next confirmed booking; if every link has been
resolved, the state is `PASSED`. `cancelled`, `rejected`, and `no_show` never confirm
the booking state. `pending` remains visible as `승인 대기` but stays
`CLINIC_REQUIRED`. `valid_bookings` is sorted by effective date, start time, status
priority, and participant id. For an unresolved student, `current_booking` is the first
confirmed or in-progress item when one exists; otherwise it is the first visible
pending item. The projection includes only status and schedule fields, not student or
parent PII. Manual clinic PDFs remain independently authored content and do not
inherit this projection.

`name_highlight_clinic_target` is the administrative projection of the same
student-level state, not an independent attendance flag. It is `true` only while
the student's passcard is `CLINIC_REQUIRED`. A confirmed booking within its time limit or an
incomplete `attended` clinic that meets the same assessment-date cutoff changes the
passcard to `BOOKING_CONFIRMED` and removes
the yellow name highlight from every unresolved enrollment for that student.
`pending` does not remove it. When clinic work receives `completed_at`, unresolved
links make both the passcard and yellow highlight return immediately; resolving all
links makes the passcard `PASSED` and keeps the highlight off. All projections use
tenant-scoped student and enrollment relationships and fail closed on missing data.
Staff see the same field when listing attendance, opening a single row, saving an
edit or adding students to a session roster. Lists and roster responses resolve
the distinct enrollments together. Reloading reads the current clinic state.

Regression entry: `apps.domains.clinic.tests.StudentClinicPermissionAPITest` exercises
old attendance, a future booking before the assessment, same-day positive booking,
reload consistency, and a later requirement in another active lecture. Both idcard
and `compute_clinic_highlight_map` must agree while source and attendance rows remain
unchanged.

### Staff student-support session and ended-lecture boundary

The staff support-preview and student activity contract is owned by
`student-support-audit.md`. Support tokens revalidate the operator's active
staff access on every request and never create a student login event. Exact
homework, video, and result opens are stored in the same `OpsAuditLog` activity
stream as screen-level evidence; records begin at feature release and are not
inferred retroactively.

An ended lecture (`Lecture.is_active=False`) is not current learning access even
when its `Enrollment.status` remains `ACTIVE`. Student session, exam, homework
submission target, video list, playback, and progress paths must require an
active lecture. Historical grades and video progress use the separate readonly
history selector and may include ended lectures; they must not return a playable
session or media URL.

### Parent-selected learning submissions

A parent may submit an online exam or homework media only for the active linked
student named by `X-Student-Id`. The server never guesses a child when that header
is absent and never falls back after an invalid, unlinked, deleted, or cross-tenant
student ID. Enrollment, active lecture, and exact exam/homework assignment checks
still run before any submission row or object-store write.

The resulting `Submission.user` is the selected student's User so grades, pending
work, teacher review, and reload projections remain identical to a student-authored
submission. When the authenticated actor is the parent, the submission metadata
records `submitted_by_user_id`.

The same exact selected-child rule applies to community question/counsel writes,
student inventory and reported-score evidence, and video progress. These writes
persist to the selected child's ordinary rows so the parent, student, and staff
reload projections agree. Reported scores preserve the parent as `submitted_by`;
community posts preserve `author_role=parent`. A parent video progress POST no
longer returns an unsaved echo. Missing, stale, sibling-selected, unlinked, deleted,
or cross-tenant child context fails before mutation. Profile, account identity,
password, and administrator-only settings remain outside delegated learning access.

## 7. Minimum Change Gate

When a change touches any of these surfaces, run the smallest focused set that
proves the touched path, then broaden when the behavior crosses domains.

Always for student identity/account changes:

```powershell
cd C:\academy\backend
python -m pytest apps\domains\students\tests\test_student_identity_convergence.py apps\domains\students\tests\test_registration_password_safety.py apps\domains\students\tests\test_password_reset_safety.py apps\domains\students\tests\test_account_recovery.py -v --tb=short -x
python manage.py check --settings apps.api.config.settings.test
python manage.py makemigrations --check --dry-run --settings apps.api.config.settings.test
```

Add for OMR/results/submission changes:

```powershell
cd C:\academy\backend
python -m pytest apps\domains\student_app\tests\test_grades_summary_homework.py apps\domains\results\tests\test_submission_scope_guard.py apps\support\omr\tests\test_candidate_matching.py -v --tb=short -x
```

Add for student video/progress access changes:

```powershell
cd C:\academy\backend
python -m pytest tests\test_student_video_progress_enrollment_resolution.py -v --tb=short -x
python -m pytest tests\test_video_access_security.py -v --tb=short -x
python -m pytest apps\domains\students\tests\test_student_support.py -v --tb=short -x
```

### Student video playback controls

Tenant-resolved staff can change the default `allow_skip`, `max_speed`, and
`show_watermark` values through the ordinary video detail PATCH. An actual
default-policy change locks the video row and increments `Video.policy_version`
exactly once; title/order-only or no-op PATCH requests do not increment it. This
lets the student's periodic access check reject a stale playback grant while
avoiding needless interruption when the effective defaults did not change.

For one session, staff can update skip and/or speed defaults for selected videos
with `POST /api/v1/media/videos/bulk-policy/`. The JSON body contains the exact
positive `session_id`, one to 500 unique positive `video_ids`, and at least one
of `allow_skip` or `max_speed`. The action first locks the tenant-owned session
and all active requested video rows in deterministic order. Every ID must be an
active video in that exact tenant and session; a missing, deleted, duplicate,
cross-session, or cross-tenant ID rejects the whole request with no writes.
Only rows whose saved value changes are written, and each changed row increments
`policy_version` once. Student-level `VideoAccess` overrides continue to take
precedence over these video defaults.

`FREE_REVIEW` and `PROCTORED_CLASS` decide whether monitored playback sessions
and event writes are required. They do not erase the teacher's saved video
controls. In every non-blocked mode, `Video.allow_skip=True` (or a student-level
`allow_skip_override=True`) keeps free seeking even when an `ONLINE` attendance
still requires monitored playback. `FREE_REVIEW` also always permits free
seeking because the student is not completing a monitored substitute-attendance
watch. In review mode, `Video.max_speed` and `Video.show_watermark` remain the
effective playback-rate and watermark policy.

For a first `PROCTORED_CLASS` watch with skipping disabled, arbitrary forward
seeking is blocked, but the student may move forward through the server-approved
`budgeted_forward` control in fixed 10-second steps. The per-video allowance is
the smaller of 20% of the encoded duration and 30 minutes.
`VideoProgress.forward_skip_seconds_used` is the
server-owned cumulative counter, so refreshes, devices, tabs, and new playback
sessions do not reset it. `POST
/api/v1/student/video/videos/{video_id}/forward-skip/` locks the selected
enrollment before granting at most one step; the final grant may be shorter than
10 seconds and concurrent requests cannot exceed the allowance. Approved jumps
advance the ordinary playback position and therefore count as permitted course
progress. Backward 10-second movement remains available. Arbitrary progress-bar
forward movement and direct unapproved seeks still fail closed and enter the
proctored event stream.

The budget is unavailable when the duration is missing, and an explicit
`VideoAccess.block_seek` still blocks all seeking. Parents may watch through the
existing selected-child contract but cannot consume the student's persisted
skip allowance. Once completed `VideoProgress` or
`VideoAccess.proctored_completed_at` changes the video to `FREE_REVIEW`, free
seeking is restored; ordinary offline/review students receive the same free
seeking without needing a prior per-video completion row. No review-mode rule
overrides an explicit `block_seek=True`.
Completion also releases an explicit `PROCTORED_CLASS`/legacy `once` override:
the student's ordinary progress save is sufficient, and the completion marker
works without a progress row. `BLOCKED`, inactive enrollment authorization and
exact session membership checks still precede this completion rule.

An already admitted monitored playback session may finish across that completion
transition. With unchanged `policy_version`, current exact ACTIVE enrollment
access and completed progress or a completion marker, its existing
`PROCTORED_CLASS` token remains valid for refresh, heartbeat, renewal and final
event delivery. Renewal retains the signed mode, session identity and event
protocol; new playback bootstrap returns `FREE_REVIEW` without a monitored
session. Late events use the current effective policy, so free review seeking
does not become a violation, and protocol2 final receipts remain atomic and
idempotent. This exception never revives an expired/revoked session or survives
withdrawal, `BLOCKED`, a policy-version change or an unrelated access-mode change.
The player can therefore adopt review controls without interrupting playback.
The student player must consume the nested `policy` returned by
`POST /api/v1/student/video/videos/{video_id}/playback/`; the flat video fields
are display metadata, not a second policy source.

The cross-repository rollout is backend-first: the backend adds the explicit
POST bootstrap and makes a GET without `access_check=true` fail closed with
HTTP 405. The frontend then switches to POST against that sealed contract.
There is no compatibility fallback from POST to the legacy mutating GET;
read-only access checks remain GET throughout the rollout.

Tenant-wide public-library videos intentionally have no enrollment-specific
`access_mode`. Their effective playback policy is therefore resolved as
`FREE_REVIEW`; the response keeps the public video's flat `access_mode=null`
compatibility field while the nested policy remains complete and executable,
including free seeking without a per-enrollment skip budget.

For active enrollments, lightweight read-only
`GET .../playback/?access_check=true` uses the same effective
access-mode resolver as playback issuance. Explicit offline `PROCTORED_CLASS`
and online `FREE_REVIEW` overrides therefore return the exact mode and
monitoring flag that playback enforces, while `BLOCKED` remains a 403.

### Exact video access after enrollment deactivation

An inactive enrollment does not inherit video access from a fee, invoice,
payment, attendance row, or legacy `VideoAccess` override. When an operator has
separate authorization to preserve one already-earned video, the only exception
is an explicit `InactiveVideoEntitlement` for the same tenant, student,
enrollment, and video. The entitlement records its access mode, source and
source reference, nonblank reason, actor reference, grant time, optional expiry,
and revoke actor/reason/time. Revoked grants remain as history; a partial unique
constraint permits only one current grant for the exact enrollment and video.

The exception is valid only while the student, user, and student membership are
active; the enrollment is `INACTIVE`; the lecture remains active; the video is
`READY`; and the enrollment still has an exact `SessionEnrollment` for the
video's session. Tenant, student, enrollment, lecture, session, and video must
all agree. Expired or revoked grants fail closed. An explicit `BLOCKED` video
access row wins over the entitlement. Legacy `VideoAccess` rows never make an
inactive enrollment eligible on their own.
Soft-deleted videos (`deleted_at` set) are ineligible even when their retained
foreign-key row or R2 object still exists: student home/session surfaces omit
the video and thumbnail, playback/write resolution fails closed, and staff
history reports the entitlement as `INELIGIBLE`.

The target must be Academy-hosted revocable media. YouTube embeds cannot be
bounded or revoked by the Academy CDN contract, so staff grant returns HTTP 400
with `code=video_source_unsupported`, and a legacy/direct YouTube entitlement
row still fails closed at runtime.

Student video home and session-video responses expose only the exact entitled
session and video. They do not reopen future sessions, exams, homework,
attendance, fees, social actions, or the rest of the lecture. Playback,
required progress and forward-skip writes, and lightweight
`?access_check=true` revalidation use the same access context. Likes and
comments remain active-enrollment-only and return 403 for an inactive
enrollment even when that exact video is entitled. The access check returns
only `ok`, effective `access_mode`,
`monitoring_enabled`, and `policy_version`; it does not create playback
sessions, activity records, or view counts. A full `POST .../playback/`
bootstrap rechecks the
lecture, enrollment, video, and effective mode under row locks before recording
activity or view count. Every mode receives a bounded current-access token;
only `PROCTORED_CLASS` creates a monitored playback session. For ordinary
active playback, the current-access token and monitored session lease remain
bounded to `VIDEO_PLAYBACK_TTL_SECONDS`; the signed HLS URL is separately
bounded to the encoded video duration plus that grace period. Heartbeat extends
the monitored lease, while token renewal rotates the short current-access
credential. Keeping the media URL, token, and session lease separate prevents
the player source from being replaced every 10 minutes while preserving
revocation checks and 30-second access revalidation.

Before a current-access token expires, the client renews it through
`POST /api/v1/media/playback/renew/`. Renewal revalidates the exact current
tenant, user, student, enrollment or direct entitlement, lecture, session,
video, access mode, and policy version. It returns a new token and expiry while
preserving the existing monitored `VideoPlaybackSession`; it does not create a
new playback session or increment view/activity counters. Ordinary active
enrollment media keeps its existing duration-bounded HLS URL. Direct and
inactive-entitlement media receive a newly signed URL bounded by the renewed
short expiry. A revoked, expired, cross-scope, ended-lecture, changed-policy, or
inactive monitored session fails closed instead of being recreated by refresh.

For inactive entitlements only, the playback token, HLS URL, and thumbnail URL
expire at the earliest of the current access TTL (600 seconds by default) and
`expires_at`; configuration drift above 600 seconds is clamped back to 600 for
this inactive-only path. The locked playback grant is authoritative: HLS and
thumbnail signatures are rebuilt after that grant using its exact expiry. A
single absolute expiry from the locked clock is reused for the monitored session,
playback token, response, HLS URL, and thumbnail URL. A scheduler delay or a
concurrent replacement with a shorter entitlement cannot extend any one of
those artifacts. CDN workers
validate only the URL expiry and HMAC; they have no entitlement callback.
Therefore revoke immediately blocks new access checks, playback grants, and
token validation, while an already issued CDN URL can remain usable until its
bounded expiry (at most the access TTL). This contract does not claim immediate
revocation of an already issued CDN signature. For active, system/public, and
other ordinary playback, the HLS signature lasts at most the encoded video
duration plus `VIDEO_PLAYBACK_TTL_SECONDS`; the playback token remains
short-lived and renewable. Legacy READY rows without duration retain the
historical 24-hour media ceiling. This bounds already-issued ordinary media
after a lecture close without extending the monitored session lease or token
lifetime.
Signed URL query parameters and playback tokens are bearer credentials and are
never logged; playback logs retain only video id, safe status/path metadata,
and expiry timestamps.

Inactive-entitlement progress and forward-skip writes lock the exact lecture,
session, enrollment, video policy version, and entitlement in the same order,
then revalidate immediately before mutation. If revoke or another policy change
commits after the request's initial access check, the stale write returns 403
and creates or updates no progress or skip-budget row. Ordinary active
enrollment write behavior remains unchanged.

Staff manage this exception through tenant-resolved video administration:

- `GET /api/v1/media/inactive-video-entitlements/` lists auditable grants and
  accepts exact `student_id`, `enrollment_id`, and `video_id` filters;
- `POST /api/v1/media/inactive-video-entitlements/` grants or idempotently
  refreshes one exact current entitlement;
- `POST /api/v1/media/inactive-video-entitlements/{id}/revoke/` revokes it
  idempotently.

Grant and revoke lock the scoped rows and validate the current graph again
inside the transaction. They do not increment the video-wide
`Video.policy_version`: exact entitlement row state and expiry are revalidated
directly, so unrelated ACTIVE students' existing tokens and monitored sessions
remain valid.
An operator may stage a grant while the exact enrollment is still `ACTIVE` so a
withdrawal transition can be completed without an access gap; the staged row is
reported as `STAGED` and has no effect on ordinary active-enrollment policy. It
becomes eligible only after that same enrollment is `INACTIVE` and every other
inactive-entitlement guard passes.
The list reports `INELIGIBLE` instead of `ACTIVE` if the enrollment is inactive
but a current account, lecture, video, session-scope, tenant, or blocking guard
no longer passes.
They do not alter student, enrollment, attendance, session-enrollment, fee,
invoice, payment, exam, or homework state and do not enqueue notifications.
`STAFF_AUTHORIZATION` is an explicit manual source; it must not be presented as
proof that an invoice or payment exists. Both a database CHECK constraint and
runtime scope validation reject every other stored source, so a direct import
cannot turn a payment-derived or unknown value into learning access.

If playback policy cannot be resolved for the selected active enrollment or
the exact inactive entitlement, the request fails closed rather than choosing
another enrollment or tenant.

An `ACTIVE` enrollment alone does not keep a paid lecture open after the
lecture is ended. When a regular `Lecture.is_active` becomes false, student and
parent operational reads remove its sessions, current exams, video library,
playback and progress writes immediately. The tenant-wide `is_system` public
library remains available. Published exam and homework history stays readable
from the grades contract so ending a lecture revokes learning access without
erasing the student's record.

Regular lecture deactivation locks the lecture row and changes its state in the
same transaction that marks every ACTIVE monitored playback session for that
lecture `REVOKED`. A concurrent playback grant uses the same lecture-first lock,
so it either commits before close and is revoked by that close transaction, or
observes the committed close and issues no token/session. Refresh and heartbeat
reject existing regular-lecture tokens after close. Legacy protocol1 disposal may still
flush final Redis violation/total counters, but its ACTIVE-only status update
cannot downgrade a server `REVOKED` row to `ENDED`. System-library lectures are
excluded from this close-time revocation compatibility path.

### Receipt-aware playback audit and finalization (protocol2)

The normal student/selected-child parent `POST .../playback/` bootstrap, and
`POST /api/v1/media/playback/start/`, accept optional `event_protocol_version: 2`.
Omission remains protocol1. The grant response, signed playback token, and
monitored `VideoPlaybackSession.event_protocol_version` agree; renewal preserves
the protocol and session identity. FREE_REVIEW/direct access stays protocol1
without a monitored session. The existing GET access check remains read-only;
GET without `access_check=true` is still not a playback bootstrap.

Protocol1 retains its existing events/end and Redis write-behind semantics.
Existing sessions and historical counters are not upgraded, rewritten or merged.
Migration0023 adds a persistent database default1, not only a Python default:
old API processes inserting without the column continue to create protocol1.
A database CHECK allows only1/2. The new receipt table inherits exact tenant,
student, enrollment and video scope through its playback-session FK.

Protocol2 clients use distinct URLs so an old API cannot ignore the final event
payload and return a misleading200:

- `POST /api/v1/media/playback/v2/events/`: `{token, batch: {batch_id, events}}`.
- `POST /api/v1/media/playback/v2/end/`: `{token, batches: [...]}`; `batches` is
  required, with an explicit empty list when every prior event is acknowledged.

Each batch has a stable UUID,1-50 events and at most8KiB of normalized UTF-8 JSON.
Finalization accepts0-8 batches and at most200 events; the entire HTTP request,
including token and framing, must fit48KiB. Unknown envelope/event fields,
duplicate batch IDs, invalid JSON payloads, missing final batches and overflow
fail before mutation. A v2 session cannot use legacy events/end, and a v1
session cannot use the new URLs. This separation is intentional compatibility,
not an unavailable generally offered feature: clients select only the protocol
explicitly returned by their successful bootstrap.

`VideoPlaybackEventBatch` stores exact session+UUID uniqueness, a normalized
payload SHA256, event/violation counts and creation time. A token renewal or
server timestamp does not change the immutable batch identity. Same ID and
payload acknowledge the existing receipt without another write, including after
ENDED/REVOKED/EXPIRED; another payload under that ID conflicts. A previously
unknown batch after terminal status or expiry is rejected. All calls still
require valid signed token, authenticated user, resolved tenant and the exact
currently selected student/owned child; a duplicate is not a way to use another
tenant, child, session or payload.

The v2 service takes the existing lecture -> lesson -> enrollment -> video ->
optional inactive-entitlement scope locks before the exact playback-session
lock. It commits new receipts, audit rows, DB counters and final status in one
transaction. An admitted batch holds the session lock until its audit is durable,
so concurrent end cannot publish partial final counters. A final request carries
the same still-unacknowledged batches as in-flight ordinary requests: whichever
commits first stores the evidence, and the later request only acknowledges exact
receipts. This closes pre-admission overtaking without accepting arbitrary events
for an ended token. Current policy resolution must succeed; it cannot silently
substitute an empty policy. The existing violation threshold may make finalization
REVOKED, never falsely ENDED. Known receipts/empty disposal take only the exact
session lock and do not reopen closed access or acquire upper locks afterward.

For protocol2 the DB is also authoritative for the session lease, active state,
violation counts and revocation. Grant/heartbeat/renewal do not create or refresh
Redis session metadata, and events/end/revoke never import stale Redis counts.
Heartbeat updates only `last_seen`; only the existing permission-revalidated
renewal may extend `expires_at`. A heartbeat cannot outlive a short inactive
entitlement or shrink a newer lease when an older still-valid token arrives late.
Protocol2 generic lifecycle helpers identify the stored protocol before owner
filtering so a wrong student cannot fall through to a legacy Redis path.
Lecture-close and expiry remain status-only DB operations, preserving counters.
These changes do not alter video progress, attendance or learning-completion policy.

Successful events201/finalization200 return `protocol_version: 2`, current
`session_status`, `inserted_count` and `acknowledgements` containing each exact
`batch_id`, `event_count`, and `duplicate`. Inserted count is zero for a replay,
not the number acknowledged. Validation/scope/conflict responses are not success.
Unexpected policy/DB failures roll back the whole operation and return503 with
`detail=playback_events_unavailable` and a correlation `request_id`; server logs
retain the corresponding exception for investigation. Clients must keep immutable
pending batches until these exact acknowledgements, preserve them on retryable
failure, and show pending/retry rather than claiming a save. They must not drop
the old300-event queue prefix, clear non409 failures, or fall back to token-only
end for a protocol2 session.

The coordinated frontend HLS/YouTube controllers must drain oversized pending
queues during normal navigation and measure final request bytes, with at most
48KiB of owned simultaneous keepalive bodies per document. Auth generation,
tenant, selected-child and session isolation still apply; BFCache persisted
pagehide is not a final end. No offline credential store, unbounded unload batch,
arbitrary expired-token replay or guaranteed delivery after OS kill is provided.
Backend support alone is not proof that the currently deployed frontend uses it.
Frontend lifecycle ownership:
`academy-frontend/src/app_student/domains/video/playback/player/HEADLESS_REFACTOR.md`.

Migration0023 is explicitly classified as `contract`: the guard requires review
for its CHECK constraints and the non-null FK on the newly created receipt table.
Its compatibility is specific, not a guard exemption: existing/old-process session
inserts retain database default1, only1/2 are allowed, the receipt table starts
empty, and forward/reverse DDL remains atomic with bounded lock/statement timeouts.
PR validation uses `--allow-contract-review`; an ordinary automatic main push must
still refuse this migration. After rechecking these old/new API and database
conditions on the exact release main SHA, the release owner must use the official
`workflow_dispatch` with `allow_contract_migrations=true`, retaining all normal
development/preproduction/rolling health and continuity gates. Follow
[deployment modes](../operations/deployment-modes.md); metadata alone is not
permission to execute or proof of safe current runtime conditions.

Activation is reader-first: migrate and finish every serving BE instance before
deploying a client that opts into2. There is no global activation flag. An old
bootstrap response keeps that session on1; an accidentally old server receiving
a v2 URL returns an error, not a silent legacy success. Once2 sessions are issued,
BE rollback must retain v2 support until those sessions and renewable clients
drain, or use a compatible roll-forward. FE rollback alone does not stop already
open tabs; never force-reload them or assume a fixed TTL drains renewal.

Focused verification: `tests/test_video_final_event_atomicity_pg.py` uses actual
PostgreSQL connections and real DRF endpoints for both arrival orders, end lock
waiting, concurrent duplicates, rollback/retry, scope/parent isolation, terminal
state and DB-default compatibility. Redis-boundary mocks prove no-call/legacy
routing, not a live Redis deployment. Preserve existing
`tests/test_video_access_security.py`, inactive/direct-entitlement regressions,
and full official PostgreSQL CI. Completion additionally requires the coordinated
FE to perform actual fullscreen -> event acknowledgement -> finalization ->
DB/readback through reload/navigation on desktop and390px in isolated development,
followed by exact synthetic-data cleanup; APIRequestFactory is not HTTP-login E2E.

Add for frontend account/student UI changes:

```powershell
cd C:\academy\frontend
pnpm typecheck
pnpm guard:legacy-api
pnpm build
pnpm exec playwright test e2e\auth\account-recovery-modal.spec.ts --reporter=list
```

Current real-use work is tracked in [hardening-plan.md](../refactor/hardening-plan.md)
and follows the [release contract](../operations/change-risk-and-release-bundle.md).
`../refactor/student-domain-launch-readiness.md` is the historical 2026-06-07 decision.

## Staff student-detail question history (2026-10-09)

`GET /api/v1/community/posts/` accepts optional `author_student` as a positive
student ID. When present, it intersects the existing tenant, publication,
student/selected-parent-child visibility with `created_by_id` and the author's
tenant. Missing/foreign authors return an empty authorized result; empty,
malformed, non-positive and out-of-range filter values return 400 instead of
silently broadening the list. The student-detail UI combines this with
`post_type=qna`, so notices, counsel and other students' questions do not appear
as this student's questions. Counts and every page use the same filter, with
stable newest-first created-at/ID ordering. Calls without the filter retain
their existing behavior; no data is moved or rewritten and no migration is needed.

The frontend interaction owner is `academy-frontend/docs/ADMIN-STUDENT-DETAIL.md`.
Verification: `apps/domains/community/tests/test_student_question_history.py`
covers staff/parent/student visibility, malformed/foreign authors, inconsistent
cross-tenant references and the 50-row page boundary. Existing community
visibility tests remain required; frontend isolated real-use additionally proves
staff detail attribution after a parent creates a question for a selected child.

## 8. Do Not

- do not add a second student identity helper in serializers/views/frontend only;
- do not store plaintext signup or temporary passwords;
- do not reset a public user's actual password before delivery/activation;
- do not use a stored different phone when the public user proved another phone;
- do not send account notices through SMS fallback;
- do not expose account existence in public recovery responses;
- do not let OMR, clinic, homework, results, or QnA choose a student by name alone;
- do not treat admin-side success as complete until the student/parent-facing
  projection is checked when that projection exists.

### Initial account password policy and notices (2026-10-01)

Staff explicitly choose student and parent methods in the final confirmation.
Legacy callers may use a supplied password or an explicitly saved role policy;
unset policies and unavailable phone suffixes fail without an implicit substitute.
Signup preserves the applicant-selected student password. A new Parent receives
the explicitly chosen method independently. The canonical policy is
[account-initial-password-policy.md](../ssot/account-initial-password-policy.md). Values in credential notices are verified against the active
hash or a valid pending login credential, including before first enrollment.
Legacy unknown hashes receive a reusable 30-day additional login credential;
existing passwords remain active until the delivered credential is used. No
placeholder prose is a password. The credential encryption, staff-only policy
API, failure/retry, parent sharing and verification contract is owned by
[parent-account.md](parent-account.md#초기-비밀번호-설정과-실제-로그인-안내-2026-10-01).
Existing rows/hashes are preserved by additive migrations; old API instances
can consume the new pending credentials during a compatible rolling release.

### Home grade rows projection

`GET /api/v1/student/grades/?scope=rows` returns only `exams` and `homeworks`,
with exactly the full grade board row ordering, history horizon and
`learning_todo_eligible` rules. Student and selected-parent authorization is unchanged.
The default (including unknown scope values) remains the full grade board.
Home avoids board-only session totals, progression, lecture options and report layout;
the internal analytics projection retains its existing independent behavior.
Failures use the same endpoint permission/retry contract; no cross-request cache is added.
Regression coverage compares both roles against full rows and guards analytics parity.

The Home rows projection also preserves explicitly shared `practice_inspection`,
including real `0/15` values and inspection-only visibility for absent assignments.
It uses the same live-assignment and selected-child checks as the full board;
the independent analytics projection does not acquire this board publication data.

## 학생 기기 알림

학생은 홈의 **물어보기 → 미제출 알림**에서 브라우저나 홈 화면 앱별로 알림을 켜고 끈다.
선생님은 각 항목의 **학생 앱 알림 예약**에서 한국 시각으로 다음 알림 하나를 정한다.
학생 기기 푸시는 학부모 알림톡, 문자, 과금과 별개이다.
[학생과 교직원 화면 계약](https://github.com/guswls3028-art/academy-frontend/blob/main/docs/STUDENT-PARENT-APP-CONTRACT.md)을 함께 본다.

- 미제출 알림은 학생 전용이다. 정성원영어에서는 연결된 자녀가 있는 학부모가
  `?chat=1`로 [본인의 개인 대화 알림](community.md)만 별도로 신청할 수 있다.
- 학생 본인만 미제출 알림용 `/api/v1/student/push/`의 공개키 조회와 기기 상태 확인·등록·해제를 사용한다.
  대리보기는 제외한다. 상태 확인만으로 구독하지 않는다. 기기 주소를 학원·계정·학생에 묶고
  다른 계정의 주소를 재배정하지 않는다. 수신 해제 시 기기 주소와 암호화 키를 삭제한다.
- 학원 내 원장·관리자·강사·직원은 `/api/v1/teacher-app/push/` 아래 다음 경로에서 GET으로
  최신 예약을 확인하고 PUT으로 조회한 번호·상태와 새 시각을 보낸다. 취소는 시각을 비워 보낸다.
  동시 편집 충돌 시 최신 상태를 다시 읽는다. 동일 시각 재시도는 중복 발송하지 않는다.
  각 예약은 학원, 종류와 서버가 검증한 대상 식별자 또는 정규화한 기간으로 구분한다.

| 경로 | 발송 시 다시 확인하는 조건 |
|---|---|
| `homework/{id}/` | [해당 과제의 미제출 기준](homework-grading.md#학생-기기의-미제출-과제-알림) |
| `exam/{id}/` | 같은 운영 시험을 공유하는 모든 차시의 진행 중인 수업과 응시 대상, 출결, 응시 기간을 확인한다. 응시 기록, 성적 또는 채점 중인 답안이 있으면 제외한다. |
| `survey/{id}/` | 설문을 받은 학생 중 본인이나 연결된 학부모가 아직 응답하지 않았으며 응답 기간과 정원이 허용하는 학생만 포함한다. |
| `school-report/` | 기존 취합과 동일한 학년도·학기·회차 또는 모의고사 종류·시행 월을 쿼리로 받는다. 학원 전체에서 해당 기간 제출 요청을 받고 여전히 본인 할 일에 성적표가 남아 있는 학생만 포함한다. 화면 검색과 선택 필터는 적용되지 않는다. |

- 기존 1분 주기 `process_scheduled_notifications`가 별도 잠금으로 처리한다.
  예약 교직원의 권한과 학원, 수강생 계정, 기기 연결을 재검사한다. 처리 시점의 대상만 선별하고
  전송 직전 다시 확인한다. 삭제된 항목이나 마감된 활동에는 보내지 않는다.
  공급사 접수는 실제 수신이나 열람을 보증하지 않는다. 명시적 일시 거절은 다음 실행에서
  최대 세 번까지 시도한다. 접수 여부가 불분명하면 중복 방지를 위해 재발송하지 않는다.
  만료된 기기는 정리한다. 실패는 예약 명령과 교직원 화면에서 확인하며 새 시각을 지정할 수 있다.
- 알림은 학생·학원·활동 이름이나 점수 없이 표시한다. 열면 현재 로그인한 학생의 할 일을 다시 읽는다.
  [학생 전용 VAPID 키](../operations/ssm-json-schema.md#student-learning-notifications)는
  운영 API 보안 저장소에만 둔다. 개발 후보에서 합성 학생과 임시 키로 네 종류 모두 서명·암호화한 뒤
  HTTP 전송을 차단한다. `apps/support/teacher_app/tests/test_student_reminders.py`에서
  기기 동의, 대상별 동시 예약·변경·취소, 제출 후 제외, 권한과 재시도·실패 처리를 확인한다.

### 시험·과제 미제출 학생 선택 예약

교직원은 시험 또는 과제의 학생 앱 알림에서 미제출 명단을 확인하고 일부 학생만 골라
다음 알림을 한 번 예약할 수 있다. 기존 전체 예약은 발송 시점의 유효한 미제출자를 기준으로
한다. 선택 예약은 교사가 고른 학생 중 그때에도 미제출 상태인 학생으로 한정한다.
선택한 학생이 한 명도 남지 않으면 0건이다. 이 기능은 기존 학생 기기 알림 동의 범위에서만
동작한다. 학부모·교직원 기기나 문자·알림톡으로 대신 보내지 않는다. 영상 시청과 클리닉 예약은
이 알림의 대상에 포함하지 않는다.

1. `GET /teacher-app/push/{exam|homework}/{id}/?preview=1`은 기존 예약 상태와
   `candidates`를 준다. 항목은 `student_id`와 `student_name`이며 동명이인에게만
   `school`, `grade`가 추가된다. 구독 여부·연락처·개별 기기 정보는 제공하지 않는다.
   시험 응답의 `exam_ready`는 온라인 채점에 필요한 문항과 정답이 준비됐는지를 나타낸다.
   준비 중인 시험도 기존처럼 응시 기간 내의 알림을 미리 예약할 수 있다. 실제 발송 전까지
   준비되지 않으면 보내지 않는다.
2. 선택 변경은 같은 경로 끝에 `selection/`을 붙인 전용 PUT을 사용한다. 기존
   `expected_id`, `expected_state`, `send_at`에 `selected_student_ids`를 추가한다.
   중복 없는 1~500명의 ID 배열을 지정하고, 전체로 되돌릴 때만 명시적으로 `null`을 보낸다.
   빈 배열·잘못된 값은 400이다. 이미 제출했거나 학원·배정·출결 범위 밖인 학생이 있으면
   409로 거절하며 기존 예약을 보존한다. 명단을 다시 읽어 대상을 확인한 뒤 저장한다.
3. 일반 PUT은 기존 전체 예약과 `send_at: null` 취소에 사용한다. 이 경로로 선택 필드를
   보내면 400으로 거절한다. 선택된 상태에서 명단 없이 시각만 바꾸면 409다.
   같은 시각과 같은 명단으로 재시도하면 기존 건을 반환한다. 아직 발송을 시작하지 않은
   예약의 명단을 바꾸면 같은 시각에도 기존 예약 취소와 새 예약을 한 트랜잭션에서 처리한다.
   장치 처리에 들어간 뒤에는 변경하지 않는다.
4. `selected_count`는 선택 당시 인원이다. `selected_student_ids`는 선택된 학생의 현재
   식별자만 제공하며 처리·취소 후에는 빈 배열이다. 전체 예약은 두 값 모두 `null`이다.
   접수·실패 건수는 기기 기준이므로 학생 수와 다를 수 있다.

시험은 현재 진행 중인 강의의 실제 배정과 출결, 공유 차시별 대상, 응시 기간, 다음 일반 응시의
온라인 허용을 확인한다. 현장 전용 학생, 이미 응시·채점됐거나 채점 중인 학생에게는 보내지 않는다.
과제는 기존 미제출 판정과 차시 출결을 함께 확인한다. 예약 후의 제출·기기 해제·교직원 권한 회수도
기기별 전송 직전에 재검사한다. 일부 기기만 명시적으로 일시 거절하면 해당 기기만 다시 확인한다.

`teacher_app.0005`는 nullable 열 두 개와 임시 명단을 추가한다. 일반 예약과 동일한 활동·시각
중복 방지 제약을 사용한다. 선택 예약은 저장할 때 DB의 `running` 상태로 범위를 고정하므로
구버전 API가 임의로 전체 예약으로 바꾸거나 구버전 스케줄러가 전체 기기 목록을 생성할 수 없다.
새 API에서는 실제 기기 선점 전까지 `scheduled`로 표시한다. 전용 PUT을 모르는 구버전은 404로
거절한다. 구버전이 기기 0건으로 종료한 선택 예약은 기기 선점 시각·영수증·시도가 모두 없고
후속 예약 및 다른 진행 중인 예약이 없을 때만 새 스케줄러가 복구한다. 전송 가능성이 남아 있는
완료 건을 재발송하지 않는다. 명단은 처리 종료·취소 후 정리하며 학생 보관·영구 삭제 시에는
해당 학생만 제거한다. 학생을 복원해도 제거한 선택을 되살리지 않는다.

합성 검증은 `apps/core/services/weekly_guide_development_scenario.py`의
`check_student_reminder`에서 명단 조회, 선택 예약, 기기 접수 및 재시도, 현장 전용 전환 후
제외를 확인한다. 서명·암호화는 실제 라이브러리로 처리하고 HTTP 요청은 테스트 경계에서 차단한다.
개별 검증은 위 기기 알림 테스트와 학생 영구 삭제 회귀를 함께 사용한다.

## 학생 오답 접수·응시 설정과 삭제

보관한 학생의 제출 이력과 시험별 온라인 응시 설정은 복구를 위해 유지한다.
영구삭제에서는 선택한 학생의 `ExamOnlineAccess`와 수강별 `WrongNoteReport`만 정리한다.
강의 전체의 오답 접수 설정과 공용 시험은 유지한다. 시험·강의·과제의 학원이 다르거나
수강과 접수 강의가 다르면 삭제 전체를 취소한다. 관계 목록과 정상 삭제·타 학원 참조 시
롤백은 `test_bulk_permanent_delete_tenant_isolation.py`로 검증한다.

## 학생 알림 기기와 삭제

삭제 상태인 학생에게는 [학생 기기 알림](#학생-기기-알림)을 보내지 않는다.
영구 삭제는 선택한 학원·학생의 구독 주소와 기기 암호화 키를 학생 행보다 먼저 정리한다.
학생과 연결된 구독의 학원이 다르면 기존 일괄 영구 삭제 절차를 중단하고 전체 변경을 되돌린다.
다른 학생의 기기나 다른 학원 계정은 유지한다. 기기별 발송 결과에는 구독 주소와 키가 남지 않는다.
`test_bulk_permanent_delete_tenant_isolation.py`에서 불일치 차단과 다른 학생의 구독 보존을 확인한다.

## 수강 삭제 시 질문 맥락과 과제 파일 확인

학생 보관 시에는 질문 본문, 수강 연결과 과제 파일 확인을 보존한다. 교직원의 영구삭제
대상으로 확정된 학생은 수강을 지우기 전에 해당 질문의 수강 연결과 과제 파일 확인만
정리한다. 게시물 본문과 과제 정의는 남는다. 학원·질문 작성 학생·수강 강의·과제 차시가
서로 맞지 않으면 관계를 삭제하지 않고 전체 작업을 되돌린다. 정합성을 복구한 뒤 기존
영구삭제 절차로 재시도한다. `test_bulk_permanent_delete_tenant_isolation.py`의
비공개 수강 연결 회귀와 숨은 역참조를 포함한 모델 비교로 확인한다.

## 학생별 시험·과제 판정 보존과 영구삭제

[과제 빠른 입력의 진도 반영 대기 기록](homework-grading.md)은 해당 수강의
임시 작업이다. 학생 영구삭제가 확정되면 선택한 학생의 해당 수강 기록만 함께
정리한다. 다른 학생의 같은 차시 대기는 유지한다. 학원 또는 수강 강의와 차시의
소속이 어긋나면 전체 삭제를 취소한다. 소속 정정 후 기존 절차로 재시도한다.
검증은 `test_bulk_permanent_delete_tenant_isolation.py`의 진도 대기 사례를 따른다.

교직원이 학생을 퇴원 보관하면 시험 오답·과제 검사 판정과 사유는 유지된다.
보관 학생 영구삭제 또는 인원 확인을 거친 재원생 영구삭제에서만 선택한 학생의
수강에 연결된 판정을 수강 행보다 먼저 정리한다. 기존에는 수강을 먼저 제거해
판정이 남은 경우 외래 키 제약으로 전체 작업이 취소되었다. 학원 또는 강의·차시
소속이 다르면 409로 전체 작업을 되돌리고 관계를 복구한 뒤 같은 절차로 재시도한다.
같은 절차에서 선택한 학생의 시간표 소속, 영상 재생 이벤트 묶음, 클리닉 계획 항목,
학습 기기에 연결된 채팅 알림 등록과 대기 신호도 정리한다. 기기의 학원·사용자·
구독 주소 또는 학습 기록의 소유 관계가 맞지 않아도 삭제를 거부한다.
재배정한 OMR은 다른 학생의 제출과 현재 매칭을 유지하고 과거 매칭에서 삭제 대상
수강 연결만 해제한다. 남기는 제출의 현재 매칭이 삭제 대상을 가리키면 먼저
배정을 바로잡아야 한다. 다른 학생의 판정, 강의와 시험 원본은 삭제하지 않는다.
기존 자료의 일괄 변경은 없다. `test_bulk_permanent_delete_tenant_isolation.py`,
`test_permanent_delete_learning_records.py`와 격리 개발의 합성 학생 등록·
판정·보관·영구삭제·재조회로 확인한다.

## 자료 열람·영상 시청 요청·시험 원본 공개와 영구삭제

학생을 보관하는 동안 자료 열람 기록은 교직원 활동 목록에서 숨기며 해당 학생의
자료함·시청 요청과 시험 원본을 학생·보호자에게 제공하지 않는다. 선택한 학생을
영구삭제할 때는 공유 계정의 다른 자녀와 구별해 다음 기록을 먼저 정리한다.

- [공지와 자료](community.md)의 본문 읽음 및 첨부별 열람 기록에는 학생 본인과
  보호자가 해당 자녀를 선택해 연 기록이 포함된다. 글·첨부·보호 설정은 유지한다.
- 수강에 연결된 앱 내 영상 시청 요청을 정리한다. 공용 영상과 다른 수강의 요청은 유지한다.
- 선택한 수강의 성적을 지우기 전에 해당 성적에 연결된 시험 원본 공개 결정을 정리한다.
  공용 시험과 다른 학생의 원본 공개 결정은 유지한다. 원본 파일은 기존 제출물 정리 절차를 따른다.

학원·게시물·첨부·영상의 소유 범위나 시험 원본 공개 결정의 시험·수강이 맞지 않으면
전체 영구삭제를 되돌린다. 관계를 복구한 뒤 같은 절차를 다시 실행한다.
`test_bulk_permanent_delete_tenant_isolation.py`에서 다른 자녀·학생의 보존과
교차 학원 참조 차단을 확인하고, 숨은 역참조를 포함해 수강과 성적의 관계 목록을 비교한다.
