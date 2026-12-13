# 인벤토리 파일 저장 계약

교직원 저장소와 학생 인벤토리는 `POST /api/v1/storage/inventory/upload/`로 파일을
받아 storage R2에 원본을 저장하고 `InventoryFile`에 tenant·scope·폴더·원본명·크기·
MIME·R2 key를 기록한다. 교직원은 admin/student scope를 사용할 수 있고 학생은 자신의
student scope만 사용할 수 있다. 학부모도 현재 tenant의 활성 연결 자녀를
`X-Student-Id`로 명시하면 그 자녀의 student scope에서 폴더 생성, 파일 업로드·조회·
수정·이동·삭제와 성적표 제출을 같은 API로 수행할 수 있다. 모든 경로가 헤더의 자녀와
`student_ps`를 함께 검증하며 둘이 다르거나 헤더가 누락·미소유·삭제·다른 tenant이면
R2/DB 쓰기 전에 `403`으로 실패 폐쇄한다. 교직원 조회는 같은 자녀 scope 행을 그대로
보므로 별도 학부모 전용 사본은 만들지 않는다.

학생 소프트 삭제는 파일·폴더의 `student_ps` 소유권 metadata를 해당 학생의
`_del_{id}_{original}` namespace로 함께 옮기며 R2 key와 원본 파일은 유지한다.
정상 학생 아이디는 50자이고 이 가역적인 내부 삭제 namespace는 최대 75자를
저장한다. 세 컬럼의 일관된 확장, 복원/번호 재사용, 학원 격리와 데이터 손실 없는
롤백 계약은 [학생 생명주기](student-lifecycle.md#2-soft-delete)가 소유한다.

교직원 접근은 현재 tenant의 활성 membership 역할 `owner/admin/staff/teacher`로
판정한다. 계정 전역 `is_staff/is_superuser`와 기본 tenant 일치는 역할을 대체하지
않는다. 학생·학부모 역할로 바뀐 계정에 전역 표시가 남아 있어도 교직원 저장소는
`403`이며 본인·선택 자녀 저장소는 기존대로 사용할 수 있다. 기존 파일·폴더·역할
행은 변경하지 않는다. 만료·취소·tenant 불일치 JWT는 `401 auth_required`와 Bearer
인증 헤더로 반환하여 클라이언트가 재로그인 경로로 복구할 수 있게 한다. 알려진
인증 실패만 처리하며 서비스 장애를 로그인 실패로 숨기지 않는다.
실제 JWT의 역할별 조회·수정·재조회, 타 tenant 차단과 취소된 membership 불변성은
`tests/test_storage_matchup_role_boundaries.py`에서 검증한다.

## 요청 입력과 기존 파일 보존

폴더 생성·이름 수정, 파일 표시명/설명 수정, 이동, 열람 URL 발급은 JSON 객체만
받는다. 배열·스칼라·null 본문, 문자열 필드의 배열/숫자/참거짓 값은 `400`으로
반환하며 원본·metadata를 변경하지 않는다. 선택 문자열의 null은 기존 빈값 계약을
유지한다. 폴더 생성 이름은 수정과 동일하게 최대 100자다.

본문 ID와 업로드의 folder_id는 양의 정수 또는 19자리 이내 ASCII 정수 문자열만
허용한다. DB bigint 상한, 소수·참거짓·음수·0·지수 표기를 먼저 검사하므로 다른
파일/폴더 ID로 반올림·절삭하지 않는다. 루트 폴더의 null/빈 문자열, 파일 ID의
기존 fileId 별칭은 유지한다. 존재·tenant·학생 소유권 검사는 유효한 ID에도 그대로
적용한다. 열람 URL 만료 초는 양의 정수이며 기존 기본 3600초와 최대 3600초를
유지한다. 0/음수/소수는 즉시 만료 URL이나 거짓 성공 대신 `400`으로 응답한다.

업로드는 원본명과 최종 표시 이름 각 255자, 아이콘 64자, 파일 형식 128자, 학생 번호
75자와 생성된 저장 경로 512자의 DB 한도를 원본 전송 전에 확인한다.
한글 등 멀티바이트 경로는 [R2 객체 키 한도](https://developers.cloudflare.com/r2/platform/limits/)인
UTF-8 1,024바이트도 넘을 수 없다. 중복 폴더 이름을 변경해 이동할 때는 폴더 ID를
따라 각 목적지 경로를 한 번 계산하여 하위 폴더 구조를 유지한다. 빈 폴더도 중복 이름을
변경한 결과가 DB 한도인 255자를 넘으면 이동을 중단한다. 파일 이동은
중복 이름 변경 후의 표시 이름과 저장 경로를, 폴더 이동은 내부 파일 전체의 목적지
경로를 첫 복사 전에 확인한다. 한도를 넘으면 `400 inventory_metadata_too_long`과
수정할 항목을 반환하며 원본을 전송·복사·삭제하거나 파일 정보를 변경하지 않는다.
짧은 이름이나 상위 폴더로 다시 시도할 수 있다. `test_input_contract.py`에서
경계 길이, 수정 후 업로드, 하위 파일 하나가 한도를 넘는 폴더의 전체 이동 중단을 검증한다.

학생·학부모 보관함의 원본 다운로드는 presign 본문에 `download: true`를 보낸다.
서버는 소유권 검사를 통과한 저장 metadata의 원본명과 MIME만 서명에 사용하며
클라이언트가 임의 파일명을 지정할 수 없다. `Content-Disposition: attachment`와
비 ASCII 원본명의 RFC 5987 `filename*`로 한글 파일명도 유지한다. 제어 문자·따옴표는
제거하고 역슬래시는 치환한다. 생략/false는 기존 열람 URL을 유지하며 비 boolean은
`400`이다. 기존 원본과 DB 행은 바꾸지 않는다. 격리 학생/학부모 QA는 HWP·HWPX
업로드 → 새로고침 → 원래 이름으로 다운로드 → 원본 바이트 일치와 형제 자녀 격리를
검증하고 업로드한 exact 파일만 정리한다.

클라이언트는 입력을 고친 뒤 같은 작업을 다시 요청할 수 있다. 기존 저장된 파일,
폴더, R2 key를 일괄 수정하거나 삭제하지 않는다. 검증은
`apps/domains/inventory/tests/test_input_contract.py`의 실제 JWT 요청, 잘못된 입력의
원본 보존, 정상 문자열 ID 생성/수정/재조회 및 만료 범위를 기존 인벤토리·학생
성적표·삭제 보상·권한 회귀와 함께 실행한다.

빈 폴더 또는 보호되지 않은 파일의 일반 삭제가 성공하면 응답은 본문 없는 `204 No
Content`다. `204`에 JSON `{}`나 다른 본문을 붙이지 않으며, 전송 길이는 없거나 0이어야
한다. 재귀 폴더 삭제의 정리 결과는 기존처럼 JSON 본문이 있는 `200`으로 반환한다.

## 일반 삭제의 DB·원본 정리 경계

파일 삭제와 폴더 삭제는 삭제 대상 metadata를 잠그고 tenant·scope·학생 범위를 다시
확인한다. 기본 폴더 삭제는 잠긴 트리에서 비어 있음을 확인한 경우만 허용하며,
하위 항목을 지우려면 기존 `recursive=true`가 필요하다. 다른 tenant나 학생의 행이
잘못 연결된 cascade는 `409 inventory_delete_scope_invalid`로 전체 중단한다.
검수 성적표 원본과 매치업의 수동/소유자 고정 문제 보호는 그대로 `409`이며,
파일 DELETE는 pending/verified 원본을 보호하고, void/반려 원본은 검수 상태·사유
감사행을 남기고 파일 연결만 해제한다. UI 다중 선택 삭제도 각 파일 DELETE를 호출하므로
동일한 파일 규칙을 적용한다. 재귀 폴더 cascade·기존 덮어쓰기 등 whole-tree 경로는
상태와 무관하게 모든 성적표 감사 연결을 보호한다. 원본마다 별도 UI 확인을 추가하거나
기존 다중 선택 삭제를 새 가드로 막지 않는다.

정상 삭제는 Inventory metadata/cascade와 `SubmissionStorageCleanupIntent`의 exact
storage key 기록을 **같은 DB 트랜잭션**에서 수행한다. DB 삭제나 intent 저장 또는
바깥 트랜잭션이 롤백되면 원본·감사 연결을 유지하고 공급자 DELETE는 0회다.
정리 대상은 선택한 파일·매치업 문서 원본과 연결된 매치업 문제/분리 제안 이미지,
`public_cleanup.public_image_key`, 문서의 `page_image_keys`뿐이다. 버킷 prefix를
열거하지 않는다. 기존 global key도 정확한 소유 metadata가 있으면 처리하되,
명시적인 `tenants/<다른 tenant>/` key는 거부한다. 학생 번호 변경은 metadata 소유 namespace만
옮기며 원본 key/내용은 유지한다. 일반 삭제와 학생 영구삭제는 동일 outbox 경계를 공유한다.

외부 DELETE는 바깥 commit 이후 기존 outbox processor가 수행한다. intent는
tenant·bucket·exact key로 중복을 막고, 기존 scalar/매치업 JSON 참조를 모든 tenant에서
검사한다. 살아 있는 다른 소유자가 있으면 그 객체를 보존한다. commit 뒤 새 소유자가
확인돼도 정리는 보류한다. PostgreSQL에서는 기존 key advisory lock/claim token을
재사용한다. 기존 소유자 검사·claim lease·retry 정책을 유지하며, 아직 협력 key lock을
쓰지 않는 모든 attachment writer의 동시성까지 새로 보장한다는 의미는 아니다.

commit 후 공급자 실패/정리 보류는 DB 삭제를 되돌리지 않는다. 보통의 HTTP 요청은
`502 inventory_storage_cleanup_pending`으로 **목록에서 삭제됨·원본 정리 재시도 대기**를
명시한다. 단건 파일 응답은 `deleted: true`, 폴더는 기존 `deleted` 통계 객체를 유지하고,
둘 다 `storage_cleanup: {pending, failed, cleaned}` 수치를 반환한다. 폴더의 `r2_objects`는
실제 cleaned 수이며 DB 행 삭제 수와 같다고 가정하지 않는다. 모든 원본 정리가 끝난
기존 성공 경로는 파일 `204`/폴더 `200` 그대로다. 더 바깥 atomic 안의 내부 호출에서는
callback 전 응답이 생성되므로 pending은 아직 미실행 상태이며 정리 완료 증거가 아니다.

화면은 오류 응답 뒤에도 정본 목록을 재조회하여 실제 삭제 상태를 반영해야 한다.
실패를 “원본과 목록 모두 그대로”로 설명하거나 같은 DELETE를 자동 재전송하지 않는다.
남은 intent는 기존 `process_submission_storage_cleanup --limit 100` 및 학생 purge의
동일 정리 processor로 재시도한다. 한 번에 최대 100개인 기존 callback 한도를 넘긴
폴더도 남은 intent를 보존한다. cleaned key는 다시 지우지 않으며 failed/deferred만
정리한다. 상세 계약은 [학생 핵심 계약](student-core.md)의 영구삭제 outbox와 공유한다.

일반 업로드는 PDF·Office·HWP/HWPX·텍스트·ZIP과 `image/*`, `video/*`를 허용하고 파일당 2GB,
tenant당 200GB 한도를 적용한다. 성적표 제출과 매치업 승격은 별도 제한으로
PDF/PNG/JPEG만 허용한다. 브라우저가 보내는 MIME은 서버가 다시 검사하며, 허용되지
않는 형식·용량·폴더·권한 오류는 R2 쓰기 전에 거부한다.
한글 원본은 확장자와 OLE/ZIP 시그니처를 확인하고 브라우저의 일반 바이너리·ZIP
MIME 또는 Hancom MIME을 `application/x-hwp` / `application/vnd.hancom.hwpx`로
정규화한다. 이전에는 유효한 한글 파일도 MIME 때문에 400이므로 이를 교정했다.
내용은 변환·실행하지 않고 원본 바이트를 보존하여 다운로드한다. 이 최소 컨테이너
확인은 문서 구조/본문 유효성 검사나 공개 자료실의 변환 준비를 대체하지 않는다.
학생·선택 자녀·교직원 소유권, 삭제 보상, 성적표/매치업 PDF·이미지 제한은 유지한다.

정상 순서는 R2 원본 업로드 뒤 `InventoryFile` 생성이다. 원본 업로드 뒤 DB 메타데이터
생성이 실패하면 방금 생성한 exact R2 key를 즉시 삭제하고
`500 inventory_metadata_save_failed`를 반환한다. 그 삭제까지 실패하면 임의 재시도나
성공 응답 대신 `502 inventory_storage_cleanup_failed`로 운영 확인을 요구한다. 성적표의
후속 점수 행 생성 실패도 같은 원본과 메타데이터를 보상 정리한다. 학부모가 제출한
성적표는 선택 자녀를 `student`, 인증된 학부모를 `submitted_by`로 기록하고 학생/학부모/
교직원 조회가 동일한 원본과 점수 행을 반환한다. 다른 tenant·기존
파일·사용자 작성 행은 이 보상 범위에 포함하지 않는다.

검증은 `apps/domains/inventory/tests/test_hardening.py`와
`tests/test_student_reported_scores.py`의 학생·학부모 권한, sibling/tenant·폴더 경계,
R2 업로드 성공, reload, 메타데이터 실패 exact-key 정리 회귀를 사용한다. 운영 확인은 개인 파일을 다운로드하지
않고 tenant별 행 수, MIME/상태 집계와 R2 HEAD의 존재·크기·content-type 일치만 읽는다.
삭제 회귀는 `tests/test_inventory_delete_durability.py`의 실제 outer-commit
응답, DB/intent 롤백, 연결 이미지 exact-key, global/shared/타tenant 보호, 실패 후 재시도와
목록 재조회, 기존 학생 영구삭제 outbox 회귀를 함께 실행한다. 공급자 호출은 mock으로
격리하며 SQLite 통과를 PostgreSQL 잠금 동시성이나 실제 R2/화면 검증으로 간주하지 않는다.

## 학생 번호 재사용·업로드·이동 동시성

학생 삭제 시 폴더·파일은 같은 학생의 삭제용 번호로 이동하고 복원 시 돌아온다.
학생 번호를 바꿔도 원본 R2 key를 일괄 rename하지 않는다. 같은 번호의 새 학생에게
기존 자료가 노출되지 않는다. 자세한 계정/복구 계약은
[학생 생명주기](student-lifecycle.md)를 따른다.

업로드·파일/폴더 이동은 원본 쓰기 전후에 소유자·폴더·namespace를 검증한다.
모든 metadata mutation은 tenant FK gate를 먼저 확보한 뒤 tenant와 scope별 같은
advisory lock을 사용한다. 학생 번호를 재사용한 현재 학생의 성적표 업로드와 이전
삭제 학생의 영구삭제도 이 순서를 공유하여 tenant/namespace 잠금 역전을 막는다. 일반
삭제는 이 잠금을 metadata/outbox transaction 안에서 잡고, 바깥 commit의 cleanup
결과를 읽은 뒤 응답한다. 성공 시 기존 `204`/폴더 `200`과 실제 cleaned 수를 유지하고,
공급자 실패 시 `502 inventory_storage_cleanup_pending`과 목록 재조회/재시도 경로를 유지한다.

성적표 제출은 tenant FK gate → 학생·제출자 계정 PK 오름차순 FK gate → 학생 행 →
학생 namespace → 원본 InventoryFile 행 순서로 잠근다. 실제 업로드 API도 원본
metadata를 만들기 전에 같은 계정·학생 참조를 잠가 soft delete/복원과 순서를 맞춘다.
제출 시 저장된 원본의 key·소유자와 활성 학생을 다시 확인한다. 이동/삭제가 먼저 끝나
기존 원본 객체가 낡았으면 새 성적 행을 만들지 않고 재조회 후 제출을 요구한다.
제출이 먼저 시작되면 동시 이동/덮어쓰기는 commit까지 기다린 뒤 `409`로 원본과
성적 감사 연결을 보존한다. PostgreSQL의 deferred FK 검사만으로 이 순서를 대신하지 않는다.
실제 업로드 API와 이전 학생 영구삭제를 양쪽 순서로 실행하는 PostgreSQL 회귀에서
업로드 성공, 이전 학생 삭제, 현재 학생과 저장된 점수·원본 보존을 함께 확인한다.
현재 학생 soft delete와 업로드도 양방향으로 확인한다. 업로드가 먼저 끝나면 점수와
원본을 보존한 채 학생의 삭제 namespace로 이동한다. 삭제가 먼저 끝나면 업로드는
`409`로 실패하고 성적·metadata를 만들지 않으며 방금 PUT한 exact key만 보상한다.

이전 자료가 새 학생 생성보다 먼저 존재하는 legacy namespace는 학생/학부모 접근을
`409 student_storage_namespace_conflict`로 중단하고 원본을 보존한다. 소유 확인 후
복구해야 하며 새 학생의 것으로 자동 이관하지 않는다. 활성 학생이 없는 namespace에
새 mutation을 시도하면 `409 student_storage_owner_missing`이다.

원본 PUT/copy의 결과가 불명확하거나 metadata 저장이 실패하면 이번 요청의 exact
임시 key만 보상한다. 공유 key는 보존하고 DELETE 실패·늦은 PUT 가능성은 durable
intent로 남긴다. 불확실한 쓰기는 기존 cleanup processor가 최소 5분 후 다시 확인하며,
새 owner attachment는 pending cleanup key를 재사용하지 않는다. prefix 열거·기존
파일/사용자 작성 자료 삭제는 보상 범위에 포함하지 않는다.

`tests/test_inventory_delete_durability.py`는 관리자·학생 namespace 모두에서 실제
commit 이후 성공/공급자 실패/부분 정리/재시도/reload 응답을 확인한다.
`apps/domains/inventory/tests/test_student_upload_lifecycle_concurrency_pg.py`는
학생 삭제·번호 변경과 진행 중 업로드/이동/metadata 변경의 경계를 검증한다.
