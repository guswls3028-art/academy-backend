# 학생별 누적 성적 콘솔

관리자와 강사가 학생별 성적 흐름을 출처와 수업 유형별로 비교하는 현재 계약이다.
프론트엔드 사용자 동선은 `frontend/docs/USER-GUIDE-ADMIN.md`의
`학생별 누적 추이 확인`을 함께 따른다.

## 사용자 흐름

1. `성적 → 성적 콘솔`에서 `학원 시험`을 선택한다.
2. 결과 범위 탭에서 `전체 결과`, `정규수업`, `보강수업` 중 하나를 선택한다.
3. 선택 범위는 요약, 학생 목록, 득점·변화 필터, 정렬, 선택 학생의 추이와 시험
   기록에 함께 적용된다. 학생 상세 안에서만 결과를 숨기는 로컬 필터가 아니다.
4. 시험 행은 `정규`, `보강`, `구분 필요` 배지로 분류 근거를 보여 준다.

## 분류 규칙

서버는 결과의 수강 등록 강의와 시험에 함께 연결된 차시를 조회한다.

- 연결된 차시 유형이 모두 `REGULAR`이면 `정규수업`이다.
- 연결된 차시 유형이 모두 `SUPPLEMENT`이면 `보강수업`이다.
- 차시가 없거나 같은 시험·강의에 두 유형이 함께 연결되면 `UNCLASSIFIED`다.
- `UNCLASSIFIED`는 `전체 결과`에만 포함한다. 정규나 보강으로 추측하지 않는다.
- 학생 상세 성적 API도 혼합 연결을 `session_type=null`로 반환한다. 같은 유형의
  여러 차시에 연결된 시험은 유형만 유지하고, 특정 차시 ID·제목·순서·날짜는
  하나를 임의 선택하지 않고 `null`로 반환한다.

현재 `Result`는 차시 외래키를 직접 갖지 않으므로 `(시험, 결과 수강 강의)`의 **현재**
연결이 분류 근거다. 연결을 옮기면 과거 점수의 표시도 달라질 수 있다. 정규와 보강에
공유한 88점 한 건은 전체 1건, 정규 0건, 보강 0건, 구분 필요 1건이다.

### 시험 공유와 응시가 확정되는 시점

시험·수강별 대표 응시는 최대 하나이고 대표 결과도 하나다. 재시험이나 대표 변경이
가능하므로 실제 실시 근거를 보존할 단위는 개별 `ExamAttempt`다. 아래는 현재 저장
경계다. 어느 경로에서도 화면을 연 사실만으로 실시 차시를 확정하지 않는다.

| 경로 | 응시와 성적이 저장되는 시점 | 현재 확인할 수 있는 범위 |
|---|---|---|
| 시험 공유 | `ExamLectureAssignmentView.post`에서 차시 연결과 응시 대상을 추가한다. 배정만으로 응시나 성적은 생기지 않는다. | 같은 시험지를 여러 차시에 배정할 수 있다. 동시에 실시했는지는 알 수 없다. |
| 일반 재시험 | `ExamAttemptService.create_for_submission`에서 응시 제한을 확인하고 새 대표를 정한다. 채점 동기화에서 완료 상태와 `Result.attempt_id`를 저장한다. | 최초 응시와 재응시는 별개다. 기존 응시로 대표를 다시 바꿀 수도 있다. |
| 클리닉 재응시 | `ClinicRemediationService.submit_exam_retake`에서 직접 점수를 저장하면 제출 없는 비대표 응시가 생긴다. 대표 점수는 그대로다. | 클리닉 사유의 차시와 재응시 차시는 다를 수 있다. 클리닉 연결도 삭제될 수 있다. |
| OMR | `grade_omr_submission_if_ready`에서 학생·답안·채점 준비를 검사한다. 수동 검토 중에는 확정하지 않는다. 채점 동기화에서 해당 제출과 호환되는 응시를 재사용하거나 생성한다. | `OmrUploadBatchItem`으로 추적할 수 있는 `batch.session_id`는 선택적 업로드 차시다. |
| 수동 채점·엑셀 | 총점 수정, `apply_manual_grading`, `apply_exam_result_import`가 기존 응시를 사용하거나 제출 ID 0인 응시를 생성한다. 비대표 최초 점수의 수정과 대표 변경은 별개다. | 편집 범위와 실시 차시를 구별한다. 미응시도 완료 행을 가질 수 있다. |
| 온라인 제출 | `create_online_exam_submission`이 접수하고 채점 후 `sync_result_from_exam_submission`이 결과를 반영한다. 중복 요청은 기존 제출을 사용한다. | `Submission.meta.student_entry_session_id`는 확인된 진입 차시다. 생략될 수 있고 성적 수강과 다를 수 있다. |

제출 화면의 `submission_exam_contexts`가 찾는 진입·업로드 근거와 성적 콘솔의
유형 분류를 구별한다. 현재 연결이나 대표 변경만으로 과거 개별 응시에 차시를 소급해
기록하지 않는다. 검증은 `apps/domains/results/tests/`의 `test_student_performance_console.py`,
`test_online_submission_idempotency.py`, `test_manual_score_assignment_guard.py`와
클리닉·OMR·엑셀의 재응시 및 미응시 회귀 테스트를 함께 사용한다.

