# OMR 자동채점 시스템 — SSOT

## 개요

학원 시험의 객관식은 OMR 버블로 수집해 AI 워커로 자동 채점하고, 서술형은 같은 답안지의 넓은 작성칸에 적어 교사가 수동 채점하는 시스템.

시험의 `essay_numbering`은 교직원이 시험 운영 설정에서 변경한다. `continuous`는
객관식 1~18번 다음 서술형 19~20번, `separate`는 서술형 칸을 1~2번으로
인쇄한다. 독립 OMR 생성기는 요청의 같은 옵션을 사용한다. HTML 미리보기와 PDF는
동일한 표시 번호를 쓰며, 시험 연결 OMR은 저장된 시험 설정이 우선한다. 유효하지 않은
독립 생성 옵션은 400으로 거부하고 입력을 고쳐 다시 시도한다. 저장된 문항 번호,
객관식 인식 좌표, 답안 키, 채점·점수·기존 결과는 변경하지 않는다. 시험 복사와
템플릿 저장·가져오기는 설정을 이어받는다. 검증은 표시 번호와 원래 OMR 계약 번호를
각각 확인한다.

## SSOT 구조

| 구성요소 | SSOT 파일 | 역할 |
|----------|-----------|------|
| **시험지 계약** | `backend/academy/domain/omr/contract.py` | OMR이 읽을 객관식 경계와 표시할 서술형 경계, 문제 ID 매핑, 계약 fingerprint |
| **계약 빌더** | `backend/apps/support/omr/contract_builder.py` | `Sheet`/`ExamQuestion`/`AnswerKey`에서 `OMRSheetContract` 생성 |
| **답안지 렌더링** | `backend/apps/domains/assets/omr/renderer/pdf_renderer.py` | 인쇄/PDF용 OMR 답안지. 표시용 영역은 채점 계약과 분리 |
| **좌표 메타** | `backend/apps/domains/assets/omr/services/meta_generator.py` | mm 단위 버블/ROI 좌표 (AI 워커용) |
| **답안 검출** | `backend/academy/adapters/ai/omr/engine.py` | 스캔 이미지에서 마킹 감지 |
| **식별자 검출** | `backend/academy/adapters/ai/omr/identifier.py` | 전화번호 뒤 8자리 감지 |
| **결과 반영** | `backend/apps/domains/submissions/services/ai_omr_result_mapper.py` | 워커 결과를 답안/fact/학생매칭 상태로 반영 |
| **인식 fact** | `backend/apps/domains/submissions/models/omr_fact.py` | 인식 run, 문항별 감지값, 학생 매칭 fact 저장 |

## OMR v2 계약 구조

OMR은 더 이상 `total_questions` 하나를 여러 서비스가 각자 해석하지 않는다. 모든 런타임 경로는 먼저 `OMRSheetContract`를 만든 뒤 그 계약을 기준으로 렌더링, 워커 payload, 답안 저장, 인식 fact, 채점 준비도를 판단한다.

```mermaid
flowchart LR
    A["Sheet / ExamQuestion / AnswerKey"] --> B["OMRSheetContract"]
    B --> C["PDF renderer defaults"]
    B --> D["AI worker payload + template_meta"]
    B --> E["qnum -> ExamQuestion.id mapping"]
    D --> F["AI worker recognition"]
    F --> G["SubmissionAnswer compatibility rows"]
    F --> H["OMRRecognitionRun / OMRDetectedAnswer facts"]
    G --> I["grading readiness"]
    H --> I
    I --> J["ExamResult / Result sync"]
```