## API 계약

`GET /api/v1/results/admin/student-performance/`

- 권한: 인증된 동일 테넌트 `teacher` 또는 `admin`
- `session_type`: `all`(기본), `REGULAR`, `SUPPLEMENT`
- 지원하지 않는 값은 `400 session_type invalid`로 실패한다.
- 정규·보강 값은 `source=academy`에서만 유효하다. 다른 출처와 조합하면 화면에
  보이지 않는 부분 필터가 생기지 않도록 `400`으로 실패한다.
- `summary.session_type_result_count`는 현재 기간·강의·학생 검색·학년 범위 안의
  `all`, `REGULAR`, `SUPPLEMENT`, `UNCLASSIFIED` 최신 결과 건수를 반환한다. 탭을
  바꿔도 세 탭의 기준 건수는 유지된다.
- 선택한 유형은 학원 시험 point를 거른 뒤 학생별 평균, 최근값, 변화, 득점 구간,
  정렬, 페이지와 전체 요약을 다시 계산한다.
- `filter_options.grades`는 현재 테넌트의 관리 학생에게 실제 존재하는 학년을
  오름차순 고유값으로 한 번씩만 반환한다.

테넌트가 없으면 `403`, 다른 테넌트 강의는 `404`이며 다른 테넌트의 학생·시험·차시·
결과는 어떤 집계에도 포함하지 않는다. `NOT_SUBMITTED`와 유효 득점률이 없는 결과는
추이와 유형별 결과 건수에서 제외한다.

## 캐시와 변경 반영

콘솔 응답은 필터 조합별로 5분 캐시한다. 학생, 수강, 정규 시험, 차시, 시험-차시 연결,
결과, 제출 성적표의 테넌트 버전이 바뀌면 새 캐시 키를 사용한다. 시험-차시 연결을
추가하거나 제거한 뒤에도 기존 유형 분류를 재사용하지 않는다.

제출 성적표 승인·반려·무효화는 학생 행을 먼저 잠그고 해당
`StudentReportedScore` 행만 잠근 뒤 처리한다. 선택적인 증빙 파일은 읽기 위해
JOIN하지만 잠금 대상에는 넣지 않는다. 따라서 PostgreSQL의 nullable outer join
잠금 제한을 피하면서도 같은 학생의 동시 검수 순서와 테넌트 격리를 유지한다.

## 검증

- `apps/domains/results/tests/test_student_performance_console.py`
  - 정규·보강 선택 시 전체 콘솔 재계산
  - 혼합 연결의 `UNCLASSIFIED` 실패 폐쇄
  - 잘못된 필터, 학년 옵션 고유성, 테넌트 격리, 캐시와 쿼리 수
- `apps/domains/results/tests/test_admin_student_grades_scope.py`
  - 학생 상세의 정규·보강 메타데이터, 혼합 연결 `null`, 같은 유형의 여러 차시
    연결에서 특정 차시를 추정하지 않는 계약
- `frontend/e2e/admin/student-score-trend.spec.ts`
  - 상단 탭 접근성, 탭별 건수, 요약·명단·상세 동시 변경, 관리자 1366/1100px
  - 390px에서는 기존 반응형 라우팅에 따라 선생 모바일 학생 상세 추이 검증

## Generic progress write boundary

강의의 진도 정책이 없으면 첫 계산에서 정책을 만든다. 관리자 화면에서 새 정책을
직접 추가할 때도 동일하게 시험과 과제의 기본 시작은 정규 1차시다. 진도 계산은
다른 시작값을 명시한 정책이나 기존 2차시 시작 정책을 덮어쓰지 않는다. 보강은
정규 차시 순서에 넣지 않는다. 이 변경으로 기존 점수·진도를 다시 계산하지 않는다.
시작값이 달라 보이면 먼저 저장된 강의별 정책을 확인한다. 일괄 보정 명령으로
기존 2차시 설정을 바꾸지 않는다. 첫 차시 시험 미응시와 기존 정책 보존은
`apps/domains/progress/tests/test_drift_and_resolution.py`에서 확인한다.

`ProgressPolicy`, `SessionProgress`, `LectureProgress`, `RiskLog`의 일반 API는
tenant 안의 현재 상태를 조회하는 용도다. 정책 적용·수업 진행·위험 판정은 각 owning
서비스가 검증한 입력으로만 기록하며 generic POST/PATCH/DELETE로 FK나 상태를 만들거나
옮기지 않는다. 따라서 member가 임의 enrollment·session·lecture ID를 보낸 쓰기는
`405`로 실패하고, `ClinicLink`의 별도 lifecycle API는 이 조회 전용 경계와 분리한다.

공유 시험에서 진척을 다시 계산할 때도 `Enrollment.lecture_id`가 강의 소유권 정본이다.
시험 결과 수강생은 같은 tenant의 실제 시험 응시 대상이어야 하며, 시험에 연결된 차시 중
그 수강생 강의와 일치하는 차시에만 `SessionProgress`가 만들어진다. `LectureProgress`의
수강 등록당 하나인 계약을 피하려고 오류를 삼키거나 강의 소유권을 바꾸지 않는다. 맞는
연결 차시가 없거나 tenant·시험 대상 경계가 맞지 않으면 다른 차시를 추정하지 않는다.