### 계약 원칙
- `total_questions`는 시험 전체 문항 수다.
- `choice_count`는 객관식 문항 수다.
- `essay_count`는 서술형 문항 수다. 필드명은 기존 API/데이터 계약 호환을 위해 유지한다.
- `ExamQuestion.question_kind`가 모든 문항에 있으면 문항 번호별 `choice`/`essay` 값이 경계보다 우선한다. 따라서 `1 객관식 / 2 서술형 / 3 객관식`처럼 섞인 순서를 그대로 보존한다.
- 인쇄 영역은 객관식 버블과 서술형 빈 작성칸을 물리적으로 나누고 각 행에 시험의 실제 문항 번호를 표시한다. AI 좌표와 자동판정은 객관식에만 존재한다. 예외로 [서술형 교사 채점란 (Beta)](#서술형-교사-채점란-beta)은 교사가 칠한 점수를 검증 후 성적에 반영한다.
- 수학 `0~999` 정답키도 종이 OMR에서는 숫자 버블을 만들거나 인식하지 않는다. 기존 답안키와 결과 데이터는 보존하고 온라인 응시 자동채점은 유지하되, 종이 OMR 서답형은 교사가 수동 채점한다.
- 이 구분은 검토 저장·재채점과 학생 결과 동기화에도 동일하게 적용한다. `OMR_SCAN`의 자동채점/답안 완결성 검사는 객관식만 대상으로 하며, 숫자 정답키가 있는 서술형 때문에 `OMR_ANSWERS_INCOMPLETE`를 발생시키거나 기존 수동 서술형 점수를 덮어쓰지 않는다. 실제 객관식 답안이 누락되면 기존 오류와 rollback을 유지한다.
- 수학 30객관식+2서술형(정답키 `0`)의 검토 저장, 수동 점수 8/9, 정답·문항 배점 변경 후 재채점 보존을 `test_mixed_omr_subjective_projection_pg.py`에서 검증한다. 온라인 숫자 단답 자동채점과 tenant/source 경계는 기존 회귀를 유지하며, 이 수정은 기존 답안/성적을 일괄 변경하거나 자동으로 재채점하지 않는다.
- `essay_count=0`인 객관식 전용 시험은 객관식 40문항 이하에서 사용자가 기본 5줄짜리 `서술형 작성 공간`을 표시하거나 숨길 수 있다. 41문항부터는 3열 객관식 레이아웃을 우선해 자동으로 숨긴다.
- 표시 선택은 요청의 `include_optional_essay_area`에만 존재하는 렌더링 옵션이다. `OMRSheetContract`, 워커 payload, 정답키, 좌표 메타, 답안 저장, 채점에는 포함하지 않는다.
- 독립 `/tools/omr`와 시험 연결 OMR은 모두 `essay_count` 호환 필드를 서술형 기입란 수로만 사용한다. 해당 영역에는 학생 답안용 숫자 버블이나 인식 좌표를 만들지 않으며 AI 자동판정 대상에 포함하지 않는다. 교사 채점란 Beta는 별도 좌표로 교사가 기록한 점수를 읽는다.
- OMR 자동인식 답안 저장은 계약에 등록된 객관식 번호만 허용한다.
- 워커가 일반 서술형 번호를 보내면 그 값은 fact로는 남기되 `SubmissionAnswer`로 저장하지 않는다.
- 워커 원본 답안 수와 계약상 `auto_detect_count`가 다르면 `ANSWER_COUNT_MISMATCH`로 수동 검토가 필요하다.
- `OMRRecognitionRun.contract_snapshot`은 인식 당시 계약의 fingerprint, 객관식/서술형 경계, `auto_detect_count`를 저장한다.

### 레거시 호환
- 모든 문항에 `question_kind`가 저장된 신규 시험은 문항별 유형을 우선한다.
- `Sheet.choice_count`/`essay_count`가 있으면 그 값을 우선한다.
- deprecated `POST /exams/{id}/generate-omr/`도 시험 소유권은
  `Exam.tenant`로 판정하므로 차시가 없는 같은 tenant 템플릿을 지원하고 다른
  tenant 시험은 노출하지 않는다.
- 레거시 생성 요청의 명시적 `mc_count=0`/`essay_count=0`은 기본값으로
  바꾸지 않는다. 숫자가 아니거나 각 최대 범위를 벗어난 값과 5지선다 외
  `n_choices`는 500이 아니라 필드별 `400` 검증 오류를 반환한다.
- 좌표 메타와 OMR 자산 목록의 쿼리도 같은 방식으로 `question_count`,
  `essay_count`, `n_choices`, `exam_id`를 검증해 잘못된 숫자는 필드별 `400`으로
  실패하고 내부 `ValueError`를 노출하지 않는다.
- 구형 sheet처럼 경계가 없으면 `AnswerKey`를 기준으로 객관식 답(`1~5`, `2,3`, `2|4`, `①` 등)과 비객관식 텍스트를 구분해 경계를 추론한다.
- 추론도 불가능하면 기존 호환을 위해 `total_questions` 전체를 객관식으로 본다.

### 검증 매트릭스
- 객관식 전용: `12/0`, `20/0`, `30/0`은 표시용 `서술형 작성 공간`을 선택할 수 있고, `60/0`은 자동으로 숨긴다. 표시 공간은 채점에 포함되지 않는다.
- 혼합형: `20/5`는 q1~q20 객관식만 자동 인식하고 q21~q25는 번호가 붙은 빈 서술형 작성칸으로 렌더링
- 임의 순서 혼합형: `1 choice / 2 essay / 3 choice`는 객관식 번호 `[1,3]`만 인식하고 서술형 번호 `[2]`는 수동 채점
- 서술형 전용: `0/20`까지 한 페이지에 생성할 수 있으며 모든 행은 버블 없는 작성칸
- 레거시 추론: `①`, `2,3`, `2|4`, 단답형 텍스트 혼합 answer key
- 워커 이상 응답: 원본 답안 수와 계약 객관식 수 불일치 시 `ANSWER_COUNT_MISMATCH`
- 워커 이상 응답: 원본 답안 수가 맞아도 중복 문항 때문에 고유 객관식 번호 수가 부족하면 `ANSWER_COUNT_MISMATCH`
- 운영 완료 판정: 배포 후 deploy verification, 운영 sheet 분포 read-only audit, Tenant 2 실제 OMR canary 재인식/재채점 또는 rollback 검증

## 레이아웃 (A4 Landscape, 297×210mm)

학원플러스의 시험 답안지와 도구에서 새로 만드는 답안지는 별도 업로드 로고가 없으면
왼쪽 상단에 파란 H+와 한글 가로 로고를 넣는다. HTML 미리보기와 PDF는
`renderer/logos/hakwonplus.png`를 함께 사용한다. 이미 저장한 PDF는 생성 당시의 내용을 보존한다.

```
┌──────────────────────────────────────────────────────────┐
│ L-mark                                           L-mark │
│                                                          │
│  ┌─Left(62mm)──┐  3mm  ┌─MC(44mm)─┐ 2.5 ┌─MC(44mm)─┐  │
│  │ [Logo]      │       │ 1  12345 │     │16  12345 │  │
│  │ 시험명      │       │ 2  12345 │     │17  12345 │  │
│  │             │       │ ...      │     │ ...      │  │
│  │─────────────│       │15  12345 │     │30  12345 │  │
│  │ 성명        │       └──────────┘     └──────────┘  │
│  │─────────────│                                       │
│  │ 전화8자리   │       ┌─서술형 답안─────────────────┐│
│  │ [XXXX-XXXX] │       │ 1  [넓은 빈 작성칸]         ││
│  │ [0-9 버블]  │       │ 2  [넓은 빈 작성칸]         ││
│  │─────────────│       │ ...                          ││
│  │ 작성안내    │       └──────────────────────────────┘│
│  └─────────────┘                                       │
│                                                          │
│ L-mark                                           L-mark │
└──────────────────────────────────────────────────────────┘
```

## 좌표 체계 (meta_generator.py)

### 페이지 상수
- 페이지: 297mm × 210mm
- 마진: 좌10, 상9, 우10, 하6 (mm)
- 좌측 패널: 62mm 폭
- 객관식 컬럼: 44mm 폭 (고정), 최대 3컬럼
- 컬럼 간격: 2.5mm

### 버블
- 쌀톨형 세로 타원: 3.6mm × 5.2mm
- 선택지: "1"~"5" (숫자)
- 식별번호: "0"~"9" (세로 10행 × 가로 8열)

### 인쇄 설정

교직원의 시험·도구 미리보기와 PDF는 같은 선택 입력 `print_options`를 검증한다. 생략하면
기존 출력과 같다. `symbols`는 digits, latin, korean, ox 중 하나다. 선지는 왼쪽부터
1~5이고 O와 X는 1과 2다. O X에서도 다섯 칸의 좌표를 유지하고 나머지 세 칸은 인쇄하지
않는다. 시험용 O X는 학원 내 원본 시험지, 객관식과 서술형 번호, 전 객관식 정답의 호환성을
다시 검사한다. 400이면 정답을 확인하거나 숫자로 되돌린다. 시험의 기존 정답을 변경하지 않는다.

`identifier`(auto, student, parent, code)는 8자리 작성 안내만 고른다. 동일 시험 후보와
형제자매 중복 검토 규칙은 유지한다. `ink`는 학원 기본 또는 사전 정의한 네 색, `note`는
허용 문자 14자까지다. 독립 출력만 `start`로 표시 번호를 1~999 안에서 옮길 수 있고,
별도 서술형 표시는 1부터다. 실제 문항 번호와 인식 좌표는 유지한다. 설정은 요청마다 보내며
별도로 저장하지 않는다. `tests/omr/test_print_options.py`에서 HTML과 PDF를 생성하고
네 가지 색과 기호별 41문항, 공란과 식별번호를 실제 판독 엔진으로 확인한다.

### 식별자 (전화번호 뒤 8자리)
- 4자리 - 4자리 구조
- 기입칸 8개 + 아래 0~9 버블 그리드
- 학생 본인 휴대폰 번호 우선, 없으면 부모님 번호

## 채점 대상 SSOT

- 시험에 `ExamEnrollment`가 하나라도 있으면 그 명시 명단이 OMR·수동 채점 대상의
  정본이다. 비대상 학생은 같은 차시에 있어도 후보·성적·미응시·클리닉 판정에
  포함하지 않는다.
- 명시 대상자가 전혀 없는 기존 시험만 연결 차시의 `SessionEnrollment` roster를
  호환 대상으로 사용한다. 최초 OMR 매칭/수동 입력 시 해당 시험의 `Exam` 행을
  잠근 뒤 유효한 전체 명단을 한 번에 `ExamEnrollment`로 고정한다. 첫 학생만
  추가해 다음 학생을 대상에서 제외하지 않는다. OMR의 최초 선택 학생은 기존
  차시 등록 후보여야 하며, 고정되는 전체 명단에는 같은 학원·연결 차시·강의의
  활성 수강생 중 차시 등록 또는 출결로 이미 수기 성적 조회·입력이 가능한 학생을
  포함해 기존 권한을 보존한다. 삭제 학생·비활성/다른 학원·강의의 수강은 제외한다.
  기존 명시 명단이 하나라도 있으면 비활성 학생만 남은 경우에도 자동 확장하지 않는다.
  명단 편집 API와 동일한 시험 잠금으로 최초 두 매칭과 교사의 명단 변경을 직렬화한다.
  명단이 비어 있음을 확인한 뒤 출결·수강 처리에서 같은 유효 학생을 동시에 등록해도
  이미 생성된 행은 보존하고 나머지 명단을 추가해 OMR 저장을 완료한다.
  유효하지 않은 최초 후보나 수기 답안의 400 검증 실패는 명단을 만들지 않는다.
  기존에 축소된 명단은 명시 선택과 구분할 수 없으므로 배포 시 일괄 확장하지 않고,
  권한 있는 교사가 기존 시험 응시 대상자 편집에서 확인·정정한다.
- 후보 학생은 항상 같은 tenant, 활성 `Enrollment`, 삭제되지 않은 학생으로 제한한다. 다른 tenant나 시험이 연결되지 않은 차시의 학생으로 fallback하지 않는다.
- 차시 성적에서 연 교직원 OMR 검토는 `GET /submissions/submissions/exams/{exam_id}/candidates/?session_id={session_id}`로 후보를 검색한다. 서버는 시험과 차시의 연결을 확인하고 시험 대상 명단과 해당 차시의 유효 수강생을 교차한 뒤 최대 50명을 반환한다. 명시 시험 대상인 출결 전용 학생은 포함하고, 명시 대상자가 없는 기존 시험은 차시 수강 명단을 사용한다. 이름과 전화번호 일부, 학생·학부모 전화번호 뒤 8자리로 검색할 수 있다.
- 차시를 지정한 후보 응답은 `{session_id, candidates}`로 검증된 차시를 알려 준다. 차시를 지정해 전화번호 8자리를 입력하면 번호 끝과 정확히 일치하는 후보를 검색한다. 차시를 생략하면 기존 시험 전체 후보 배열을 반환하며 전화번호 8자리 부분일치도 유지한다. 수동 배정과 중복 답안지 채택에서 `session_id`를 보내면 같은 범위를 검증한다. 시험에 연결되지 않은 차시 또는 범위 밖 학생은 `400`으로 거절하고 답안·학생 연결·성적을 저장하지 않는다. 자동 식별의 시험 단위 범위는 유지한다. `tests/test_omr_review_session_scope.py`가 차시 간 격리, 비활성 제외, 기존 출결 권한, 전화번호 검색과 수동 작업의 범위 거절을 검증한다.
- 차시를 지정한 `GET /submissions/submissions/exams/{exam_id}/?session_id={session_id}`는 목록·검토 필요 건수·특정 답안지 조회에서 다른 차시의 일괄 접수로 확인된 OMR을 제외한다. 최초 제출 연결만 출처로 간주하고 다른 차시에서 중복 접수된 기록은 출처를 바꾸지 않는다. 차시가 기록되지 않은 제출은 계속 검토할 수 있다. 차시 검토에서 다른 차시 접수본을 저장하거나 다른 차시의 활성 답안지를 중복 교체하려고 하면 `409 OMR_REVIEW_SESSION_CONFLICT`로 변경 없이 거절한다. 원래 차시 또는 시험 전체 검토에서 확인할 수 있다.
- 성적탭 row 모수는 차시 출석/수강 roster다. 각 시험 점수 셀은 명시 대상자에게만
  보이고, 명시 명단이 없는 기존 시험에 한해 차시 roster 전체에 보인다.
- 오인식/미식별 스캔은 `Submission`의 수동 검토 상태와 답안 보정 API를 통해 보정한다. 원본 운영 데이터를 임의로 수정하지 않고, 검토자가 선택적으로 답안/점수를 확정한다.
- 시험 학생 매칭에서 `unmatched_only=1`을 보내면 같은 학원·시험의 활성 제출에 연결된 수강생을 검색 및 50명 표시 한도 적용 전에 제외한다. 저장의 중복 판정과 같은 상태 집합을 사용하므로 실패·대체된 제출만 있는 학생은 다시 연결할 수 있다. 옵션을 생략하면 전체 후보와 현재 중복 여부를 반환한다. 차시 검증, 명단 범위와 수동 저장 권한은 두 조회에서 같다.
- OMR 채점 준비도는 같은 학원의 실제 채점용 시험 구조와 정답키 계약도 검사한다. 정답키 없음·형식/문항 참조 오류는 `readiness.missing`의 `answer_key`, 문항 구조 없음은 `sheet`로 알리며 임의 정답이나 0점 결과를 만들지 않는다. 학생·인식 답안이 준비됐고 설정만 미완료인 새 제출은 기존 lifecycle로 `ANSWERS_READY`를 유지해 재업로드 없이 복구한다. 학생 수동 배정은 이 경우에도 저장하며 `200`, `graded:false`, `OMR_GRADING_CONFIGURATION_REQUIRED`, `recovery.action=configure_exam`과 동일 시험 ID를 반환한다. 이후 권한 있는 교사가 정식 `AnswerKeyViewSet` API로 정답을 저장하면 기존 자동 재채점이 연결된 원본 답안으로 진행된다. 미식별·중복·교사 수기/결시 보호와 객관식/서술형 문항 계약은 그대로 적용하며, 서술형 미채점은 `DRAFT`로 남는다.
- 학생을 지정할 때 정답 설정과 복수표시 검토가 함께 남으면 설정 복구 경로부터 안내한다. 검토 사유와 인식 답안은 보존한다. 정답 저장 시 명확한 복수표시가 허용된 조합과 일치하면 재채점하고, 흐려서 점수가 달라질 수 있는 표시는 교사 검토를 유지한다. `test_omr_tenant_realuse_flow.py`에서 정답 미등록 → 3번·5번 복수표시 → 학생 지정 → 설정 안내 → 정답 저장 후 원본 재채점을 확인한다.
- 이미 `DONE`이거나 해당 제출에 채점 결과가 있으면 설정 미완료 상태에서 수정을 저장하지 않는다. 수동 수정은 `409 OMR_GRADING_CONFIGURATION_CONFLICT`와 같은 시험의 설정 복구 경로를 반환하며, 학생 연결·답안·성적·통계를 전체 rollback한다. 정답 설정을 복구한 뒤 다시 저장하면 정상 재채점한다. 기존 확정 결과와 최신 교사 입력을 오래된 업로드 자료로 복원하거나 일괄 덮어쓰지 않는다.
- OMR 검토의 `manual-edit` GET은 현재 답안·학생 연결과 같은 시점의 `edit_revision`을 반환한다. 새 편집기는 입력을 시작한 시점의 값을 `expected_edit_revision`으로 보내고, 불일치하면 잠금 안에서 `409 OMR_EDIT_CHANGED`로 거부한다. 교사는 최신 내용과 초안을 비교한 뒤 다시 저장한다. 해당 필드를 보내지 않는 기존 클라이언트는 이전 계약을 사용한다. 대체·폐기된 답안은 모든 클라이언트에서 `409 OMR_EDIT_RETIRED`로 거부하며, 대체 답안이 알려진 경우 복구 응답에 그 답안 ID를 제공한다. 두 오류 모두 답안·매칭·성적을 변경하지 않는다.
- OMR은 실제 객관식 문항의 정답이 모두 있어야 채점한다. 빈 정답표, 객관식 키 누락, 공백·빈 목록은 `answer_key` 설정 대기로 처리하고 결과·통계를 생성하지 않는다. 이 검사는 준비도뿐 아니라 직접 채점·결과 동기화에도 적용해 정식 정답 저장의 자동 재채점 경로가 우회하지 못한다. 재채점 실패 시 정답 저장 전체가 rollback되며 원본과 교사 점수를 보존한다. 서술형 정답은 요구하지 않고 전체 서술형의 빈 정답표와 기존 복수 정답 형식은 허용한다. 온라인 자동채점의 기존 별도 계약은 유지한다.
- 접수함 GET은 같은 학원에서 시험·차시가 확인된 OMR의 현재 설정을 시험당 한 번 다시 검사한다. 설정 미완료 행에만 `omr_readiness: {can_grade:false, missing:[...]}`와 `recovery: {action:"configure_exam", exam_id}`를 제공하며, 그 외에는 두 필드가 `null`이다. 이는 전체 채점 가능 여부의 긍정 판정이 아닌 설정 차단 사유의 읽기 전용 projection이다. 새로고침 후에도 안내가 유지되고 정답 저장 후에는 오래된 readiness 메타 때문에 잘못된 안내가 남지 않는다. 타 학원·누락 대상·폐기 행에 복구 링크를 제공하지 않는다.
- `test_submission_scope_guard.py`는 객관식 19개+서술형 1개/정답키 없음 → 반복 배정·원본 보존·접수함 재조회 → 정식 정답 저장·객관식 95점/DRAFT → 서술형 5점 입력·100점/FINAL·문항 통계, 기존 성적의 설정 오류 시 원자 rollback 및 정답 복구 후 재채점, tenant/읽기 전용·페이지 내 중복 검사 방지를 검증한다.
- 교직원의 `POST submissions/{id}/manual-edit/` 학생 배정이 기존 응시·미응시 판정 또는 최대 응시 횟수와 충돌하면 `409 OMR_ATTEMPT_CONFLICT`를 반환한다. `reason`은 `retake_not_allowed` 또는 `max_attempts_exceeded`, `recovery`는 동일 학원의 시험·수강 ID와 `review_existing_result` 동작을 제공한다. 배정·답안·매칭 fact·채점은 전체 rollback되며, 스캔 이후의 교사 결시 판정이나 기존 수기 성적을 학생 식별만으로 해제하지 않는다. 그 외 채점 예외는 기존 `500 OMR_REGRADING_FAILED` 및 재시도 계약을 유지한다.
- 미배정 스캔의 결시 판정을 교사가 정정하려는 경우 기존 `GET/POST results/admin/exams/{exam_id}/enrollments/{enrollment_id}/manual-answers/`에서 현재 버전 조회 → 전체 답안과 사유 미리보기(`apply:false`) → 동일 `preview_token`으로 명시 확정(`apply:true`) 후 배정을 다시 실행한다. 원본 OMR 답안과 이전 결시·교사 확정 fact는 보존되며, OMR과 명시 확정 결과가 정확히 일치할 때 기존 1차 attempt를 재사용한다. 명단만 뒤늦게 추가된 정상 스캔은 기존 배정·채점 경로로 완료한다. 검증은 `test_submission_scope_guard.py`의 실제 권한·API 호출, 충돌 rollback, 버전 결합 확정·재배정·재조회 및 일시 오류 재시도를 포함한다.
- 학생이 이미 후보로 연결된 fuzzy match도 답안 변경 여부와 무관하게 같은 수동 보정 API에서 현재 `enrollment_id`를 명시해 확정한다. 이 요청은 수동 검토 표시를 해제하고 매칭 fact, 문항별 `ResultFact`, canonical `Result`, legacy `ExamResult`를 한 transaction에서 동기화한다.
- 종이 OMR의 인식·수동 학생 확정·재채점은 교사가 시험 이후 수행하는 사후 채점이므로 `Exam.open_at`/`close_at` 온라인 응시 시간창으로 차단하지 않는다. 학생의 온라인 제출 attempt는 기존 시간창을 계속 강제하며, OMR도 tenant·시험 대상자·재응시 횟수·중복 submission 보호는 그대로 적용한다.
- 객관식 전용 시험에 OMR과 동일한 수기 결과가 먼저 저장돼 있으면 별도 재응시로 만들지 않는다. tenant·시험·submission·enrollment가 일치하는 현재 `confirmed` OMR 매칭 fact가 있고, 완료된 1차 대표 수기 attempt의 문항 집합·답안·정오·문항 점수·만점·총점이 새 OMR 계산값과 모두 정확히 같을 때만 그 attempt를 OMR submission에 연결해 재사용한다. 누락/추가 문항, 답·점수 불일치, 수기 외 source, 서술형이 포함된 시험은 이 경로를 거부하고 기존 재응시 보호를 유지한다. 수기 `ResultFact`는 보존하고 OMR 동기화 fact를 append-only로 추가한다.
- 제출함 원본 미리보기는 같은 tenant의 교직원이 `Submission` id로 요청한다. 서버가 해당 row의 AI 버킷 객체 소유권과 `tenants/{tenant_id}/` 경계를 확인한 뒤 15분짜리 GET URL만 반환하며, 목록 응답이나 클라이언트 요청에는 원본 객체 키를 노출하지 않는다. 파일 없음·다른 tenant·잘못된 키는 404, 서명 실패는 503으로 fail-closed 한다.

## 운영 UX SSOT

### 제출함 전체 탐색과 페이지 경계

교직원 제출함 `GET /api/v1/submissions/submissions/pending/`은 진행 중인 시험
제출 전체와 최근 24시간 내 생성된 완료/실패 제출을 제공한다. 과제 사진/영상은
기존 과제 상세 검토 경로를 유지한다. 기존 제출·답안·성적·폐기 메타와 보관 기간을
변경하지 않는다. `superseded`를 새 완료 항목으로 노출하지 않는다.

성적 첫 화면의 `GET /api/v1/results/admin/landing-stats/`도 같은 시험 제출 범위를
사용한다. 채점 대기 건수와 미리보기는 제출함 대기 탭과 같은 기준을 사용하고,
최근 완료 건수와 미리보기는 최근 7일 이내 생성된 완료 제출을 집계한다.
과제 사진·영상은 [과제 상세 검토](homework-grading.md)에서 계속 확인한다.
`test_admin_landing_stats_security.py`는 과제 포함 여부, 7일 경계 및 테넌트 격리를 검증한다.

최근 200개를 자른 뒤 상태를 거르던 흐름은 과거 대기와 드문 완료/실패를 숨겼다.
`filter=all|pending|done|failed`와 실패 탭의 `failed_type=all|real_failed|discarded`를
서버 조회에 먼저 적용한다. 폐기는 `meta.discarded`가 객체일 때만 판정하며
빈 객체도 폐기다. null·문자열·배열은 기존 화면과 같이 일반 실패로 분류한다.
PostgreSQL/SQLite JSON 객체 판정은 저장소 adapter가 소유한다.

- `page` 또는 `page_size`를 명시하면 `results/count/page/page_size/pages/has_next/
  has_previous/summary` 응답. `summary.failed/real_failed/discarded`는 실패 분류를
  적용하기 전 해당 학원의 최근 실패 전체 집계다.
- page는 1–1,000,000, page_size는 1–200(기본 50). 정렬은 `-created_at,-id`로
  동일 시각을 안정화한다. 처리 결과 마지막 페이지가 줄면 현재 마지막으로 보정한다.
  매 조회는 현재 자료 기준이며 변경 불가능한 스냅샷을 보장하지 않는다.
- 페이지 파라미터 없는 기존 클라이언트는 배열과 최대 200개 크기를 유지한다.
  새 화면은 페이지 계약을 사용하므로 서버를 먼저 배포한다. 잘못된 수·필터는 400.
- 인증과 현재 학원의 직원 접근 경계를 유지한다. 다른 학원의 제출/학생/평가
  메타는 포함하지 않으며 GET은 상태를 바꾸지 않는다. 상세·재처리·폐기 권한은
  각각의 기존 API가 재검증한다.

서버 회귀는 `test_pending_inbox_pagination.py`의 205개 동시각 제출·상태/폐기
필터·페이지 축소·오래된 진행·입력 경계·JWT 역할 거부와 기존 security regression.
화면의 페이지/선택/복구·동일 산출물 실사용은
[평가 운영 계약](https://github.com/guswls3028-art/academy-frontend/blob/main/docs/ASSESSMENT-OPERATIONS-WORKSPACE.md)이 소유한다.

### 마커가 잘린 세로 스캔 방향 복구

코너 마커와 문서 외곽을 모두 찾지 못한 세로 스캔은 시계/반시계 90도
후보의 인쇄된 내부 기준점(학생 번호 영역과 답안 열)을 비교한다. 같은 이동량에
동의하는 기준점이 3개 이상이고 반대 후보보다 2개 이상 많을 때 반시계 방향을
선택한다. 학생 번호나 답안 내용, 정답키로 방향을 추측하지 않는다. 증거가 없거나
동률이면 기존 시계 방향을 유지하며 교사는 미리보기 회전 후 `이 방향으로 다시 읽기`로
새 제출을 만들 수 있다. 기존 원본·제출·수동 확정 점수는 자동으로 덮어쓰지 않는다.
마커/외곽 정렬과 가로 스캔의 기존 경로는 유지한다. 회귀 검증은
`tests/omr/test_markerless_orientation.py`의 28/34문항, 양방향 세로 스캔,
여백 이동, 빈 이미지와 기존 cardinal rotation 검사를 사용한다.

- 선생/원장은 **강의 > 차시 > 성적** 화면에서 OMR을 등록한다. 별도 도구 화면은 OMR 양식 생성/출력용 보조 도구이며, 차시 채점의 주 동선이 아니다.
- 성적 화면의 주 CTA는 `OMR 스캔 등록`이다. 시험이 1개면 바로 업로드 모달을 열고, 여러 개면 시험 선택만 거쳐 같은 업로드 모달로 진입한다.
- 시험 설정/제출관리 화면은 OMR 스캔을 직접 등록하지 않는다. 등록이 필요하면 성적 탭으로 이동시키고, 해당 화면은 출력/대상자/제출 확인/재채점 보조 역할만 맡는다.
- `수강생 일괄배정`은 자동 materialize 실패나 운영 보정용 보조 기능이다. 초보 사용자 기본 흐름에서는 숨기고 더보기 메뉴에 둔다.
- 업로드 화면은 "파일 선택 -> 등록 시작 -> 성적표/드로어에서 결과 확인"으로 읽혀야 한다. OMR 스캔 등록을 위해 사용자가 여러 화면을 이해해야 하는 설계를 만들지 않는다.
- 등록 전 파일 목록은 썸네일, 위·아래 순서 이동, 개별 삭제, 이미지 좌·우 90도 회전을 제공한다. 재접수 batch는 기존 ordinal을 학생 답안 순서로 보존하므로 순서 이동만 잠그고, 이미지 회전과 삭제는 명시적으로 허용한다.
- 학생 상세 드로어와 선택형 시험명은 OMR 스캔 썸네일/정렬된 미리보기와 수동 답안 보정 진입점을 제공해야 한다. 자동 인식이 틀릴 수 있음을 전제로, 보정은 OMR 검토에서 선택적으로 수행하고 직접 정오 입력 표가 자동채점 결과를 덮어쓰지 않는다.
- 자동 식별 후보와 답안이 이미 채워졌고 검토 사유가 `IDENTIFIER_*`뿐인 행은 비활성 `변경 사항 없음`으로 막지 않는다. 화면은 원본과 현재 학생을 확인하라는 설명과 **현재 학생으로 확정하고 점수 표시** 동작을 제공한다. 학생 연결이 없을 때는 검색·선택을 요구하고, 답안·정렬·문항 검토 사유가 하나라도 섞이면 학생 확인 동작으로 우회하지 않는다.
- 결시로 저장된 학생에게 답안지를 연결할 때 학생 식별만으로는 결시를 해제하지 않는다.
  - 스캔보다 먼저 저장된 순수 결시 placeholder(`submission_id=0`, 1차, 점수·문항 없음,
    결시 fact만 존재)는 확정된 OMR 매칭이 기존처럼 자동으로 대체한다. 순수 결시 fact는
    빠른 총점의 `manual_not_submitted`, 채점 표의 `manual_grid`, 엑셀의 `excel_import`
    중 `question_id=0`, 0점, `meta.status=NOT_SUBMITTED`인 기록이다.
  - 스캔 이후 저장된 결시는 교사의 후속 결정으로 보존한다. `manual-edit`는
    `409 OMR_ATTEMPT_CONFLICT`와 함께 `can_resume_absence=true`(순수 결시일 때만)를
    반환하고 아무것도 저장하지 않는다. 화면은 "결시 해제 후 채점" 확인을 받은 경우에만
    같은 요청에 `resume_absence: true`를 보낸다. 서버는 placeholder에 이 답안지 ID로
    `absence_resume`를 기록하고, 대체 시 `absence_placeholder.explicit_resume` 감사로 옮긴다.
  - 이미 이 답안지에 연결된 attempt가 결시라면 `manual-edit`는 성공하되 채점을 반영하지
    않고 `absence_preserved=true`, `can_resume_absence=true`를 반환한다.
    `resume_absence: true` 요청은 attempt의 결시를 지우고 `absence_resumptions`에
    `via=omr_review`로 기록한 뒤 저장된 답안으로 다시 채점한다.
  - 재개 뒤에도 다른 성적 이력이 있는 placeholder, 재응시 허용 횟수 초과는 기존
    `OMR_ATTEMPT_CONFLICT` 복구 안내를 유지한다. 기존 결시 fact와 답안은 수정하지 않는다.
  - 회귀 검증: `apps/domains/results/tests/test_mixed_grid_omr_order.py`,
    `apps/domains/results/tests/test_submission_scope_guard.py`.
- 검토 화면의 회전은 원본 기준 미리보기다. 운영자가 `이 방향으로 다시 읽기`를 확정하면 원본 object를 복사하지 않고 같은 key를 참조하는 새 immutable Submission을 만들고, `client_request_id`로 멱등 dispatch한다. 기존 제출은 새 판독을 비교·채택하기 전까지 보존한다.
- 성적표의 `OMR_REVIEW_REQUIRED`는 최신 유효 OMR만 사용한다. `FAILED`/`SUPERSEDED` 과거 제출의 검토 플래그는 최신 정상 제출을 덮지 않는다. 커트라인 통과와 오답 보완 상태도 분리해, 통과 학생은 행 판정이 `통과`이고 시험 상세에만 `보완 필요`가 남는다.

OMR 검토의 학생 검색은 기존 시험/차시 후보와 최대 50명 표시를 유지한다.
`already_matched`는 같은 tenant·시험에서 현재 표시할 후보의 제출만 조회하고,
DB에서 수강등록 ID를 중복 제거한다. 검색 결과가 없으면 과거 제출을 읽지 않는다.
다른 tenant·시험의 제출은 매칭 표시를 만들지 않으며, 기존 제출·점수·수동 연결은
수정하지 않는다. `test_exam_candidate_query_shape.py`는 반복 스캔과 검색 밖 제출을
포함한 fixture에서 응답 보존·조회 행 수·원본 제출 보존을 확인한다.

### 직접 채점 결과 엑셀 가져오기

OMR 사용이 어려운 혼합형 시험은 같은 성적 저장 경로에 엑셀 정오표를 넣을 수 있다.
시험 생성 방식, 화면 직접 채점, Ymath `0` 표식, 원자적 확정과 오답노트
연동의 전체 계약은 [시험 생성·혼합 채점·오답노트](exam-grading.md)가
소유한다. 이 절은 OMR과 엑셀 가져오기가 만나는 경계만 설명한다.

- 진입점: **시험 → 채점·결과 → 엑셀로 채점 결과 넣기**
- 전용 양식은 시험 응시 대상 학생과 실제 `ExamQuestion.number` 열을 포함한다.
- 다른 차시에서 시험을 복사하면 문항·배점·정답키 구조도 독립 snapshot으로 함께 복사되어 같은 전용 양식을 사용할 수 있다.
- 정답 표시는 빈칸 또는 `O`, 오답 표시는 `X`다. 업로드 전에 학생 매칭·문항 수·표시값·예상 점수를 미리 검증하고, 사용자가 **결과 반영**을 눌러야 저장한다.
- 기존 채점표도 이름 또는 연락처와 숫자 문항 헤더가 있으면 읽는다. 동명이인/공용 연락처처럼 한 명으로 확정할 수 없는 행은 fail-closed하고 `수강등록ID`를 요구한다.
- 객관식/서술형 순서와 관계없이 문항 번호로 `ResultItem`을 갱신하며, 변경된 문항은 append-only `ResultFact(source=excel_import)`로 남긴다.
- 업로드 전체를 한 transaction으로 처리하므로 한 행이라도 저장 단계에서 실패하면 일부 학생만 반영하지 않는다.
- 학생 마스터와 수강 정보는 조회·매칭만 하며 수정하지 않는다. 차시 roster fallback 학생은 기존 수동 채점/OMR 정책과 동일하게 `ExamEnrollment`만 materialize한다.

## 서술형 교사 채점란 (Beta)

시험과 독립 도구의 미리보기·PDF는 `essay_score_grid=paper`를 받으면 해당 문서의 서술형
문항마다 수기용 0~8 버블을 인쇄한다. 현재 테넌트의 교직원만 요청할 수 있으며 조회 대상
시험은 `Exam.tenant`로 확인하므로 차시를 연결하기 전에도 출력할 수 있다. 수기 출력은
Sheet 설정·채점 방식·성적을 변경하지 않고 판독용 배치 표식도 생성하지 않는다.
`essay_score_grid=exam`은 저장된 시험 계약과 배치가 일치할 때만 인쇄하며, 불일치는 400으로
반환한다. `auto`는 서술형이 있으면 저장된 시험 배치에 맞는 판독용 칸을 우선 인쇄하고,
판독 조건을 충족하지 않거나 독립 생성기에서 출력하면 수기용 칸을 인쇄한다. 시험에서 저장한
인쇄 끄기는 자동 출력에도 적용한다. 객관식 전용의 여백에는 점수 칸을 붙이지 않는다.
세 값 모두 기존 문항 수·번호·용지 검증을 따른다. 필드를 생략하는 기존 호출은 저장된 시험 설정을 따른다.

학생 50명 이상의 서술형 점수를 손으로 옮겨 적는 부담을 줄이기 위해, 교사가 답안지에
직접 점수를 칠하고 스캔으로 채점표에 채운다. 서술형 작성칸과 같은 행에 인쇄하며,
정상 답안은 스캔 후 **교사가 표시한 점수를 자동 확정**한다. 학생의 필기 내용을 평가하지 않는다.

- **자동 반영:** 교직원의 OMR 접수 → 워커 판독 → 학생 연결 및 객관식 검토·정답 설정 완료 →
  새 응시의 첫 결과 동기화에서만 반영한다. 학원·시험·학생·제출의 현재 confirmed 연결과
  최신 DONE 인식 기록의 정렬, 작업 ID, 양식 지문, 시험지·문항 ID·번호·종류·배점이
  일치해야 한다. 지원하는 양식의 모든 서술형 행이 중복 없이 대응하면 명확하게 읽힌
  배점 이내 점수는 즉시 저장한다. 명시적 0점도 유효하다. 빈칸·모호한 표시·배점 초과는
  해당 문항만 비워 두고 DRAFT로 유지한다. 연결·배치·양식이 불확실하면 전체를 검토한다.
  모든 필수 점수가 저장돼야 확정하고 학생·학부모에게 총점을 제공한다.
  출력 기본값의 partial_apply_supported는 이 부분 저장과 접수 화면 복구 지원 여부다.
  기존 수기 점수·결시와 재채점은 자동 반영 대상에서 제외한다. 과거 성적은 일괄 갱신하지 않는다.
  응시 최초 점수와 ResultItem, ResultFact(source=manual_grid, meta.via=omr_teacher_marks,
  recognition_run_id), FINAL 호환 기록 및 진도는 기존 채점 트랜잭션과 후속 처리를 따른다.
  학생·학부모 공개 여부는 기존 시험 설정을 따른다. 답안지의 채점란은 교직원이 직접 확인하고 표시한다.
- **설정 불일치:** 객관식 채점으로 설정한 시험도 실제 배점이 있는 서술형이 있으면
  채점표와 차시 성적에서 점수 입력을 제공한다. 시험 설정 자체는 바꾸지 않는다.
  설정·출력 기본값과 채점표의 omr_essay_score_marks에 auto_apply_supported를 반환한다.

- **설정:** `GET/PATCH /api/v1/exams/{exam_id}/omr/essay-score-marks/`의
  `{"enabled": bool}`. 값은 구조 소유 `Sheet.essay_score_marks`에 저장한다. 문항 편집과
  같이 `ensure_regular_exam_owns_structure` → `resolve_structure_exam` →
  `assert_template_editable` 순서를 따르며 교사/관리자만 바꿀 수 있다. 다른 학원 시험은
  404다. 배점과 인쇄 배치가 유효하면 채점 방식과 관계없이 채점란을 켤 수 있다.
  템플릿을 사용하는 시험도 실제 문항 구성을 따른다. 시험 복사·템플릿 저장은
  인쇄 설정을 이어받는다. 새 시험지는 문항 생성 시 스캔 가능 채점란이 기본으로 켜진다.
  `exams.0029`는 새 Sheet의 ORM 기본값만 바꾼다. 기존 시험의 저장값은 판독 이력 유무와 관계없이
  유지한다. 기존 꺼짐은 계속 빈 작성칸으로 인쇄하고, 켜진 시험은 문항 조건에 맞는 점수 칸을
  인쇄한다. 설정을 저장해도 과거 답안지나 성적이 바뀌지 않는다.
  응답의 `available/reason`은 현재 배점과 문항
  구성으로 점수 판독이 가능한지, `printed`는 저장된 배치가 판독용인지,
  기본값 조회(`omr/defaults/`)의 `print_by_default`는 일반 다운로드에 점수 칸을 넣을지를 뜻한다.
- **배치:** 문항 오른쪽의 **배점** 열에 `012 / 345 / 678` 순서로 버블을 인쇄한다.
  객관식과 같은 3.6×5.2mm 타원과 스타일을 쓴다. 서술형 11~20문항은 작성 영역을
  두 열로 나눈다. 배점 편집과 표시 번호 전환은 마킹 좌표에 영향을 주지 않는다.
  배점이 없는 문항이나 종이 배치 제한이 있으면 400과 사유를 반환한다. 이미 켠 시험이
  조건을 벗어나면 채점란 없이 인쇄된다(`printed=false`).
- **마킹:** 0~8점은 해당 버블 하나를, 9점 이상은 서로 다른 숫자의 합으로 표현한다.
  예를 들어 15점은 7과 8을 모두 칠한다. 빈칸은 미입력이며 0을 다른 숫자와 칠하면
  확인이 필요하다. 최대 합은 36점이다. 소수나 36점 초과 점수는 채점표에 직접 입력한다.
- **계약:** `meta_generator.build_essay_score_grid_metadata`가
  `template_meta.essay_score_questions`와 `essay_score_layout_marks`를 만든다.
  PDF·HTML 미리보기와 워커는 같은 좌표를 사용한다. 인쇄가 꺼져 있으면 인쇄 메타와
  계약 fingerprint는 이전과 동일하다. 설정을 끄더라도 `Sheet.essay_score_marks_scan_shape`에
  기록한 문항 배치가 그대로면 기존 인쇄물을 읽는다. 요청에서 문항 구성을 바꾼 답안지는
  채점란을 그리지 않는다. 객관식 전용 시험에는 채점란 좌표를 보내지 않으므로 객관식
  배치가 맞으면 배점 칸이 있는 종이도 그대로 스캔할 수 있다. 서술형 배점을 전부
  없앤 시험도 이전 답안지의 채점란을 판독하지 않는다. 교사 채점 화면은 현재 문항에
  실제 배점이 있을 때만 저장된 스캔 점수를 제안한다. 배점을 없앤 문항은 0점을 칠했거나
  다른 서술형 문항에 배점이 남아 있어도 제외한다. 이미 확정한 수기 점수는 보존한다.
- **판독:** `academy/adapters/ai/omr/essay_scores.py`는 양식 표시를 확인하고
  각 버블을 독립 판독한다. 흐린 마킹은 `ambiguous`, 양식 불일치는 `no_score_area`다.
  이전에 인쇄한 십·일·소수점 양식은 호환 좌표와 인쇄 앵커가 맞을 때 기존 방식으로 읽는다.
  결과는 워커 응답 `essay_scores`(`status`, `score`와 판독 진단)로 전달하며
  `Submission.meta.ai_result.result`와 `OMRRecognitionRun.raw_result`에 저장한다.
  판독 예외는 객관식 채점을 막지 않는다. 구 워커는 새 좌표를 무시하고 새 워커는 구 좌표도 처리한다.
- **양식 표식이 없는 기존 종이:** 시험지에 교사 채점란이 켜져 있고 배점이 있는 서술형이
  객관식 뒤에 연속된 혼합 양식은, 상단 표식이 비어 있어도 교사가 칠한 점수를 제안할 수 있다.
  워커는 모서리로 정렬한 이미지에서 객관식 행 배치와 서술형 각 행의 3×3 타원을 확인하고
  실제 인쇄 위치를 기준으로 마킹을 읽는다. 다른 상단 표식, 추가 배점 열, 맞지 않는 행 수나
  불확실한 배치에서는 이 경로를 쓰지 않는다. 빈칸과 명시적 0점을 구분하며 판독이 모호하면
  교사가 원본을 확인한다.
- **제안:** 수동 채점표 GET의 각 행 `omr_essay_scores`는 그 학생 결과에 **연결된**
  OMR 제출(`attempt.submission_id`, 같은 학원·시험·OMR 출처)의 판독만 사용한다.
  `{question_id: {status, score, submission_id}}`이며 status는 `ok`, 배점 초과
  `out_of_range`, 판독 불가 `needs_check`이다. blank/no_score_area와 결시 행은 제안하지
  않는다. 상단 `omr_essay_score_marks`는 `enabled`, `proposal_count`, `needs_check_count`를
  준다. 자동 확정이 안 된 답안은 교사가 채점표에서 확인·저장하면 기존 `apply_manual_grading` 경로(버전 확인,
  잠금, 확정, 진행도)로 점수가 반영된다. 이미 저장된 서술형 점수는 덮어쓰지 않는다.
  화면 계약은 [채점·오답노트 프런트 계약](https://github.com/guswls3028-art/academy-frontend/blob/main/docs/GRADING-WRONG-NOTE-WORKFLOW.md)이 소유한다.
- **복구:** 판독이 틀리거나 비어 있으면 채점표에서 직접 입력한다. 설정을 끄면 다음
  인쇄물부터 채점란이 빠진다. 이전 인쇄물은 문항 배치와 양식 표시가 맞으면 판독한다.
  문항 배치가 바뀌었다면 새 답안지를 인쇄하거나 채점표에서 직접 입력한다.
  이미 받은 판독 제안은 연결된 제출이 바뀔 때까지 남는다.
- **검증:** `tests/omr/test_omr_essay_score_detection.py`는 생성 PDF를 150/300dpi로
  렌더링해 0점, 7+8 합산, 빈칸, 흐린 마킹, 양식 불일치와 객관식 판독 무영향을 확인한다.
  `tests/omr/test_essay_score_marks.py`는 구형 채점란 호환을 검증한다.
  `apps/domains/results/tests/test_omr_essay_score_proposals.py`는 설정 API·계약·워커
  payload, 배치 불가 400, 다른 학원 404, 자동 확정, 수기 수정 보존, 재채점, 중복·양식 변경·결시와 빈칸을 검사한다.
  실물 출력과 스캐너 검증은 별도다.

## 보기 대부분이 칠해진 답안

4개 또는 5개 보기가 칠해지면 미선택 보기의 상대 점수만으로는 noise floor를
추정할 수 없다. 엔진은 원본 버블 중심과 같은 ROI 모서리 종이의 명암 차이,
원본 농도를 함께 확인해 명확한 복수 마킹을 보존한다. 모든 보기를 칠한 답을
빈 답으로 바꾸지 않는다. 균일한 어두운 배경은 이 증거가 없어 복수 답으로
승격하지 않으며 기존 단일·2개·3개 마킹과 애매한 입력의 검토 경로를 유지한다.
이 변경은 새 인식 결과에만 적용되며 기존 성적이나 교사 수정값을 자동 재채점하지
않는다. 20/60문항, 3가지 농도, 1~5개 선택과 빈/균일 배경을
`tests/omr/test_dense_marks.py`에서 검증한다. 이는 합성 회귀이며 실제 스캔 전반의
정확도 수치가 아니다. PDF·claim의 공통 경계는 [AI 작업 실행](ai-job-execution.md)에 있다.

## 자동채점 파이프라인

워커 콜백은 명시된 양의 정수 학원·제출 ID로 범위를 먼저 확인한 후
`Exam → Session → Submission` 순서로 잠근다. 누락·잘못된 학원이나 다른 학원의
응답은 계약 오류 메타를 포함해 제출에 아무 것도 기록하지 않는다. 운영 콜백은
저장된 AI job의 학원 ID를, 늦은 답안 복구는 조회한 제출의 학원 ID를 명시한다.
폐기된 제출의 지연 응답은 처리 완료로 수신하되 답안·매칭·상태·메타와 채점을
변경하지 않는다. 완료·대체된 제출에 뒤늦은 잘못된 버전/답안이 와도 검토 표시를
다시 켜지 않는다. 완료 제출의 답안이 비어 있는 기존 복구 경로는 유효한 응답에만
허용하며, 잘못된 비어 있지 않은 응답도 원본을 보존한다. 미완료 제출의 실제 계약
오류는 기존 검토 필요 표시를 유지한다.

검증: `test_candidate_matching.py` 및 `test_omr_tenant_realuse_flow.py`의 연속 두
학생 식별·채점/수기 입력, 명시 명단·tenant·비활성 경계, 실패 원자성, 지연 콜백
보존과 정상 복구를 사용한다. `test_manual_score_assignment_guard.py`는 OMR 최초
매칭 후 출결 전용 학생의 성적 조회·저장을 검증한다.
`tests/test_omr_roster_concurrency_pg.py`는 동시 첫 매칭, 정식 대상자 PUT과의
경합, 채점과 콜백의 잠금 순서를 실제 PostgreSQL에서 검사한다.

```
1. 선생님: OMR 답안지 인쇄/PDF 생성
2. 학생: 답안지에 마킹 (사인펜)
3. 선생님: 스캔 파일 업로드 (batch upload)
4. 시스템:
   a. `OMRSheetContract` 생성 → 객관식/서술형 경계와 fingerprint 확정
   b. 명시된 `manual_rotation_degrees`를 원본에 먼저 적용한 뒤 `warp.py` → A4 landscape로 보정 (자동 90/180/270도 회전 포함)
   c. `identifier.py` → 전화번호 8자리 추출 → 학생 매칭 fact 기록
   d. `engine.py` → 계약상 객관식 버블만 감지
   e. `ai_omr_result_mapper.py` → 답안 projection + 인식 fact 저장
   f. `grading_readiness.py` → 학생 매칭/답안 수/수동검토 조건 확인
   g. `ExamGradingService` → 정답 대조 → `ExamResult` 생성
5. 선생님: 결과 확인, 필요 시 수동 보정
```

OMR 콜백의 스키마와 tenant 검증을 통과한 `FAILED`, `REJECTED_BAD_INPUT` 또는
오류가 있는 결과는 제출을 실패로 전이하고 오류와 원래 AI 상태를 기록한다.
실패 payload에 답안·식별번호가 남아 있어도 답안 저장이나 학생 자동 매칭·채점을
실행하지 않는다. 기존 완료 제출은 멱등성 보호를 유지하며 다른 tenant의 콜백은
반영하지 않는다. 사용자는 기존 제출 오류·재처리 경로를 사용하고 기존 점수는
그대로 보존된다. 회귀 검증은 `OMRMapperReviewPolicyTests`의 종료 상태·오류,
완료 제출 보존 및 tenant 불일치 검사를 따른다.

AI 워커는 API 전용 DRF 패키지를 설치하지 않는다. 따라서 결과 매퍼와 콜백의
import 경로는 worker settings와 worker 전용 requirements만으로 부팅되어야 한다.
콜백 반영이 실패하면 원본 스캔과 SQS 메시지를 삭제하지 않고 재시도하며, 빌드와
`tests/test_worker_entrypoint_imports.py`가 DRF 없는 결과 매퍼 import를 검증한다.
그 사이 30분 상태 복구가 `stuck:<status>_timeout`으로 실패 처리했더라도, 같은
submission의 저장된 DONE 결과에 답안이 있고 기존 답안이 없으면 해당 실패만
`ANSWERS_READY`로 재개해 채점한다. 다른 실패 사유나 기존 답안은 자동으로
덮어쓰지 않는다. 자동 채점 동기화는 최신 `Result`/`ResultItem`뿐 아니라 문항
통계의 append-only 원본인 `ResultFact`도 같은 transaction에서 문항별로 남긴다.
따라서 점수는 보이지만 문항 분석만 비는 부분 성공 상태를 허용하지 않는다.
수동 검토가 필요하지 않은 객관식 전용 OMR은 이 동기화 직후 legacy `ExamResult`도
`FINAL`로 확정한 뒤 진행도와 수업 분석을 갱신한다. 실제 서술형 문항이 있는 혼합형
OMR은 객관식 저장 뒤 `DRAFT`와 `subjective_pending`을 유지하고, 모든 서술형 점수를
교사가 입력한 뒤에만 `FINAL`로 전환해 학생 공개·석차·클리닉에 반영한다. 그 밖에
수동 검토 표시가 있는 OMR도 DRAFT를 유지한다.

새 대표 OMR이 `subjective_pending`이 되면 채점 worker도 진행도 파이프라인을 실행해
이전 대표 결과의 완료·통과·클리닉 투영을 즉시 철회한다. 교직원이 서술형 점수를 저장해
`FINAL`이 되면 같은 파이프라인이 다시 실행되어 확정 결과만 복구한다. worker의 최초
채점·재채점, 공개 재채점 API, 교직원 수기 저장은 모두 `Exam`을 먼저 잠그고 관련
성적편집 `Session`들을 ID 순서로 잠근 뒤 `Submission`/`ExamResult`/`Result`/
`ExamAttempt`를 잠근다. 동시 자동 채점이 기존 편집 lease를 무효화하면 교직원 요청은
409로 닫히며, 화면이 최신 성적을 다시 읽고 lease를 재취득한 뒤 저장을 재시도한다.
제출 관리의 수기 OMR 보정과 중복 스캔 채택도 mutable `Submission`과 답안 또는 대표
attempt를 잠그기 전에 같은 `Exam` -> `Session` 순서를 따른다. 공개 재채점은 목록을
읽은 뒤 기다리는 동안 제출 상태가 바뀔 수 있으므로, 각 `Submission`을 잠근 직후 현재
상태를 다시 확인하고 더 이상 재채점 대상이 아닌 행은 변경 없이 건너뛴다.
이 순서를 바꾸면 최초 결과의 FK 생성이나 공개 재채점과 수기 입력이 서로의 잠금을
기다리는 교착이 생길 수 있으므로 각 경로를 PostgreSQL 동시성 회귀로 고정한다.

### 수정액과 부분 마킹

버블 판독은 인쇄된 원·숫자와 실제 잉크를 구분하기 위해 원본 내부의 밝기와
숫자 바깥·테두리 안쪽의 획을 주변 종이와 비교한다. 수정액으로 인쇄가 사라진
칸만으로 빈칸 기준을 정하지 않고, 실제 잉크 증거가 없는 선택지의 인쇄 기준을
함께 사용한다. 사선·X·성긴 연필·반쪽 마킹과 농도가 다른 실제 복수마킹은
유지하고, 종이 배경과 희미한 지운 흔적을 진한 마킹으로 증폭하지 않는다.
기존 저장 답안은 자동 재인식하거나 덮어쓰지 않는다. 합성 1–3배 해상도와 실제
PDF 150/300dpi의 수정액·부분 마킹·복수·빈칸 경계는
`tests/omr/test_omr_whiteout.py`가 소유하며 기존 레이아웃·PDF 전체 판독 회귀도
같이 통과해야 한다. 원본 학생 답안은 테스트 저장소에 포함하지 않는다.

정성원영어 시험의 서버 판독은 `jsw_enabled`를 확인한 제출 작업에서만
`review_faint_marks`를 켠다. AI 워커는 주변 종이와 문항 안의 다른 칸을
비교해 작은 점·얇은 획·흐린 두 번째 표시를 추가 검토 후보로 남긴다.
옵션이 없는 작업은 기존 기준으로 처리한다. 브라우저에서만 읽는 30문항
전용 양식은 프런트엔드 `docs/TENANT-BRANDING.md`에서 관리한다.

시험 검수 공통 경로에서 판독이 불확실한 답이 정답과 일치하거나, 읽지 못한
칸이 실제 빈칸인지 불명확하면 교직원의 원본 확인 전까지 성적 공개를 보류한다.
확실한 빈칸과 허용된 명확한 복수정답은 그대로 처리한다. 학생을 지정하거나
다른 문항만 수정해도 미확인 답안의 검수가 끝나지 않는다. 늦게 읽은 번호가 교직원이 지정한 학생과 다르면
기존 학생을 유지하고 다시 확인한다. 미해결 검토가 남으면 수기 저장 응답에
`OMR_REVIEW_REQUIRED`를 반환한다. 중복 외 검토 사유까지 있는 답안지로
대체할 때는 최신 `expected_edit_revision`과 `confirm_replacement_answers=true`가
필요하다. 409이면 기존 성적을 유지하고 최신 답안지에서 대조를 다시 진행한다.
정답 변경 시 학생만 연결한 답안의 검토 필요성을 재평가하며 이전 수기 확정은
보존한다. 이전 `MULTI_MARK` 사유도 원본 대조 확정이 가능하며 혼합형에서 먼저 입력한 서술형 점수를 유지한다.
검증은 `apps/domains/results/tests/test_mixed_grid_omr_order.py`, `tests/omr/test_omr_faint_marks.py`와
`apps/domains/submissions/tests/`의 `test_omr_worker_source.py`,
`test_omr_dispatcher_sheet_resolution.py`, `test_omr_tenant_realuse_flow.py`에서 수행한다.

### 미응시 후 첫 스캔과 채점 재시도

스캔 전에 만든 미응시 임시 기록(`submission_id=0`, 첫 응시)은 실제 시험을
치른 횟수가 아니다. 같은 tenant·시험·수강생으로 확정된 OMR이 도착하면,
임시 기록 하나만 있고 문항 점수·실제 답안 이력이 없으며 스캔 이후 교사의
변경도 없는 경우에만 첫 응시에 연결한다. 이전 미응시 메타와 감사 이벤트는
보존한다. 기존 실제 응시, 수기 점수·답안, 스캔 후 미응시 판정은 자동으로
대체하지 않으며 재응시 제한도 그대로 적용한다. 이 경계는
`apps/domains/results/tests/test_submission_scope_guard.py`가 검증한다.

인식 결과 저장 뒤 채점이 실패하면 콜백은 성공으로 처리하지 않는다. 기존 SQS
재시도 경로가 인식 결과를 보존하고 채점만 다시 시도하며, 동일 제출의 응시·점수
생성은 기존 멱등성·트랜잭션 경계를 유지한다. 수기 보정과 성적 입력 동선은
[프런트 계약](https://github.com/guswls3028-art/academy-frontend/blob/main/docs/GRADING-WRONG-NOTE-WORKFLOW.md)이 소유한다.

### 5분 상태 복구 안전 계약

작업 서버가 종료 신호를 받은 뒤 장기 폴링에서 OMR 메시지가 도착하면,
서버는 수신한 큐에서 메시지를 즉시 다시 보이게 하고 종료한다. 새 작업 잠금을
잡거나 메시지를 삭제하지 않는다. 즉시 반환에 실패해도 기존 SQS 재전달 시간이
지나면 다른 서버가 같은 작업을 처리할 수 있다. 이미 실행 중인 작업은 기존
완료·재전달 절차를 따른다. 종료 중 수신과 반환 실패는
`test_ai_sqs_worker_callback.py`에서 검증한다.

재전달까지 한 시간 이상 걸려도 워커는 현재 점유한 작업과 같은 학원의 제출,
시험, 원본 객체 키를 다시 확인한 뒤 다운로드 직전에 새 읽기 주소를 발급한다.
회전 재판독도 새 제출이 참조하는 동일 원본을 사용한다. 폐기·교체된 제출,
이미 대체된 작업이나 이전 점유 시각, 일치하지 않는 원본에는 주소를 발급하지 않는다.
이미 접수된 작업에도 적용되며 원본 파일과 수기 성적은 보존한다.

EventBridge 규칙 `academy-v1-recover-stuck-omr`은 5분마다
`recover_stuck_omr_submissions`를 실행한다. `SUBMITTED`, `DISPATCHED`,
`EXTRACTING`, `GRADING`에서 상태별 timeout을 넘긴 OMR만 실패 복구 후보이며,
탐지는 read-only다.

복구는 후보 조회 결과를 그대로 신뢰하지 않는다. 각 Submission row를 잠근 뒤
현재 상태와 탐지 당시 상태, `source=omr_scan`, 탐지 당시 `updated_at` 버전,
현재 상태에 해당하는 cutoff를 한 번 더 모두 확인한다. 후보 조회 뒤 워커가
heartbeat를 남기거나 다음 상태로 진행해 이 중 하나라도 달라졌으면 그 실행은
skip하고, 다음 5분 실행이 새 상태와 버전으로 다시 판단한다. 따라서 늦게 row lock을
얻은 recovery가 살아 있는 worker 상태를 `FAILED`로 덮어쓰지 않는다.

`DONE`과 기존 `FAILED`는 이 recovery의 후보가 아니므로 변경하지 않는다. 동일한
EventBridge 실행이 반복되어도 첫 성공만 `meta.state_recovery`를 기록하고 후속 실행은
같은 Submission을 다시 전이하지 않는다. 실제 실패 복구는
`stuck:<status>_timeout`과 actor를 기록한다. 일반 재처리는 기존 retry lifecycle을
따른다. 단, 이미 학생이 확정되었고 답안이 아직 없는 복구 실패 제출에 정상 AI 결과가
늦게 도착하면 기존 콜백이 row lock 아래 답안을 저장하고 재채점을 진행할 수 있다.

학생을 확정하지 못한 시간초과 실패는 늦게 온 결과만으로 다시 열지 않는다.
교사가 명시적으로 재시도를 누르면 같은 제출에 새 인식 작업이 생긴다. 이전 작업은
재시도 직후 새 작업을 발행하기 전에도 답안·학생 매칭·성적을 바꿀 수 없다. 콜백은
제출 행 잠금 안에서 동일 학원과 제출의 최신 작업을 확인한다. 인식이 이미 저장되어
학생 확인을 기다리는 경우 중복 수신은 기존 답안과 교사 판단을 보존하고 종료된다.
이전 버전의 제출이 이미 학생 확인 상태여도 인식 결과와 기존 답안이 모두 없다면
첫 유효 결과를 저장할 수 있다.
늦은 답안 복구 명령도 같은 범위에서 최신 작업의 결과만 적용한다.
개별 재시도 API는 발행 후 저장된 제출 상태를 반환한다. 재시도 뒤에도 실패면
409와 원본 파일·제출 상태를 확인하라는 안내를 반환한다. 일괄 재시도도 실패한
항목을 시작 건수에서 제외하며, 재시도한 항목이 전부 실패하면 409를 반환한다.
일부만 실패하면 배치 응답에서 시작한 ordinal과 실패 ordinal을 각각 확인할 수 있다.
개별 재시도도 발행 준비에 실패하면 기존 실패 상태와 원본을 보존한다. 교사가 폐기했거나
교체된 답안지는 개별·일괄 재시도에서 원래 상태를 보존한다. 다시 채점하려는 경우 기존
새 접수 경로로 등록하면 이전 이력을 남긴 채 처리할 수 있다.
AI 워커 증설은 SQS 발행이 성공한 뒤 공용 큐 발행 경로에서 처리한다. OMR 접수·재시도는
답안지마다 별도로 EC2 상태를 다시 조회하지 않는다. 격리 development/preprod에서는
공용 발행 경로가 운영 ASG 증설을 건너뛴다.

단일정답 문항에서 워커가 강한 복수마킹을 `status=ok, marking=multi`로 보내더라도
정답과 완전히 일치하는 다중정답 키가 아니면 `ANSWER_SCORE_AMBIGUOUS`로 검토를
요구한다. 재채점은 DONE 제출을 `ANSWERS_READY`로 되돌리는 데서 끝나지 않고
`force_regrade`로 FINAL `ExamResult`, canonical `Result`/`ResultItem`, 진행도까지 실제
다시 계산한다.

스캔 시점에 정답표가 없거나 일부 객관식 정답이 비어 있어도 감지된 복수 번호와
`SubmissionAnswer`는 그대로 보존한다. 이때 점수를 추측해 확정하지 않고
`ANSWER_SCORE_AMBIGUOUS` 검토 상태를 유지한다. 교직원이 해당 시험의 객관식
정답표를 완성해 저장하면 같은 tenant의 제출을 재채점하며, 수동 수정되지 않은
OMR 답안의 점수 영향 여부를 다시 계산한다. 정확히 일치하는 복수 정답은 자동
검토를 해제하고 채점·학생 결과로 반영한다. 여전히 점수에 영향을 줄 수 있는
불일치, 학생 미식별, 정렬·문항 수 오류, 교사 수정·확정 건은 기존 검토·보존
규칙을 따른다. 정답표 저장 실패는 전체 트랜잭션을 취소하고 다시 시도할 수
있어야 한다. 검증은 정답표 후등록 후 일치 복수 답의 결과 생성과 불일치 복수
답의 검토 유지를 각각 확인한다.

판독 결과를 원본과 대조한 교직원은 학생이 연결되고 답안 판독 사유만 남은
OMR을 **이상 없음**으로 확정할 수 있다. `GET submissions/{id}/manual-edit/`의
`answer_review_version`을 같은 제출의 POST로 보낸다. 서버는 제출 잠금 아래
해당 버전과 검토 가능 상태를 재확인하며, 중복 답안지가 있으면 채택 흐름으로
넘긴다. 다른 변경이 먼저 저장됐으면 `409 OMR_ANSWER_REVIEW_CHANGED`를 반환해
최신 답안지를 다시 불러오게 한다. 확정은 원본 판독과 학생 배정을 보존하고,
검토를 해제한 뒤 기존 채점 경로를 호출한다. 빈칸은 0점이며 복수 선택은
정답표의 허용 조합과 정확히 일치할 때 정답이다. 실제 답안 수정에서 빈 문자열은
미응답으로 저장한다. 정답표가 미완성이면 설정이 끝날 때까지 채점을 보류한다.
검증은 `test_omr_tenant_realuse_flow.py`에서 확정·재요청·점수·원본 보존을,
[OMR 검토 화면 계약](https://github.com/guswls3028-art/academy-frontend/blob/main/docs/ASSESSMENT-OPERATIONS-WORKSPACE.md)에서
화면 동선을 다룬다.

## 대량 등록 작업과 진행 상태 계약

100장까지의 OMR 파일 선택은 브라우저 메모리가 아니라 서버의
`OmrUploadBatch`/`OmrUploadBatchItem`이 접수 상태의 정본이다.

1. 클라이언트가 시험·차시와 총 파일 수로 batch를 먼저 생성한다.
2. 서버는 `1..total_count` ordinal을 원자적으로 만들고, 클라이언트는 그 batch id와
   ordinal을 붙여 파일 전체를 한 multipart 요청으로 보낸다.
3. 각 ordinal은 별도 transaction에서 `Submission`에 연결된다. 원본 또는 중복 제출에
   연결된 ordinal은 item row를 먼저 잠근 뒤 파일 검증보다 앞서 no-op 처리한다.
   접수 상태와 관계없이 과거 ordinal의 재전송·늦은 오류·unique 충돌 복구가 기존
   SHA-256과 제출 연결을 바꾸지 않으며 워커도 중복 dispatch하지 않는다.
   같은 tenant·시험에서 다른 batch/ordinal로 동일 바이트가 다시 오면 SHA-256과 DB
   conditional unique constraint로 경합까지 직렬화하고 `duplicate`로 완료 처리한다.
   새 Submission/R2 object/worker dispatch를 만들지 않으며 파일명이 같아도 바이트가
   다르면 정상 신규 접수다.
   다만 연결된 제출이 `SUPERSEDED`이거나 `FAILED`와 명시적 폐기 표식
   (`meta.discarded` 객체 또는 기존 `discarded:` 오류 코드)을 함께 가지면,
   새 batch 접수 시 해당 item과 tenant·시험 범위의 Submission을 잠근 뒤 과거
   item을 `failed/submission_archived`로 표시해 unique 예약만 해제한다. 원본
   SHA-256, Submission 연결, R2 파일, 답안과 교사 결과 이력은 그대로 보존한다.
   새 batch는 새 Submission으로 정상 접수하며 이후 같은 파일은 새 활성 제출로
   중복 처리한다. 일반 worker 실패·처리 중·완료 제출의 중복 차단은 유지한다.
   동시 신규 접수는 기존 partial unique 제약으로 한 건만 수락한다. 충돌한 요청은
   자기 업로드만 정리하고 같은 잠금·범위·폐기 판정으로 활성 소유자를 재조회한다.
   그 사이 소유자도 폐기됐다면 과거 제출로 연결하지 않고 명시적 접수 실패와
   파일 재접수 경로를 남긴다. 교차 tenant·시험 연결은 재사용하지 않는다.
4. 요청 응답이 끊겨도 detail GET의 `pending_admission_ordinals`와
   `admission_failed_ordinals`로 미접수 파일만 다시 선택한다. 이미 성공한 ordinal은
   재전송하지 않는다. `SUPERSEDED` 또는 `FAILED`이면서 명시적 폐기 표식
   (`meta.discarded` 객체 또는 기존 `discarded:` 오류 코드)이 있는 제출은
   `failed_ordinals`와 `admission_failed_ordinals`에서 제외한다. retry API도 이 제출과
   중복 ordinal을 건너뛰며, 일반 worker 실패는 기존 원본으로 재시도한다.
   폐기·대체 항목과 교사 답안 이력은 그대로 보관한다.
5. batch 진행 상태는 기존 Submission/AI worker 상태를 집계한다. 파일 수신은
   `received`, AI 작업 중은 `processing`, OMR 처리 완료는 `completed`, 학생 확인 필요는
   `needs_identification`, 처리 실패는 `failed`로 서로 구분한다. 업로드 성공을 AI 완료로
   표시하지 않는다.

예약 해제 활성화(B)의 선행 조건은 원본·중복 ordinal 불변과 폐기 retry 제외를 갖춘
보호 단계(A)의 전량 배포다. 모든 API 인스턴스의 정확한 A revision과 이전 요청 종료를
운영 담당자가 확인한 뒤에만 B를 정상 rolling한다. A 이전 코드가 남아 있으면 B가
보관 상태로 바꾼 과거 ordinal을 재전송할 때 원본 연결이 훼손될 수 있다.
각 후보의 필수 CI와 같은 artifact의 격리 개발환경 batch HTTP 접수·폐기·재등록·
재조회·원본 보존·cleanup zero를 확인한다. 다른 readiness canary로 대체하지 않는다.
API 복구는 [운영 절차](../../scripts/v1/README.md)의 새 immutable 이미지
roll-forward만 사용하고, A 보호 코드는 이후 복구 소스에도 유지한다. 이는 구버전
이미지 직접 rollback 허가가 아니다. A 수준의 소스로 복구하면 원본은 보존되지만
재등록 동작은 다시 중복 처리될 수 있으므로 해당 흐름의 검증이 필요하다.

폐기 API → 새 batch 접수 → detail 재조회와 원본/교사 fact 보존은
`test_omr_readmission.py`, 실제 row lock·unique 충돌과 discard commit/rollback
경합은 `test_omr_readmission_concurrency_pg.py`가 검증한다. SQLite 기능 통과를
PostgreSQL 경합 증거로 대체하지 않는다.

`counts.completed`, `terminal`, `overall_status`는 기존 파일 접수·OMR 처리 계약을
유지한다. 따라서 혼합 시험은 객관식 인식이 끝나면 `overall_status=completed`이면서
서술형 교사 채점은 남을 수 있다. 목록·상세와 batch summary 응답에는 별도 필드를 추가한다.

| 필드 | 의미 |
|---|---|
| `grading_complete` | terminal이며 DONE 제출이 하나 이상 있고, 실패/학생 확인 대기가 없으며 그 DONE 제출 모두 현재 대표 결과의 최종 채점이 완료됨 |
| `grading_status` | 최종 채점 완료는 `completed`, 남은 서술형이 있으면 `subjective_pending`, 그 밖은 `pending` |
| `grading_counts` | 판독이 끝난 제출을 `completed`, `subjective_pending`, `manual_review_required`, `grading_pending`으로 구분한 개수 |
| `subjective_pending_ordinals` | 교사가 서술형 점수를 입력해야 하는 batch 내 ordinal 목록 |

상태는 tenant·시험·수강·attempt·submission 연결과 legacy FINAL을 함께 검증한다.
수동 검토 표시, 현재 대표 결과 누락, 다른 시험 연결은 최종 채점 완료가 아니다.
중복·교체된 ordinal은 기존 `duplicate`/`superseded` 개수에만 남고 새 채점 대상으로
세지 않으므로 이 항목들만 있는 batch는 `grading_complete=false`다. 기존 클라이언트의
필드는 제거하거나 의미를 변경하지 않으며, 최종 성적 완료 안내는 새 grading 필드를
사용해야 한다. 서술형 합산/문항별 입력의 보존과 재채점 정책은
[시험 채점](exam-grading.md)을 따른다.

Batch와 item에는 tenant, 생성 직원, 시험/차시/강의 id, 총수, ordinal, Submission 연결,
동일 파일 판정용 SHA-256, 안전한 실패 코드만 저장한다. 파일명, 학생 이름·전화번호, R2 raw key는 batch 모델이나
기본 batch 응답에 저장·노출하지 않는다. 실제 원본과 학생 매칭은 기존 tenant-scoped
Submission 계약을 그대로 사용한다.

생성 직원의 `Accept: application/json; view=omr-results` 요청에는 현재 대표 응시의
학생 이름·수강 ID와 객관식·서술형·총점·만점을 `items[].result`에 제공한다.
기본 호출, 미식별, 학생·시험·학원 연결 불일치, 교체·결시, 수동 검토 중에는 null이다.
조회는 private, no-store다. 같은 직원·시험·파일의 중복 접수는 existing_submission_id로
기존 결과를 참조하며 새 성적으로 세지 않는다. 정답표·문항이 없거나 객관식 검토가
필요한 경우 처리 대기 대신 review_reason으로 복구 경로를 알린다. 원본을 다시 올릴 필요가 없다.

서술형 미완료는 저장된 소계만 표시하고 총점은 null이다. missing_scores의 실제 문항 번호,
서술형 순번, 배점과 사유로 빠진 점수를 확인한다. 권한 있는 교직원이
`PATCH /api/v1/results/admin/exams/{id}/manual-grading/`에 submission_id, expected_version,
scores(빠진 문항 ID별 숫자)를 보내면 기존 채점표의 잠금·대상 검증·성적 확정·진도 처리를
같이 사용한다. 제출·결과·누락 문항 변경 및 중복 저장은 409, 빈 값·다른 문항·범위 밖 점수는
400으로 거절한다. 저장 실패는 전체 취소하며 새로 조회해서 복구한다. O/X 채점표에서
다른 문항을 저장할 때 기존 X의 부분 점수도 유지한다. 부분 점수를 0으로 고칠 때는 점수로 입력한다.
과거 성적은 자동 변경하지 않는다. `test_omr_essay_score_proposals.py`에서 부분 점수·0점,
최종 확정, 중복·이전 버전·정답표 누락, 기본 응답의 개인정보 차단을 검증한다.
화면 동선은 [OMR 작업과 결과](https://github.com/guswls3028-art/academy-frontend/blob/main/docs/OMR-BATCH-PROGRESS.md)를 따른다.
초기화·접수·목록·상세·재시도 응답의 `items`는 총수에 포함된 모든 ordinal을 순서대로
반환한다. 각 항목은 안정적인 `batch:ordinal` id, 접수/처리 상태, 같은 tenant·시험의
submission id, 안전한 접수 실패 사유를 제공한다. 다른 tenant·시험의 잘못된 연결은
내역과 집계 모두 실패로 표시하고 제출 id·상태·식별 메타를 노출하지 않는다. 기존 집계
필드는 유지하며 구버전 클라이언트는 추가 필드를 무시할 수 있다. 0바이트 파일은 저장·dispatch
전에 거부한다. Legacy 요청은 batch 생성 전 400, 예약된 batch는 그 ordinal만
`empty_file`로 실패 처리하고 정상 파일 접수는 유지한다. 올바른 파일을 같은 순번으로
재선택하면 원래 성공 항목을 중복 생성하지 않고 복구한다. 기존 사용자 데이터를 일괄 수정하지 않는다.
스캐너가 파일 형식을 일반 바이너리(`application/octet-stream`)로 보내도 지원 확장자와
파일 시작 바이트가 일치하면 실제 MIME으로 접수한다. PDF는 이 경우에도 한 페이지인지
확인하며, 묶음 PDF는 해당 순번을 한 장짜리 파일로 교체해 복구할 수 있다.
JPEG·PNG·TIFF로 표시된 파일도 접수 전에 지원 이미지의 시작 바이트를 확인한다.
지원 이미지로 시작하지 않는 파일은 R2 저장이나 작업 전송 없이 `invalid_file_content`로
처리한다. 예약된 작업에서는 해당 순번의 파일만 다시 선택할 수 있으며, legacy 요청은
batch 생성 전에 400을 반환한다. 시작 바이트가 맞는 파일의 전체 디코딩과 EXIF 방향
보정은 기존 워커에서 수행한다.
회귀 검증은 `test_exam_omr_batch_upload_pdf_guard.py`의 빈 파일→재접수, 100개 순번 보존,
혼합 처리 상태, tenant 격리 및 GET 무변경 사례를 따른다.
도입 전 item은 migration에서 tenant/exam scope만 backfill하고 기존 R2 원본을 다시 읽지
않으므로 hash는 빈 값으로 보존한다. rolling 배포 중 구버전 API가 만드는 item도 새
scope/hash 열을 모르므로 null일 수 있으며 conditional constraint 대상에서 제외된다. 신규
API는 세 값을 항상 채운다. 기존 제출·점수는 바꾸지 않으며 cross-batch 동일 파일 차단은
도입 후 신규 API로 접수되는 파일부터 적용한다.

파일을 R2에 올린 뒤 Submission metadata 저장, item 연결, dispatch 중 하나라도 실패해
DB transaction이 rollback되면 서버는 그 요청에서 생성한 exact object key만 즉시 보상
삭제한다. 보상 삭제 자체가 실패하면 원래 실패를 유지한 채 구조화 로그를 남긴다. 실패
item 전환도 row lock 아래에서 현재 상태를 다시 확인하며, 이미 `RECEIVED`와 Submission
연결이 확정된 item은 지우지 않는다. Legacy multipart는 sheet/session 해석까지 성공한
뒤에만 implicit batch를 만들므로 잘못된 sheet 요청이 pending batch를 남기지 않는다.

초기 접수 JSON의 선택 필드 `client_request_id`는 한 파일 선택 작업을 나타내는 UUID다.
서버는 같은 학원·생성 직원·요청 UUID에서 시험, 차시, 파일 총수가 일치하면
최초 요청과 재시도에 모두 `201` 및 같은 batch와 순번을 돌려준다. 초기 응답이
끊겨도 같은 UUID로 다시 요청하면 새 작업을 만들지 않는다. 같은 UUID의 시험·차시·
파일 총수가 바뀌면 `409`를 반환한다. 새로운 파일 선택 작업은 새 UUID를 사용한다.
필드를 생략한 기존 클라이언트는 종전처럼 요청마다 새 batch를 생성한다.
동시 재요청에서는 하나의 transaction만 batch와 순번 전체를 생성한다.

업로드 OpenAPI는 multipart의 legacy/durable 및 단일/다중 파일 형태를 `anyOf` 대안으로
명시한다. 둘 모두 `file` 또는 `files` 중 하나가 필수이며, durable 대안은 `batch_id`와
`item_ordinals`도 필수다. 각 대안은 미선언 필드를 거부하므로 durable 식별자 중 한쪽만
섞인 payload가 legacy 요청으로 오인되어 schema 검증을 통과하지 않는다.

목록과 상세 GET은 같은 tenant의 batch 생성 직원에게만 열리고 최근 7일 작업만 목록으로
복구한다. 이 GET들은 `completion_notice_claimed_at`을 포함해 어떤 값도 쓰지 않는다.
완료 알림 소유권은 별도 `claim-completion` POST가 batch row를 잠근 transaction 안에서
획득하며, terminal 이후 최초 호출만 `notify=true`, 이후 호출과 동시 탭은 `false`다.
처리 중 claim은 409로 실패한다. 이 알림은 OMR 처리 완료에 대한 것이므로 서술형 채점이
남아 있어도 terminal이면 claim할 수 있다. GET은 점수 확정이나 알림 claim을 실행하지
않고, 목록의 채점 상태는 batch별 반복 조회 대신 전체 대상 submission을 모아 조회한다.
혼합 시험의 처리 완료→서술형 0점 저장→최종 채점 완료, 읽기 무변경, 생성 직원/tenant/역할
격리, 목록 조회 수는 `test_mixed_omr_subjective_projection_pg.py`에서 회귀 검증한다.

재시도 POST는 요청된 ordinal만 처리한다. 원본 key가 남아 있는 실패 Submission은 기존
retry lifecycle로 다시 dispatch한다. Batch item을 ordinal 순으로 잠근 뒤 연결된 Submission을
id 순으로 함께 잠그고 최신 상태와 file key를 재확인하므로 worker callback이나 다른 admin
retry가 만든 새 상태를 stale 객체가 덮어쓰지 않는다. 잠금 뒤 전이 조건이 달라졌거나 lifecycle
전이가 거부되면 해당 ordinal은 `skipped_ordinals`로 반환하며 500이나 중복 dispatch를 만들지
않는다. 작업 발행 준비 중 예외가 발생하면 해당 항목의 전이만 되돌리고 기존 원본과 실패 상태를
유지한다. 나머지 항목은 계속 처리되며 실패한 항목은 원본을 다시 올리지 않고 재시도할 수 있다.
`test_omr_receipt_guards.py`는 한 항목의 발행 예외, 다른 항목의 정상 진행, 저장 상태 재조회와
이후 원본 재사용을 검증한다. 아직 파일을 받지 못했거나 admission 단계에서 실패한 ordinal은
`requires_file_ordinals`로 반환해 명시적 파일 재선택을 요구한다. 다른 tenant, 다른 생성 직원,
다른 시험 batch는 404/403으로 fail-closed 한다.

같은 시험 응시의 스캔 교체는 재시험이 아니다. 중복 후보를 채택하거나 명시적 덮어쓰기를
확정하면 대표 `ExamAttempt`의 id/index를 유지한 채 `submission_id`만 새 immutable 스캔
event로 다시 연결하고 `omr_scan_replacements`에 이전/신규 submission, actor, 시각, 사유를
남긴다. 그 뒤 이전 DONE 제출을 SUPERSEDED로 전환한다. 교직원이 같은 테넌트·시험·학생의
다른 스캔을 명시적으로 채택하면 새 스캔에서 답을 따로 편집하지 않았어도 그 답안으로
객관식과 문항 통계를 다시 계산한다. 같은 응시의 교사 서술형 점수, 명시적 총점 지정,
문항 복습 지정은 유지한다. 학생·학부모·교직원은 다시 조회할 때 같은 채점 결과를 본다.
중복 경고(409)에서 취소하면 기존 성적을 유지한다. 교체할 답안지가 불완전해 재채점할 수
없으면 두 채택 경로 모두 `409 OMR_REPLACEMENT_NOT_READY`와 누락 항목을 반환한다. 이때
대표 연결, 이전 스캔 상태와 성적 변경을 모두 되돌린다. 답안을 보완한 뒤 같은 화면에서
다시 채택할 수 있다. 이미 채택한 스캔을 답 변경 없이 다시
저장해도 채점 이력을 추가하지 않는다. 실제 재시험 횟수를 소비하지 않으며 기존 기록의
일괄 재채점은 수행하지 않는다.

아직 대표 응시가 없는 중복 스캔도 같은 보호를 받는다. 채택과 명시적 덮어쓰기에서
교체가 실패하면 기존 활성 스캔, 학생 연결과 편집 내용을 함께 되돌린다. 중복이 없는
학생 연결은 답안 인식 전에 저장할 수 있다. 채택 대상은 현재 학원의 시험 OMR로
한정하고, 폐기·대체된 답안은 `OMR_EDIT_RETIRED`, 화면에서 보낸
`expected_edit_revision`이 바뀌었으면 `OMR_EDIT_CHANGED`로 다시 확인하게 한다.
기존 호출은 버전을 생략해도 된다. 교사가 보낸 답안은 한 번 조회해 대조하고
달라진 문항만 저장한다. 채점 전 중복 선택, 충돌, 재시도와 조회 횟수는
`test_omr_tenant_realuse_flow.py`에서 검증한다.

학생 정정으로 응시 번호에 빈자리가 생겨도 차시 성적 API의
`attempts[].is_initial_grade`는 최초 정규 성적을 가리킨다. 기존 번호는 보존하고
클리닉 연결이 사라져도 보충 기록의 출처는 유지한다. 성적 알림톡 미리보기에서
같은 성적을 가상의 1차로 중복 표시하지 않도록 한다.
`test_session_scores_roster_scope.py`에서 재조회한 점수, 출처와 순번을 검증한다.

시험 제출 목록의 각 행은 읽기 전용 `archived` boolean을 제공한다. `SUPERSEDED` 또는
`FAILED`이면서 기존 공식 폐기 표식인 `error_message`의 `discarded:` 접두사가 있는 행만
true다. 일반 인식 실패와 식별 대기, 다시 처리 중인 접수는 false이며, 과거 review flag나
discard metadata만으로 활성 접수를 숨기지 않는다. 일반 목록은 이력 행을 그대로 반환하고
`review_issues=1`은 기존과 같이 비활성 행을 제외한다. 클라이언트는 이력을 보존하되 현재
검토 건수와 편집 대상에서 `archived=true`를 제외할 수 있다. 새 필드는 tenant/교직원
권한, 원본·답안·검토 기록과 점수, 기존 필드의 의미를 변경하지 않는다. 필드가 없는 구버전
응답은 활성 상태로 취급해 rolling 배포 중 실제 실패를 숨기지 않는다. 일반 실패/폐기/
대체/재처리 구분과 이력 보존은 `test_security_regression.py`에서 검증한다.

## 문항 구성

| 문항 수 | 컬럼 분할 |
|---------|----------|
| 1~20 | 1컬럼 |
| 21~40 | 2컬럼 (균등 분할) |
| 41~60 | 3컬럼 (균등 분할) |

서술형은 최대 20문항의 별도 영역이며 각 번호에 작성칸을 제공한다. 학생이 적은 답안은
객관식 워커 인식과 자동판정에서 제외한다. 교사 배점 마킹은 별도 검증 후 자동 확정하거나 검토 대기로 남긴다.
객관식 전용 시험의 선택적 서술형 작성 공간은 채점에 포함하지 않는다.

## 프론트엔드 연동

### 성적 탭
- `/admin/lectures/{lectureId}/sessions/{sessionId}/scores`: OMR 스캔 등록 주 동선
- `SessionOmrUploadAction.tsx`: 시험 선택 + 스캔 업로드 모달

### 시험 탭
- `ExamPolicyPanel.tsx`: 답안 등록 후 "OMR 답안지 출력" 버튼 자동 노출
- `ExamSubmissionsPanel.tsx`: 제출 목록/파일 확인. 스캔 등록은 성적 탭으로 이동.
- `ExamBulkActionsPanel.tsx`: 재채점 실행. 스캔 등록은 성적 탭으로 이동.
- 시험별 현행 preview/PDF API를 사용해 인식 좌표가 보장된 답안지만 생성
- 미리보기와 PDF는 같은 테넌트 로고 원본을 사용한다. 업로드 로고는 미리보기의 서명 URL과 동일한 Admin 버킷 원본 키를 PDF 렌더러가 직접 읽고, 원본이 없을 때만 테넌트 정적 로고와 기본 로고 순서로 대체한다.

### 도구 탭
- `/admin/tools/omr`: OMR 생성기 (독립 도구)
- 시험명/강의명/차시명/문항수 설정 → 미리보기 → 인쇄

### 생성 요청 파라미터
```
{
  "exam_title": "시험명",
  "lecture_name": "강의명",
  "session_name": "차시명",
  "mc_count": 30,
  "essay_count": 0,
  "choice_question_numbers": [1, 3],
  "essay_question_numbers": [2],
  "n_choices": 5,
  "include_optional_essay_area": false
}
```

`include_optional_essay_area`를 생략하면 기존처럼 표시를 우선한다. 실제 서술형 문항이 있으면 이 값과 무관하게 답안 영역을 항상 표시한다.

HTML 미리보기와 PDF 다운로드는 동일한 테넌트 로고 우선순위를 사용한다. 업로드된
HTTPS 로고를 PDF 서버가 가져오지 못하면 `renderer/logos/{tenant.code}.png`로
폴백하고, 그것도 없을 때만 OMR 기본 로고를 쓴다. `godmin.png`는 프론트의
`public/tenants/godmin/logo.png`와 같은 바이트 자산으로 봉인되어 미리보기의
`min.t` 로고와 다운로드 PDF가 달라지지 않는다.
이동휘원소(`movementhui`)의 기본 로고 경로 `/tenants/movementhui/logo.png`는
남색 배경이 이미지에 포함되어 있으므로, OMR 미리보기와 PDF에서는 같은 배경 없는
인쇄용 벡터 로고를 사용한다. 흰 답안지에서 글자가 읽히도록 남색 글자와 짙은 금색
궤도를 쓴다. 테넌트가 별도로 업로드한 로고 키나 다른 로고 URL은 그대로 우선하며,
인쇄용 대체는 기본 로고 또는 로고 미설정에만 적용된다. 로고는 출력 장식으로,
OMR 좌표·답안·채점 데이터에 영향을 주지 않는다. 미리보기 실패 시 재요청하고
PDF 생성 실패 시 기존 다운로드 오류를 반환한다. 시험 연결과 독립 도구 양쪽의
HTML·PDF 출력 및 사용자 업로드 우선순위를 회귀 검사한다.

기존 공개 `/omr-sheet`·`/omr-sheet.html`은 더 이상 별도 답안지를 렌더링하지 않고 인증된 `/admin/tools/omr` 생성기로 이동한다. 정적 HTML 복제본은 최신 좌표 계약과 분리될 수 있으므로 인쇄·인식 입력으로 사용하지 않는다.

## API 엔드포인트

| Method | Path | 설명 | 상태 |
|--------|------|------|------|
| GET | `/exams/{id}/omr/defaults/` | OMR 기본값(시험명, 문항수 등) 조회 | **현행** |
| POST | `/exams/{id}/omr/preview/` | OMR 미리보기 렌더링 | **현행** |
| POST | `/exams/{id}/omr/pdf/` | OMR PDF 생성·다운로드 | **현행** |
| POST | `/exams/{id}/generate-omr/` | OMR 메타 + URL 반환 | ⚠️ **deprecated** |
| GET | `/assets/omr/objective/meta/` | 좌표 메타 조회 | 현행 |
| POST | `/submissions/exams/{id}/omr/batch/` | 스캔 파일 일괄 업로드 | 현행 |
| POST | `/submissions/exams/{id}/omr/batches/` | 총수·차시를 고정한 durable batch/ordinal 생성 | 현행 |
| GET | `/submissions/omr/batches/` | 로그인 직원의 최근 7일 batch 목록(완전 read-only) | 현행 |
| GET | `/submissions/omr/batches/{batch_id}/` | batch 접수/AI 처리 집계와 순번별 내역(완전 read-only) | 현행 |
| POST | `/submissions/omr/batches/{batch_id}/retry/` | 실패 또는 미접수 ordinal만 재시도 | 현행 |
| POST | `/submissions/omr/batches/{batch_id}/claim-completion/` | terminal 완료 알림 1회 소유권 획득 | 현행 |
| GET | `/results/admin/exams/{id}/result-import/template/` | 학생·문항이 채워진 결과 입력 엑셀 다운로드 | 현행 |
| POST | `/results/admin/exams/{id}/result-import/` | 엑셀 미리검증, `apply=true`일 때 결과 반영 | 현행 |

## 버전 이력

| 버전 | 날짜 | 변경 |
|------|------|------|
| v17.4 | 2026-09-07 | 5분 stale recovery가 탐지 후 worker heartbeat/상태 전이를 덮지 않도록 row lock 획득 시 상태·source·상태별 cutoff·탐지 `updated_at` 버전을 모두 재검사. DONE/FAILED 불변과 반복 실행 멱등성을 PostgreSQL barrier 및 command 회귀로 고정. |
| v17.3 | 2026-09-07 | 종료된 시험의 종이 OMR도 교사가 미식별 학생을 확정하고 재채점할 수 있도록 온라인 응시 시간창과 사후 OMR 채점 경계를 분리. 학생 온라인 응시 시간, tenant, 대상자, 재응시, 중복 보호는 유지하고 예상 밖 재채점 실패는 원자 rollback과 운영 로그 및 재시도 가능한 안내를 제공. |
| v17.2 | 2026-08-30 | 이미 연결된 fuzzy match를 답안 변경 없이 현재 학생으로 확정하는 OMR 검토 동작을 추가. 객관식 전용 수기 결과가 OMR의 학생·문항·답안·정오·점수와 완전히 같을 때만 기존 attempt를 원자적으로 연결하며, 불일치·혼합형은 기존 재응시 보호로 fail-closed. |
| v17.1 | 2026-08-30 | OMR의 미사용 0~999 숫자 버블을 제거하고 모든 비객관식 문항을 번호가 붙은 서술형 빈 작성칸으로 통일. 종이 OMR AI 인식·자동판정은 객관식만 수행하며 기존 답안키/성적 데이터와 온라인 숫자 단답 자동채점은 유지. |
| v17 | 2026-08-27 | 1~100장 OMR 접수를 durable batch/ordinal로 먼저 만들고 기존 Submission/AI worker 상태를 집계. 모달 종료·SPA 이동·새로고침 뒤에도 접수/처리/완료/식별필요/실패를 복구하며, 성공 ordinal 중복 생성 없이 미접수·실패 ordinal만 재시도. GET은 read-only이고 별도 row-lock POST만 완료 알림을 정확히 1회 claim. batch 계약에는 파일명·학생 PII·raw key를 저장하거나 응답하지 않음. |
| v16.9 | 2026-08-22 | OMR 결과 콜백에서 HTTP 전용 DRF import를 지연해 AI 워커 전용 이미지에서도 답안 반영이 완료되도록 복구. 콜백 지연 중 상태 복구가 `stuck:*_timeout`으로 표시한 제출은 저장된 DONE 답안이 있고 기존 답안이 없을 때만 재개. 자동 채점이 문항별 `ResultFact`를 원자적으로 저장하고 수동 검토 불필요 OMR을 `FINAL`로 확정해 점수·문항 통계·수업 분석이 함께 보이도록 보장. DRF 없는 결과 매퍼 import를 테스트와 이미지 빌드에서 차단 게이트로 검증. |
| v16.8 | 2026-08-22 | OMR PDF 원격 로고 조회 실패 시 godmin의 정적 테넌트 로고로 폴백해 HTML 미리보기와 다운로드 표지를 일치시킴. |
| v16.7 | 2026-08-14 | 레거시 생성 API도 `Exam.tenant` 소유권, 명시적 0문항, 필드별 400 검증 계약을 유지하고 세션 없는 템플릿을 지원. 좌표 메타와 자산 목록의 잘못된 숫자 쿼리도 필드별 400으로 거부. |
| v16.6 | 2026-07-22 | 전체 문항 수와 문항별 객관식/단답형 유형을 저장. 임의 혼합 순서를 실제 번호로 PDF/HTML/좌표 메타/워커 payload/채점에 전달하고 기존 앞-객관식/뒤-단답형 시험은 자동 호환. |
| v16.5 | 2026-07-22 | OMR을 쓰지 않는 혼합형 시험도 기존 X 표시 채점표 또는 전용 양식으로 학생별 문항 정오를 미리검증 후 일괄 반영. 학생/문항 번호 기반 매칭, tenant/roster 경계, 원자적 저장과 변경 fact 기록 추가. |
| v16.4 | 2026-07-20 | 0~999 숫자 단답을 백·십·일 자리 버블로 출력·인식하고 정답키와 대조해 자동 채점. 일반 서술형과 표시용 단답 공간은 자동 인식에서 제외. 학생 온라인 답안도 같은 범위로 제한·정규화. |
| v16.3 | 2026-07-20 | 객관식-only의 표시용 단답형 공간을 선택 가능하게 하고 41문항 이상은 자동 숨김. 단답형-only 20문항 생성 지원. 표시 옵션은 인식/채점 계약과 분리. 좌표가 분기된 공개 정적 생성기는 현행 관리자 생성기로 수렴. |
| v16.2 | 2026-07-09 | OMR 사용자 출력물과 UI 표시명을 `단답형`으로 정리. 내부 `essay_count` 계약은 호환을 위해 유지. |
| v16.1 | 2026-06-02 | 객관식 전용 OMR에 표시용 작성 공간을 렌더링하되, 계약/워커 payload/채점은 `essay_count=0`을 유지하도록 명시. |
| v16 | 2026-06-02 | `OMRSheetContract`를 런타임 SSOT로 승격. payload, 문서 기본값, 답안 저장, recognition fact, grading readiness가 같은 객관식/단답형 계약을 공유. |
| v15.1 | 2026-05-26 | 차시 성적 화면 OMR 등록을 주 동선으로 고정. 시험 선택/업로드/보정 UX와 `SessionEnrollment` roster 기준 채점 정책을 SSOT에 명시. |
| v14 | 2026-04 | reportlab 기반 `pdf_renderer.py`로 재구현. `/omr/defaults/`, `/omr/preview/`, `/omr/pdf/` 3종 엔드포인트 추가. `generate-omr/`은 deprecated. |
| v7 | 2026-03-19 | HTML SSOT 기반 전면 재설계. 기존 v245_final.py 삭제. |
| v245_final | ~ 2026-03-18 | 구 reportlab 기반 PDF 렌더러 (삭제됨) |

## 채점된 종이의 학생 귀속 정정

교사가 기존 OMR 검토의 학생 선택을 잘못된 A에서 같은 테넌트·시험의 적격 B로
바꾸면, 이미 채점된 종이의 `ExamAttempt`는 같은 제출 ID를 유지하면서 현재
학생 귀속을 정정한다. 학생 변경만 저장한 경우 객관식·문항·서술형·총점의 교사
수정과 복습 표시를 그대로 옮긴다. 답안도 함께 바꾼 경우 기존 재채점 정책을
적용한다. 온라인 제출의 학생 귀속 변경에는 이 예외를 적용하지 않는다.
검토 화면이 답안을 전부 다시 전송해도 저장된 값과 실제로 다른 답안만 변경으로
판정한다. API의 `updated` 처리 개수는 유지하며 감사 메타의
`changed_answers_count`와 명시적 채점 문맥으로 동일 내용 재전송을 구분한다.
정답키 변경 등 별도 재채점은 이 보존 문맥을 자동으로 상속하지 않는다.

정정 전에 `ResultFact(source=omr_reassignment, question_id=0)`에 원/대상 학생,
응시 차수, 대표 여부, 교사·시각, 원 점수·문항·메타 스냅샷을 추가한다. 과거
Fact는 수정하거나 삭제하지 않는다. `ExamAttempt.current_fact_after_id` 이전의
Fact는 감사 조회에 남고, 현재 통계·수기 채점·대표 복원에는 `ResultFact.current()`로
현재 귀속과 cutoff 이후 Fact만 사용한다. 새 귀속의 Fact는 원 Fact ID·원 시각·
교사 provenance를 보존하며 추가된다. A→B→A에서도 이전 사실이 다시 집계되지
않으며, 이미 소비된 수기 0점 placeholder가 새 교사 총점으로 부활하지 않는다.

A의 현재 Result가 해당 종이를 가리키면 남은 유효 일반 응시의 대표 스냅샷으로
복원하고, 남은 성적이 없으면 현재 Result/ResultItem만 제거해 미채점으로 돌린다.
A의 대표가 이미 별도 교사 성적이면 그대로 보존한다. B의 별도 수동·승인 성적은
자동 병합하거나 대체하지 않는다. 재응시 정책과 횟수를 넘으면 기존
`409 OMR_ATTEMPT_CONFLICT`로 전체 작업을 되돌리고, 교사는 올바른 대상을 다시
선택해 저장할 수 있다. 이 작업에 별도 성적 대체 확인 UI는 포함하지 않는다.

최초 성적은 숫자 차수 1 고정 대신 현재 귀속의 가장 이른 일반 응시로 판정한다.
클리닉 재시도는 최초 성적·석차·일반 응시 한도에 포함하지 않으며, 기존 차수와
클리닉 이력은 바꾸지 않는다. 빈 A의 응시 기회를 복구하고 양쪽 학생의 현재
성적·차시/강의 진척을 동기 갱신한다. 시험→차시→제출 잠금 안에서 양쪽 학생과
결과를 잠그며, 충돌·중간 오류·진척 갱신 실패는 학생 연결·답안·매칭·성적·
감사 Fact를 함께 rollback한다. 기존 운영 데이터의 일괄 재배정/삭제는 없다.

보호 단계(A)는 expand migration `results.0022`와 호환 reader를 먼저 적용하며
정정 쓰기의 기본값은 false다. 모든 API/AI/Tools reader와 writer가 cutoff/최초
일반 응시 계약을 읽는 정확한 A 이상 revision으로 수렴하고, A 이전 요청·작업이
종료됐다는 확인 후에만 단계(B)를 병합·배포한다. B에서는
`OMR_SCORED_REASSIGNMENT_ENABLED`의 API/독립 worker 기본값이 모두 true다.
같은 B immutable artifact를 격리 개발환경에서 활성 상태로 실검증하고 preprod와
임시 인스턴스 종료 확인을 거쳐 정상 rolling한다. 운영 환경에 명시 override가
없는지 배포 직전에 다시 확인하고, false override가 있으면 기본값 변경만으로
활성화됐다고 판단하지 않는다. 명시적 `false`/`0`은 정정 쓰기를 끄는 옵션으로 유지한다.
A false와 B true의 혼재는 모든 실행 주체가 A 이상 호환 버전일 때만 허용한다.
별도 운영 SSM 쓰기나 추가 활성화 workflow는 필요하지 않으며 기존 배포 잠금과
승인·검증 경계를 유지한다. 비활성 상태의 충돌 응답은 정상 기능 검증 완료가 아니다.
실제 B runtime의 effective true와 학생 정정→재조회→양쪽 역할/통계→cleanup까지
확인해야 완료다. 활성화 후에는 쓰기만 끌 수 있고 과거 cutoff를 무시하는 이미지로
rollback하지 않는다. 현재 HOLD와 다른 OMR 단계 배포 순서는 그대로 유지한다.

설정은 API `apps/api/config/settings/base.py`와 독립 worker 설정
`apps/api/config/settings/worker.py`가 같은 환경 변수·단계 B 기본 true를 읽는다.
환경 전달은 운영 `/academy/api/env`와 `/academy/workers/env`, 격리 개발
`/academy/api/development/env`와 `/academy/workers/development/env`의 기존
버전 고정 배포 경계를 사용한다. 개발 전용 opt-in은
[persistent-development-runtime.md](../operations/persistent-development-runtime.md)가 소유한다.
운영 설정 변경은 기존 공유 잠금·정확한 source/manifest·승인된 배포 경로에서
수행하며 이 기능의 배포만으로 기존 HOLD가 해제되지는 않는다.

호환성 확인 대상은 교사/학생/학부모 API(현재 성적·최초 성적·응시 한도·통계),
AI OMR 콜백/채점 writer, Tools의 성적·문항 통계 내보내기 reader, 같은 결과·진척
서비스를 실행하는 관리 명령/예약 작업이다. API 인스턴스 전부와 해당 worker의
실제 digest/source를 확인하고, 이전 코드로 시작한 요청·작업이 종료된 뒤 같은
artifact의 정정 쓰기를 켠다. 단일 인스턴스 health만으로 이 조건을 대신하지 않는다.
첫 정정 후 장애가 나면 flag를 내려 새 정정만 멈추고 호환 reader를 유지한 채
수정 후보로 전진한다. 이미 쌓인 cutoff/감사 Fact를 제거하거나 예전 이미지로
되돌리지 않는다. 최초 호환 단계는 archived 재접수 기능을 포함하지 않으며,
재접수는 별도 단계의 모든 기존 worker 수렴·in-flight 종료 조건을 통과해야 한다.

검증: `results/tests/test_omr_reassignment.py`(정상 정정/되돌리기, 교사 점수·원본,
기존 성적 충돌 후 재선택, 중간 실패 rollback, 클리닉 최초성적 제외),
`test_omr_reassignment_pg.py`(실제 PostgreSQL 잠금 대기, commit/rollback 뒤 정정).
실환경의 정확한 revision·활성화·격리 QA 증거는 배포 담당의 별도 릴리스 기록이
소유한다. 채점 일반 정책은 [exam-grading.md](exam-grading.md)를 따른다.

## 서술형 여러 쪽 조립 Beta

학원 교직원은 저장된 서술형 포함 시험에서 시험별 PDF 요청에 packet_pages(2~4),
copies(1~30)를 지정한다. 생략 시 한 장 규칙이 유지된다. 각 부의 첫 장은 기존
판독지이고 뒤는 교사가 원본으로 확인하는 서술형 추가 용지다. 인쇄 번호에는
학생 정보가 없다. 학원·시험·저장된 문항 구성·부·쪽에 결합한 번호로, 학생 식별은
첫 장의 기존 매칭과 교직원 검토가 담당한다. 인쇄된 한 부를 복사해서 배부하지 않는다.

교직원은 스캔본을 브라우저에서 조립해 등록한다. 명시적 배치의 packet_fronts는
파일 순서대로 첫 장 번호 또는 일반 파일용 빈 값이다. 서버가 인쇄 범위와 쪽수를
검사하고 원본 조립 PDF를 한 제출로 저장한다. 재시도 및 회전 재판독도 현재 문항
구성과 대조한다. AI worker는 A4 PDF의 모든 쪽을 순서대로 검사하고 첫 장만 기존
판독기로 넘긴다. 넓은 영역에서 QR을 읽지 못하면 인쇄 위치의 정사각형 영역만
다른 해상도와 평활화로 다시 읽는다. 모든 쪽의 번호가 발급된 순서와 일치해야 한다.
판독 가능한 묶음이 일반 한 장으로 들어오면 거절한다. 잘리거나
불분명한 번호는 식별이 불가능하므로 스캔 목록에서 쪽수를 다시 대조한다. 오조립은
새 스캔으로 보완하고 변경된 시험은 현재 구성으로 재인쇄한다. 원본 검토에서 추가 쪽
서술형을 직접 확인한다. 식별 번호는 권한이나 답안 내용의 진위를 증명하지 않는다.

검증은 `tests/omr/test_packet.py`의 인쇄·접수·재시도·문항 변경,
서로 다른 부의 혼입·역순·누락과 일반 한 장의 경계 검사로 수행한다.

## 본인 원본 공개

교직원이 답안 상세에서 해당 학생과 모든 쪽을 직접 대조한 뒤 명시적으로 결정한다.
기본 비공개다. 학원 내 시험·수강·초기 대표 응시·학생·제출이 모두 일치하고 채점이
완료된 원본만 지원한다. 결과당 마지막 검토자·시각·결정·버전과 검토 범위의 지문을
저장한다. 원본 파일과 채점 사실은 수정하지 않는다. 회전 재판독은 서버에 기록한
동일 학원·시험의 원본 계보를 검증한다. 이전 형식 파일 경로나 소유자가 불명확한
자료는 제공하지 않는다.

학생은 본인 계정의 유효한 수강과 기존 성적·정답 공개 조건을 만족해야 한다. 보호자,
대리 보기, 공개 전, 채점 미확정, 다른 응시와 정정된 귀속에는 스캔을 주지 않는다.
정답 비공개 등 일시적인 조건이 풀리면 유효한 공개 결정이 다시 적용된다. 영구히
중단하려면 교직원이 공개를 철회한다. 매 쪽 조회에서 권한과 버전을 읽기 전후에
대조하고 최대 10MB 입력, 단일 이미지 또는 검증된 쪽수의 PDF만 처리한다. 파일 주소나
내장 데이터 없이 보이는 면만 이미지로 반환하고 저장을 금지한다. 철회 후 재공개해도
이전 요청은 무효다. 전달이 끝난 픽셀이나 사용자가 저장한 사본은 회수할 수 없다.

동시 수정 시 최신 상태를 다시 확인한다. 읽기 실패 시 원본을 확인하고 재시도한다.
검증은 `apps/domains/results/tests/test_scan_publication.py`의 최초 공개·철회,
다른 계정·학원 키·재배정·답안 비공개·메타데이터 제거 검사로 수행한다.
