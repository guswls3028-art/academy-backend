# 선생앱 커뮤니티 개편 SSOT 설계문서

> **Version:** V1.1.1
> **Status:** ACTIVE (설계 확정, 구현 착수 전)
> **Last Updated:** 2026-03-19

---

## 1. 목적

선생앱 커뮤니티 영역은 다음 역할을 담당한다:
- 학생 대상 공지 전달
- 강의/차시 단위 소통
- 자료 배포
- 질문 답변
- 상담 요청 처리

### 1-1. 현재 문제 (확인된 사실)

| # | 문제 | 코드 확인 결과 | 심각도 |
|---|------|---------------|--------|
| 1 | 게시 대상(scope)과 조회(view)가 혼재 | `CommunityScopeContext`가 scope를 하나로 관리. 좌측 트리가 조회/게시 겸용 | 구조적 |
| 2 | 읽기 화면에서 에디터 UI 노출 | Board/Materials 상세에서 `RichTextEditor`가 항상 렌더됨 (readOnly 미사용) | UX 혼란 |
| 3 | raw HTML 사용자 노출 | `stripHtml()` 유틸 존재하나 일부 컨텍스트에서 미적용. `<p>` 태그 직접 노출 | 버그 |
| 4 | 공지/게시판/자료실이 동일 UI 틀 | Board/Materials가 거의 동일 코드. 도메인 특성 사라짐 | UX |
| 5 | 정보 위계 약함 | 대상 배지, 상태 배지, 카드 경계, 강조가 부족 | 디자인 |

### 1-2. 개편 목표

1. 게시 대상(scope)을 명확히 모델링, 조회(view)와 분리
2. 읽기/편집 책임 분리
3. 선생앱은 **업무형 SNS UX**, 학생앱은 **소비형 UX**로 분리
4. 데이터 1:1 매핑 유지
5. 운영 데이터 보호 (기존 데이터 의미 불변)

---

## 2. 핵심 개념 정렬

### 2-1. 게시 대상 (Scope)

커뮤니티 글은 반드시 하나의 게시 대상을 가진다.

| scope_type | 대상 | 의미 |
|-----------|------|------|
| `global` | 테넌트 소속 학생 전체 | 전체 대상 |
| `lecture` | 특정 강의 소속 학생 | 강의 대상 |
| `session` | 특정 강의의 특정 차시 소속 학생 | 차시 대상 |

### 2-2. 조회 필터 (View)

조회는 게시 대상과 다르다. 관리자가 어떤 범위의 글을 보는지를 뜻한다.

| 조회 필터 | 의미 |
|----------|------|
| 전체 보기 | 모든 글 모아보기 (scope 무관) |
| 전체 대상만 | global scope 글만 |
| 강의별 보기 | 특정 강의 관련 글만 |
| 차시별 보기 | 특정 차시 관련 글만 |

**절대 규칙:** scope와 view는 혼용되면 안 된다.

### 2-3. 용어 SSOT

"전체"라는 단어가 충돌하므로 분리한다.

| 금지 | 권장 |
|------|------|
| "전체" = 전체 학생 대상 | **전체 대상** |
| "전체" = 모든 글 모아보기 | **전체 보기** |
| 둘 다 "전체"로 부르는 것 | 명확히 분리 |

---

## 3. 엔티티 모델 SSOT

### 3-1. 현재 백엔드 모델 (변경 없음, 해석만 정리)

현재 모델은 이미 scope 개념을 지원한다. 변경이 아닌 **해석 정리**가 필요하다.

**PostEntity** (기존 유지):
```
id, tenant_id, post_type, title, content,
created_by, author_display_name, author_role,
is_urgent, created_at
```

**ScopeNode** (기존 유지):
```
id, tenant_id, level (COURSE|SESSION),
lecture_id, session_id, parent_id
```

**PostMapping** (기존 유지):
```
post_id, node_id (M:N)
```

### 3-2. Scope 해석 규칙 (SSOT)

| 상태 | scope_type 해석 |
|------|----------------|
| PostMapping 없음 (mappings 비어있음) | `global` — 전체 대상 |
| PostMapping → COURSE node | `lecture` — 강의 대상 |
| PostMapping → SESSION node | `session` — 차시 대상 |

### 3-3. Scope 무결성 규칙

| scope_type | lecture_id | session_id | 유효 |
|-----------|-----------|-----------|------|
| global | null | null | O |
| lecture | not null | null | O |
| session | not null | not null | O |
| session | null | not null | **X — 금지** |
| lecture | not null | not null | **X — 금지** |
| global | not null | any | **X — 금지** |

**현재 상태:** 백엔드의 `CommunityService.create_post()`가 `node_ids`를 받아 매핑 생성. 무결성 검증은 ScopeNode의 unique constraint `(tenant, lecture, session)`으로 간접 보장. 추가 validation 불필요 — 기존 구조로 충분.

---

## 4. Audience Resolution SSOT

학생이 어떤 글을 볼 수 있는지는 글의 scope로 계산한다.

### 4-1. 현재 백엔드 로직 (변경 없음)

```python
# 현재 views.py 구현 (정확히 이 로직)
# 1. global (mappings 없음) → 테넌트 소속 학생 전체 노출
# 2. lecture/session (mappings 있음) → 해당 강의 수강생만 노출
enrolled_lecture_ids = Enrollment.filter(student=student, status="ACTIVE")
visible_node_ids = ScopeNode.filter(lecture_id__in=enrolled_lecture_ids)
scoped_post_ids = PostMapping.filter(node_id__in=visible_node_ids)
qs.filter(Q(mappings__isnull=True) | Q(id__in=scoped_post_ids))
```

### 4-2. 타입별 가시성 규칙

| post_type | global (mappings 없음) | scoped (mappings 있음) |
|-----------|----------------------|----------------------|
| notice | 전체 학생 | 수강생만 |
| board | 전체 학생 | 수강생만 |
| materials | 전체 학생 | 수강생만 |
| qna | 전체 학생 | 작성자 본인만 |
| counsel | 작성자 본인만 | 작성자 본인만 |

### 4-3. 핵심 원칙

같은 scope면, 공지든 자료실이든 게시판이든 **같은 학생 노출 결과**가 나와야 한다.
이것이 선생앱↔학생앱 1:1 매핑의 핵심이다.

---

## 5. 커뮤니티 타입별 목적 정의

### 5-1. 공지사항 (notice)
- **목적:** 공적 전달, 운영 안내, 시험 일정, 휴강/보강, 필독 전달
- **특징:** 중요도 높음, 상단 고정 가능, 읽기 중심, 댓글 optional
- **핵심 정보:** 제목, 대상 배지, 중요 배지, 고정 여부, 작성일, 읽음 수

### 5-2. 게시판 (board)
- **목적:** 자유 소통, 수업 관련 커뮤니티, 가벼운 글
- **특징:** 댓글 중심, 카드형 피드, 최근 활동 중요
- **핵심 정보:** 작성자 아바타, 제목, excerpt, 대상 배지, 댓글 수, 최근 활동

### 5-3. 자료실 (materials)
- **목적:** 파일/자료 배포
- **특징:** 첨부파일이 중심, 본문은 보조
- **핵심 정보:** 제목, 파일 수, 파일명/확장자/크기, 대상 배지, 업로드 일시

### 5-4. QnA (qna)
- **목적:** 학생 질문 → 선생 답변
- **특징:** 상태 중요, 질문-답변 타임라인, 이전 질문 이력 필요, 처리 중심
- **핵심 정보:** 학생명, 상태 배지(답변대기/완료), 질문 시간, 강의/차시

#### 박철T 홈페이지와 교직원 질문 건수

- `GET /api/v1/core/landing/public/`는 요청에서 확인한 학원 코드가 `tchul`이고
  홈페이지가 게시된 경우 응답 최상위에 `qna_total`을 제공한다. 학원이나 기간을
  쿼리로 바꿀 수 없다. 같은 학원의 삭제되지 않은 학생이 작성한
  `post_type=qna`, `author_role=student`, `status=published` 글을 전 기간에 걸쳐
  한 건씩 센다. 예약 시각이 지나지 않은 글과 플랫폼 지원 문의는 제외한다.
  답변 수, 수강 상태, 강의 연결 여부는 질문 건수에 영향을 주지 않는다.
  학생·답변·질문 정보는 공개하지 않는다. 게시 설정에는 집계 값을 저장하지 않는다.
  집계 조회에 실패하면 로그를 남기고 이 필드만 생략한다. 다음 조회에서 다시 집계한다.
- 교직원은 `GET /api/v1/community/admin/posts/?post_type=qna`에
  `qna_filter=all|pending|resolved`를 지정해 전체, 답변 대기, 답변 완료를 선택한다.
  같은 학원의 댓글이 하나라도 있으면 완료다. 응답의 `qna_counts`에는 검색과
  답변 상태 필터를 적용하기 전 교직원 조회 범위의 `all`, `pending`, `resolved`가 담긴다.
  학부모 작성 글, 임시저장 등 기존 관리 대상도 포함하므로 홈페이지 수치와 다를 수 있다.
  `count`는 필터와 검색을 적용한 전체 건수이고 `results`는 최신순 한 페이지다.
  `page`는 1부터 시작하고 `page_size`는 최대 100이다. `q`는 기존 검색 항목과
  같은 학원의 학생 이름 및 연결된 강의명을 검색한다. 잘못된 필터나 다른 게시판에서의
  필터 요청은 400으로 거절한다. 필터를 생략하면 기존 검색 범위와 응답을 유지한다.
- `apps/domains/community/tests/test_qna_totals.py`에서 학생 등록 후 재조회,
  답변 전후 상태, 101번째 글, 검색·테넌트 격리, 집계 실패 시 홈페이지 동작을 검증한다.
  교직원 화면 흐름은 [QnA 답변 작업 영역](https://github.com/guswls3028-art/academy-frontend/blob/main/docs/COMMUNITY-QNA-WORKBENCH.md)에 정리한다.

#### QnA 답변 사진

교직원은 질문 상세에서 글과 사진을 함께 등록하거나 사진만으로 답변할 수 있다.
사진이 있는 답변은 기존 글 등록과 같은 가시성·교직원 권한·작성 제한·알림 정책을 따른다.
학생과 학부모는 자신의 질문과 선택된 자녀 질문에 허용된 답변을 읽는다.

- 사진 등록은 `POST /community/posts/{id}/replies/with-images/`에
  `content`, `files`, `idempotency_key`를 multipart로 전달한다.
  JPG·PNG·GIF·WebP의 실제 이미지 형식을 검증하며 사진은 장당 5MB, 답변당 10장까지 허용한다.
  기존 글 답변 API와 HTML 정화 정책을 유지한다.
- 사진 메타데이터는 답변에 속하고 원본은 비공개 R2의 질문별 답변 사진 영역에 저장한다.
  답변 목록은 접근 권한을 확인한 뒤 사진의 1시간 서명 URL을 발급한다.
  질문 첨부 목록과 문제 사진 분석은 질문 소유 파일을 사용한다.
- 사진과 답변은 함께 저장한다. 일부 업로드가 실패하면 답변을 공개하지 않고
  시도한 객체는 기존 저장소 정리 기록으로 추적한다. 같은 등록 키와 입력의 재시도는
  같은 답변을 반환하며 알림을 다시 발송하지 않는다.
- 답변 삭제와 질문 삭제는 소유 사진을 함께 분리하고 기존 R2 정리를 거친다.
  기존 답변은 사진 없이 계속 표시된다. 백엔드 API와 확장 마이그레이션을 배포한 뒤
  사진 등록 UI를 반영한다.

검증은 `test_qna_reply_images.py`와
[교직원 QnA 답변 작업 영역](https://github.com/guswls3028-art/academy-frontend/blob/main/docs/COMMUNITY-QNA-WORKBENCH.md)의 격리 개발 왕복 흐름을 따른다.

### 5-5. 상담 신청 (counsel)
- **목적:** 학생/학부모 요청 접수, 선생/운영자 처리
- **특징:** 티켓형, 처리상태, 담당자, 메모

학생과 학부모는 같은 질문·상담 작성 계약을 사용한다. 학부모 쓰기는 반드시 현재
tenant에서 활성 연결된 자녀의 `X-Student-Id`를 포함하며 서버가 `created_by`를 그
자녀로 고정하고 `author_role=parent`를 기록한다. payload의 다른 `created_by` 값은
권한을 넓히지 않는다. 학부모는 선택 자녀의 `qna|counsel`만 작성하고 그 글의 첨부를
추가·삭제하거나 글을 수정·삭제할 수 있다. 헤더 누락, 미소유·삭제·다른 tenant 자녀,
선택한 자녀와 글 작성자 불일치는 object-store/DB 쓰기 전에 `403` 또는 객체 비공개
`404`로 실패 폐쇄한다.
게시판·공지·자료실, 댓글·좋아요·신고의 기존 학부모 제한은 유지한다.

### 5-6. 일대일 상담 시간표와 예약

로그인한 담당자는 상담 가능한 시간을 열고 학생 또는 보호자는 빈 시간에 한 명씩 바로 예약한다.
담당자와 학생은 같은 예약 상태를 다시 조회한다. 기존 상담 신청 게시글·홈페이지 문의·클리닉·
출결은 그대로 유지한다. 상담 시간표에서는 외부 메시지나 알림을 발송하지 않는다.

활성 프로그램을 사용하는 학원의 현재 회원 권한을 확인한다. 원장·관리자는 같은 학원의 활성
교직원을 지정하고 모든 상담을 관리한다. 강사와 직원은 자신이 담당하는 시간만 관리한다.
학생은 본인, 보호자는 `X-Student-Id`로 선택한 같은 학원의 활성 자녀 한 명만 예약한다.
요청 본문의 학생 ID로 다른 사람을 지정할 수 없다. 학생과 보호자는 공개 공석과 해당 학생의
예약만 조회하며 교직원 ID·직원 목록·타인 예약은 받지 않는다.

모든 경로는 `/api/v1/community/counsel-slots/` 기준이다.

| 요청 | 계약 |
|---|---|
| `GET ?date_from=YYYY-MM-DD&date_to=YYYY-MM-DD` | 한국 시각 기준 양 끝 날짜를 포함해 최대 62일을 조회한다. 기본은 오늘부터 14일이다. `items`에 시작 시각 순으로 회차를, 교직원에게는 지정할 수 있는 `teachers: [{id, name}]`를 함께 준다. |
| `POST` | 교직원이 `teacher_id`, `starts_at`, `ends_at`과 선택 입력인 `location`(120자 이하)을 보낸다. 시작과 종료는 오프셋이 있는 ISO 8601 시각으로 지정한다. 미래에 시작하는 1~240분의 시간대를 개설한다. |
| `POST {id}/book/` | 학생·보호자가 빈 시간을 예약하면 즉시 확정한다. |
| `POST {id}/move/` | 학생·보호자, 담당자, 원장·관리자가 `target_slot_id`, `target_version`으로 다른 공석을 선택한다. 강사와 직원은 자신이 담당하는 시간 사이에서만 이동한다. |
| `POST {id}/cancel/` | 같은 권한으로 예약을 취소하고 시간을 다시 연다. 담당자가 비활성화된 경우 새 예약은 받지 않으며 기존 예약을 확인하고 취소할 수 있다. |
| `POST {id}/close/` | 담당자 또는 원장·관리자가 빈 시간을 닫는다. 예약이 있으면 먼저 이동하거나 취소한다. 다시 열 때는 새 회차를 개설한다. |

목록의 각 항목은 `id`, `teacher_name`, `starts_at`, `ends_at`, `location`, `version`,
`status`(공석 `open`, 확정 `booked`, 마감 `closed`)와 `booking`을 담는다. `booking`은
확정된 경우에만 `{id, student_id, student_name}`이며 그 외에는 `null`이다.
교직원에게만 `teacher_id`를 제공한다. 담당자가 비활성화되면 이 값은 `null`이다.
회차별 작업에는 직전에 조회한 하이픈 포함 UUID `version`을 `expected_version`으로 보낸다.
개설·예약은 201, 나머지 변경은 200과 함께 최신 회차 한 건을 반환한다. 이동 응답은 목적지다.
변경 후 목록을 다시 읽으면 이전 시간의 공석도 확인할 수 있다.

담당자 회원 행을 잠그고 이미 열린 시간과의 겹침을 검사한다. 예약 변경은 학생 행을 먼저 잠그고
대상 회차를 ID 오름차순으로 잠근다. 시작 정각부터 신청·변경·취소를 막는다.
같은 학원의 상담 시간표 안에서 담당자와 학생 각각의 겹친 예약을 거절하며, 종료와 다음 시작이
같은 시각이면 허용한다. 일반 수업·클리닉은 상담 담당자의 일정으로 자동 해석하지 않는다.
검증 오류는 400, 권한 부족은 403, 소속 또는 관리 범위 밖의 회차는 404로 거절한다.
최신 상태와 다른 요청이나 중복은 409로 거절하며 기존 예약을 보존한다. 화면을 다시 조회한 뒤
빈 시간과 내 예약을 확인하고 다시 선택한다. 응답이 유실돼도 새로 조회하여 확정 여부를 확인한다.

`community.0027`은 `CounselSlot`과 `CounselBooking`을 추가한다. 기존 자료는 옮기지 않는다.
활성 예약은 회차별 한 건으로 제한하고 이동 시 이전 예약을 취소한 후 같은 이력 ID로 새 예약을
저장한다. 학생을 보관 처리하면 미래 예약을 취소한다. 지난 예약은 학생 정보를 숨기고 유지하며,
학생 복원으로 취소된 예약을 자동 복구하지 않는다. 학생 영구 삭제는 선택한 학생의 예약 이력만
삭제하고 회차와 다른 학생의 예약을 보존한다. 학원 경계가 맞지 않으면 삭제 전체를 중단한다.
검증은 `apps/domains/community/tests/test_counsel_slots.py`와 학생 생애주기·영구 삭제 회귀에서
수행한다. PostgreSQL에서는 최초 시간 개설, 같은 시간 경쟁, 한 학생의 중복 신청도 함께 검사한다.

---

## 6. 읽기/편집 모드 분리 SSOT

### 6-1. 읽기 모드 (Read Mode)

**표시 항목:**
- 제목
- 작성자 + 역할 배지
- 작성일 (상대 시간)
- 대상 배지 (전체 대상 / 강의명 / 차시명)
- 본문 렌더링 결과 (sanitized HTML render)
- 첨부파일 카드
- 댓글/답변/처리이력

**금지:**
- 에디터 툴바 노출
- 입력창처럼 보이는 본문 박스
- 수정 가능해 보이는 UI

### 6-2. 편집 모드 (Edit Mode)

**표시 항목:**
- 제목 입력
- 대상 선택
- RichTextEditor
- 첨부 추가/삭제
- 저장/취소

**진입 조건:**
- 새 글 작성 시
- "수정" 버튼 클릭 후에만

### 6-3. 현재 코드와의 갭

| 컴포넌트 | 현재 | 목표 |
|---------|------|------|
| `BoardAdminPage.tsx` 상세 | RichTextEditor 항상 렌더 | 읽기: HTML render / 편집: Editor |
| `MaterialsBoardPage.tsx` 상세 | RichTextEditor 항상 렌더 | 읽기: HTML render / 편집: Editor |
| `NoticeAdminPage.tsx` 상세 | RichTextEditor 항상 렌더 | 읽기: HTML render / 편집: Editor |
| `QnaReadPage.tsx` 질문 | `white-space: pre-wrap` div | 유지 (이미 읽기 전용) |

**구현 방법:** `RichTextEditor`에는 이미 `readOnly` prop이 있음. 하지만 readOnly에서도 툴바가 보일 수 있으므로, 읽기 모드에서는 Editor 대신 `dangerouslySetInnerHTML` + DOMPurify sanitize로 렌더링.

---

## 7. HTML 처리 SSOT

### 7-1. 저장
- `content` 필드에 HTML 저장 (기존 유지)

### 7-2. 목록 Preview
- HTML 제거 → plain text 변환 → 최대 80자 excerpt
- 기존 `stripHtml()` 함수 사용 (이미 존재)
- **적용 확인 필요:** 모든 리스트 카드에서 `stripHtml(post.content)` 호출 여부

### 7-3. 상세 읽기
- sanitize 후 render
- 허용 태그: p, br, strong, em, u, s, h2, h3, ul, ol, li, a, img, blockquote, code
- script, style, on* 이벤트, iframe 제거
- **구현:** DOMPurify 또는 자체 sanitizer

### 7-4. 수정
- editor 전용 value로 사용

### 7-5. 금지
- raw `<p>`, `<br>`, `<div>` 사용자 노출
- 목록에서 HTML literal 출력

---

## 8. 레이아웃 구조 SSOT

### 8-1. 좌측 패널: 조회 트리/필터

**역할:** 지금 어떤 범위의 글을 보고 있는지 선택

**구성:**
```
전체 보기          (모든 글)
대상별 보기
├─ 전체 대상       (global scope 글만)
├─ 강의별
│  ├─ [칩] 수학 기초반     (12)
│  │  ├─ · 1차시            (3)
│  │  └─ · 2차시            (5)
│  └─ [칩] 영어 고급반      (8)
│     └─ · 1차시            (2)
```

**중요:** 좌측은 **조회 트리**다. 게시 대상을 결정하는 UI와 혼동되면 안 된다.

### 8-2. 가운데 패널: 리스트

**역할:** 현재 필터에 맞는 글 목록, 타입별 다른 카드 UI

**포함:**
- 상단 컨텍스트 바 (현재 범위 배지)
- 검색
- 정렬/필터
- 새 글 작성 버튼

### 8-3. 우측 패널: 상세 읽기

**역할:** 선택한 항목의 read-only 상세. 수정 시에만 editor 모달/인라인으로 전환.

**디자인:** SNS 게시물/업무카드 형태 (에디터 아님)

---

## 9. 상단 컨텍스트 바 SSOT

각 화면 상단에 항상 현재 맥락을 표시한다.

**예시:**
```
게시판 · 전체 보기
공지사항 · 강의 대상 · 수학 기초반
자료실 · 차시 대상 · 수학 기초반 > 1차시
QnA · 답변 대기 · 3건
```

이 줄 하나가 있어야 사용자가 맥락을 잃지 않는다.

---

## 10. 글 작성 UX SSOT

글쓰기 버튼을 누르면, 가장 먼저 묻는 건 본문이 아니라 **대상**이다.

### 10-1. 작성 순서
1. 타입 확인 (공지/게시판/자료실)
2. **대상 선택** (전체 대상 / 강의 대상 / 차시 대상)
3. 제목
4. 본문
5. 첨부
6. 게시/임시저장

### 10-2. 대상 선택 UI
```
게시 대상:
○ 전체 대상
○ 강의 대상  → [강의 선택 dropdown]
○ 차시 대상  → [강의 선택] → [차시 선택]
```

### 10-3. 대상 확인 문구 (항상 표시)
```
"이 글은 [수학 기초반 1차시] 학생에게만 보입니다."
"이 공지는 전체 학생에게 보입니다."
```

---

## 11. 타입별 화면 설계

### 11-1. 공지사항

**리스트 카드:**
- [전체 대상] [중요] 3월 시험 일정 공지
- 수학 기초반 · 3월 19일 · 읽음 67

**상세 (읽기 모드):**
- 제목, 대상 배지, 중요도, 작성자, 작성시각
- 본문 (sanitized HTML render)
- 첨부, 읽음 통계
- 수정/삭제 버튼

### 11-2. 게시판

**리스트 카드:**
- 작성자 아바타 + 제목 + excerpt
- 대상 배지 + 댓글 수 + 최근 활동

**상세 (읽기 모드):**
- SNS형 게시물 카드: 작성자/시간/대상 → 본문 → 첨부 → 댓글 스레드
- "수정" 누르기 전엔 에디터 안 보임

### 11-3. 자료실

**리스트 카드:**
- 제목 + 설명 excerpt + 대상 배지
- 파일 수 + 작성자 + 업로드 일시

**상세 (읽기 모드):**
- 제목, 대상 배지, 설명 본문
- **첨부파일 카드 리스트** (파일명 + 확장자 + 크기 + 다운로드)
- 첨부파일이 본문보다 더 눈에 띄어야 한다

### 11-4. QnA

**좌측 필터:**
- 전체 질문 / 답변 대기 / 답변 완료 / 강의별 / 차시별

**리스트 카드:**
- 학생명 + 질문 제목 + excerpt + 상태 배지 + 시간

**상세 (읽기 모드):**
- 대화형 타임라인: 학생 질문 → 선생 답변
- 이전 질문 이력
- 답변 입력/수정

### 11-5. 상담 신청

**리스트:**
- 학생/학부모명 + 상담 유형 + 신청 시간 + 상태 + 담당자

**상세:**
- 신청 내용 + 연락 정보 + 희망 시간
- 내부 메모 + 처리 상태 변경 + 완료 처리

---

## 12. 배지 체계 SSOT

모든 배지는 통일된 디자인으로 일관성을 유지한다.

### 12-1. 대상 배지 (Scope Badge)
| 배지 | 의미 | 톤 |
|------|------|-----|
| `전체 대상` | global | primary/blue |
| `[강의명]` | lecture | neutral/gray |
| `[강의명] > [차시명]` | session | neutral/gray |

### 12-2. 상태 배지
| 배지 | 의미 | 톤 |
|------|------|-----|
| `중요` | 긴급 공지 | danger/red |
| `고정` | 핀 고정 | warning/amber |
| `답변 대기` | QnA 미처리 | warning/orange |
| `답변 완료` | QnA 처리됨 | success/green |

### 12-3. 역할 배지
| 배지 | 의미 | 톤 |
|------|------|-----|
| `관리자` | staff 작성 | primary |
| `학생` | student 작성 | neutral |

---

## 13. 학생앱 매핑 SSOT

선생앱과 학생앱은 같은 데이터를 서로 다르게 보여준다.

### 13-1. 공통 (불변)
- 같은 post id
- 같은 scope (PostMapping)
- 같은 audience resolution
- 같은 attachments
- 같은 댓글/답변 연결

### 13-2. 차이
| 관점 | 선생앱 | 학생앱 |
|------|--------|--------|
| 목적 | 작성/수정/삭제/처리 | 읽기/응답 |
| 정보 | 관리 정보 노출 (대상, 상태, 통계) | 내가 볼 수 있는 것만 |
| UI | 업무형 SNS | 소비형 카드 |

---

## 14. 상태 전이 SSOT

### 공지/게시판/자료실
```
draft → published → archived → deleted
```

### QnA
```
waiting → answered → closed
```

### 상담
```
requested → in_progress → completed → cancelled
```

**현재 상태:** 백엔드에 명시적 status 필드 없음 (QnA는 replies_count로 간접 판단). 향후 status 필드 추가 시 기존 데이터에 backfill 필요.

---

## 15. 권한 규칙 SSOT

| 역할 | 권한 |
|------|------|
| 선생 | 본인 작성 글 작성/수정, 권한 있으면 강의/차시 대상 지정 |
| 원장/관리자 | 전체 대상 포함 모든 글 작성, 중요공지/고정/삭제 |
| 학생 | 본인 audience 글만 조회, 허용 타입에만 댓글/질문 |
| 학부모 | 선택 자녀의 질문·상담 작성/수정/삭제와 첨부 관리; 그 외 쓰기는 제한 |

---

## 16. 구현 우선순위

### P0 — 즉시 수정 (정합성/안전)

| 항목 | 변경 범위 | 백엔드 변경 |
|------|----------|-----------|
| scope/view 개념 분리 (용어 + UI) | 프론트 | 없음 |
| raw HTML 노출 제거 | 프론트 | 없음 |
| read/edit 모드 분리 | 프론트 | 없음 |
| 대상 배지 노출 | 프론트 | 없음 |
| 상단 컨텍스트 바 추가 | 프론트 | 없음 |
| 좌측 트리 네이밍 변경 | 프론트 | 없음 |

### P1 — 도메인 분화

| 항목 | 변경 범위 | 백엔드 변경 |
|------|----------|-----------|
| 공지/게시판/자료실 리스트 카드 분화 | 프론트 | 없음 |
| 자료실 상세: 파일 카드 우선 | 프론트 | 없음 |
| QnA 타임라인 정리 | 프론트 | 없음 |
| 첨부파일 영역 카드화 | 프론트 | 없음 |
| 글 작성 시 대상 선택 강화 | 프론트 | 없음 |

### P2 — 경험 고도화

| 항목 | 변경 범위 | 백엔드 변경 |
|------|----------|-----------|
| 읽음 상태 | 프론트+백엔드 | 새 모델 필요 |
| 고정 공지 (is_pinned) | 프론트 | 이미 지원 가능 |
| 예약 게시 | 프론트+백엔드 | published_at 필드 |
| 임시저장 | 프론트+백엔드 | status 필드 추가 |
| 학생앱 소비형 최적화 | 프론트 | 없음 |

---

## 17. 운영 데이터 영향도

### P0 변경사항: 운영 데이터 영향 없음

| 항목 | 영향 |
|------|------|
| 기존 PostEntity | 변경 없음 |
| 기존 PostMapping | 변경 없음 |
| 기존 ScopeNode | 변경 없음 |
| 기존 PostReply | 변경 없음 |
| 기존 PostAttachment | 변경 없음 |
| 백엔드 API 응답 | 변경 없음 |
| 학생앱 데이터 흐름 | 변경 없음 |

**P0는 100% 프론트엔드 변경이다.** 백엔드 모델, API, 서비스 로직 변경 없음.
기존 운영 데이터의 의미, 연결, 통계가 깨지지 않는다.

### P1 변경사항: 운영 데이터 영향 없음
- 카드 디자인 변경은 표현 계층만 변경
- 기존 API 응답을 다르게 렌더링하는 것뿐

### P2 변경사항: 백엔드 변경 필요 (별도 설계)
- 읽음 상태: 새 모델 `PostReadLog` 필요
- 예약 게시: `published_at` 필드 추가 + 기존 데이터 backfill
- 임시저장: `status` 필드 추가 + 기존 데이터 default='published'

---

## 18. 반드시 막아야 할 오류

| 금지 사례 | 이유 |
|----------|------|
| 전체 보기에서 전체 대상 글과 개념 혼동 | scope/view 혼용 |
| raw HTML 노출 | 시스템 깨짐처럼 보임 |
| read mode인데 toolbar 노출 | UX 혼란 |
| session 대상인데 lecture 연결 누락 | 데이터 무결성 |
| 학생앱에서 잘못된 audience 노출 | 보안 |
| 공지/자료/게시판이 동일 스타일 | 타입 인지 불가 |
| 게시 대상이 상세 화면에 안 보임 | 맥락 상실 |

---

## 19. 디자인 원칙

### 19-1. 핵심 원칙
예쁜 것보다 먼저:
- **무엇인지** 바로 보일 것
- **누구 대상인지** 바로 보일 것
- **읽기 상태인지 수정 상태인지** 바로 보일 것

### 19-2. 시각 위계 (강조 순서)
1. 제목
2. 대상 배지
3. 상태/중요도
4. 작성자/시간
5. 본문 요약
6. 부가 메타

### 19-3. 카드성 강화
- 카드 경계 강화
- 선택 카드 명확화
- 섹션 간 간격 확대
- 제목과 본문 간 대비 강화

---

## 20. 컴포넌트 구조

### 공통
- `CommunityScopeBadge` — 대상 배지 (전체 대상/강의/차시)
- `CommunityContextHeader` — 상단 컨텍스트 바
- `CommunityTreeFilter` — 좌측 조회 트리 (CmsTreeNav 개선)
- `PostReadView` — 읽기 전용 게시물 렌더링
- `AttachmentCard` — 파일 카드
- `CommentThread` — 댓글 스레드

### 타입별 리스트 카드
- `NoticeListCard` — 공지 카드 (중요/고정/대상/읽음 수)
- `BoardListCard` — 게시판 카드 (아바타/댓글/활동)
- `MaterialListCard` — 자료 카드 (파일 수/크기)
- `QnaListCard` — QnA 카드 (상태/학생명)
- `CounselingListCard` — 상담 카드 (상태/담당자)

### 폼
- `ScopeSelector` — 대상 선택 (전체/강의/차시)
- `PostComposeForm` — 글 작성 폼
- `QnaAnswerForm` — QnA 답변 폼

---

## 21. 검증 체크리스트

### P0 구현 후 검증 항목
- [ ] 모든 리스트 카드에서 raw HTML 미노출
- [ ] 상세 뷰에서 에디터 툴바 미노출 (읽기 모드)
- [ ] "수정" 클릭 후에만 에디터 표시
- [ ] 대상 배지가 리스트 카드와 상세 뷰에 모두 표시
- [ ] 상단 컨텍스트 바에 현재 조회 범위 표시
- [ ] 좌측 트리: "전체 보기" / "강의별" 네이밍 변경
- [ ] 글 작성 시 대상 선택 UI 동작
- [ ] 학생앱에서 기존 공지/QnA/게시물 정상 노출
- [ ] 기존 운영 데이터 읽기 정상
- [ ] 새로 작성한 글이 학생앱에 정상 반영

## 22. 게시글·첨부 삭제의 저장소 내구성

일반 커뮤니티의 `DELETE /api/v1/community/posts/:id/`와
`DELETE /api/v1/community/posts/:id/attachments/:att_id/`는 권한 확인 후
메타데이터 삭제와 정확한 원본 정리 의도를 같은 DB transaction에 기록한다.
게시글 삭제는 해당 글의 첨부 전체를 열거하며, 첨부 단건 삭제는 글 내용과
다른 첨부를 보존한다. DB 삭제 또는 intent 저장 실패/outer rollback에서는
메타데이터도 원본도 삭제하지 않는다. 실제 R2 DELETE는 outer commit 후에만 실행한다.

- tenant와 글·첨부의 tenant 관계가 정확해야 한다. 학생은 본인 글,
  학부모는 명시적으로 선택한 자녀의 QnA/상담이라는 기존 쓰기 권한을 유지한다.
- 지원 문의는 [개발자 문의 운영함](../operations/dev-console-inbox.md)의 제출 후
  기록 보존 계약을 유지한다. 일반 게시글 queryset에서 제외되어 게시글 DELETE는
  404이며, 지원 첨부 DELETE는 403이다. 일반 조회 범위를 넓혀 지원 기록을 노출하지 않는다.
- 원본은 실제 `PostAttachment.r2_key`만 대상으로 삼는다. 현재
  `tenants/<tenant>/community/posts/<post>/...` 및 기존 global exact key를 지원한다.
  다른 tenant namespace나 잘못 연결된 첨부 graph는 `409 storage_cleanup_scope_mismatch`로
  DB/provider 변경 전에 중단한다. prefix 열거/추정 삭제를 하지 않는다.
- 다른 tenant를 포함한 surviving storage owner가 같은 키를 참조하면 원본을 보존한다.
  이 키는 물리 삭제 완료 수에 넣지 않는다. 기존 storage owner registry와 처리 직전
  재검사를 그대로 사용한다([저장소 소유 계약](inventory-storage.md)).
- 업로드와 삭제는 같은 post row → 정렬된 exact storage key 순서로 잠근다.
  기존 cleanup processor는 exact key lock → owner **조회**만 하며 post row lock을
  취하지 않는다. 동일 idempotency key 재업로드의 PUT/metadata commit과 정리를
  직렬화해, 정리가 새 원본을 지우거나 업로드가 삭제된 원본 metadata를 남기지 않게 한다.
  SQLite는 이 잠금의 동시성 증거가 아니며 PostgreSQL 회귀가 별도 필요하다.

### 응답과 재조회

정상 삭제는 기존 `204`를 유지한다. DB 삭제가 commit됐지만 원본 정리 일부가
실패하거나 대기 중이면 `502`를 반환한다. 이 응답은 DB rollback을 뜻하지 않는다.

```json
{
  "code": "community_storage_cleanup_pending",
  "detail": "목록에서 삭제되었습니다. 원본 파일 정리는 재시도 대기 중입니다.",
  "deleted": {"posts": 1, "attachments": 2, "r2_objects": 1},
  "storage_cleanup": {"pending": 0, "failed": 1, "cleaned": 1}
}
```

`deleted`는 boolean이 아니라 정확한 DB 삭제 수와 물리 정리 완료 수이다.
`pending`(PENDING/PROCESSING), `failed`, `cleaned`는 서로 배타적이고,
미완료 수는 `pending + failed`이다. raw object key/provider 예외는 응답하지 않는다.
502 뒤에도 GET은 삭제된 첨부를 제외하며 삭제된 글은 404이다. 프런트엔드는
authoritative 목록/detail/count 재조회와 이 partial detail을 표시하고, 삭제된
상세에서 정상적으로 이탈해야 한다. 전체 성공이나 원본 그대로라는 실패 안내를
하지 않고, 같은 DELETE를 자동 재시도하지 않는다. 이 BE 변경만으로 FE companion의
실제 화면·reload 검증이 완료됐다고 간주하지 않는다.

외부 transaction 안에서 호출돼 callback이 아직 실행되지 않은 경우도 pending을
숨기지 않는다. 응답 결정 시 미완료면 502이며, 바깥 transaction rollback은 모든
DB 전환과 callback을 함께 취소한다. 204 양성 증거는 실제 autocommit 요청 경계에서
processor 완료를 확인하는 TransactionTestCase로 검증한다.

### 기존 outbox 처리와 검증

기존 `SubmissionStorageCleanupIntent` 및 processor를 재사용하며 새 테이블/queue는 없다.
failed/pending과 15분 이상 stale PROCESSING은 기존 command
`process_submission_storage_cleanup --limit 1000`으로 재시도하고 cleaned 키는 다시
삭제하지 않는다. `purge_deleted_students`는 이 processor만 호출하며
퇴원생을 자동으로 삭제하지 않는다. `infra/terraform/purge_schedule.tf`의 EventBridge rule
`${var.naming_prefix}-purge-soft-deleted`(현재 SSOT `academy-v1-purge-soft-deleted`),
`cron(15 18 * * ? *)` → target `SsmRunCommandPurgeSoftDeleted` → `tag:Name=academy-v1-api`
→ `docker exec academy-api python manage.py purge_deleted_students`가 기존 예약 실행이다.
즉시 성공/실제 운영 스케줄 정상 실행을 응답으로 보장하지 않는다. 한 번의 처리 한도는
1000이며 실패·잔여는 intent 상태와 command의 cleaned/failed/deferred 수로 관측한다.

검증 소유는 `tests/test_community_delete_durability.py`이다. provider 실패와 재시도
수렴, cascade/rollback, legacy/공유/타 tenant 보호, 기존 purge consumer, 정확 키
재업로드 양방향 PostgreSQL 경합을 포함한다. 기존 inventory, community upload,
parent-selected-child 및 support inbox 회귀도 함께 통과해야 한다. 실제 원본 부재와
paired UI 성공/partial/reload는 승인된 isolated QA에서 별도 확인해야 하며 로컬 mock이나
미실행 PostgreSQL 검사를 운영 성공으로 기록하지 않는다.

## 23. 현재 역할과 게시 대상 변경 경계 (2026-10-09)

교직원의 `GET /community/admin/posts/`는 요청 학원의 게시글과 작성자, 첨부,
강의·차시 연결을 확인한다. 다른 학원의 작성자와 연결된 게시글은 목록과 건수에서
제외한다. 다른 학원의 첨부·게시 대상·좋아요·댓글은 응답이나 집계에 포함하지
않으며 원본은 유지한다. 연결을 바로잡으면 다시 조회할 수 있다. 게시글별 좋아요
여부는 현재 사용자 기준으로 한 페이지를 함께 조회한다. 같은 시각에 작성된 글은
ID 내림차순으로 정렬한다. `TestCommunityListQueryShape`에서 100개 글의
쿼리 수, 권한, 강의 필터와 학원 경계를 검증한다.

인증된 커뮤니티 글·댓글 열람과 운영 필드 변경은 요청 학원의 활성
`TenantMembership` 역할을 사용한다. 공통 권한 소유자는
`apps/core/services/tenant_access.py`이며, Django `is_staff`/`is_superuser`나
기본 학원 값은 커뮤니티 권한을 추가하지 않는다. 활성 owner/admin/staff/teacher는
학원 글을 열람할 수 있고, 게시 대상 변경은 owner/admin/staff만 가능하다.
teacher는 글 열람 권한만으로 `/posts/:id/nodes/`를 변경할 수 없다.

학생·학부모의 다른 학생 질문·상담, 미게시 글 및 수강 대상 밖의 글은 단건·댓글·반응
경로에서도 같은 가시성 정책으로 404를 반환한다. 본인/선택 자녀 질문·상담의 기존
작성·수정 동선은 유지하며 학생용 수정 필드는 제목·내용·분류로 제한한다. 학부모의
좋아요·댓글 작성 제한도 유지한다. 잘못된 요청은 기존 본문·공개 범위·반응을 변경하지 않는다.

`POST /api/v1/community/posts/`에서 `node_ids` 생략 또는 명시적인 빈 배열은 전체
공개 대상이다. 기존 글의 `PATCH /api/v1/community/posts/:id/nodes/`에서는 반드시
`node_ids` 배열을 보내야 한다. **명시적 `[]`만** 대상 매핑을 제거한다. 누락, null,
boolean, 빈 문자열, 객체는 400이며 기존 대상을 보존한다. 항목은 양의 signed 64-bit
정수 또는 ASCII 정수 문자열이어야 한다. 실수의 정수 절삭이나 boolean의 ID 변환은
허용하지 않는다. 중복 ID는 기존처럼 하나의 매핑으로 저장하고, 다른 학원 ID는 400이다.
클라이언트는 실패 시 선택 대상을 유지한 채 올바른 배열로 재시도한다.

기존 게시물·매핑·작성자 데이터의 일괄 변경이나 마이그레이션은 없다. 화면 계약은
프런트엔드 `src/shared/api/contracts/community.ts`의 생성 및 대상 변경 요청이 소유하며
현재 정상 요청의 숫자 배열과 호환된다. 외부 공개 자료 게시판은 별도
[public-resource-board.md](public-resource-board.md)의 게시자·문서 읽기 정책을 따른다.

검증 소유: `tests/test_community_role_scope_boundary.py`의 실제 tenant JWT 요청으로
권한 잔존 플래그, 역할별 정상 저장→재조회, 학생/선택 자녀 수정, 비공개 글/댓글/반응,
게시 대상 입력과 보존, 타 학원 및 권한 회수를 검사한다. 기존 community/parent/support
회귀와 필수 CI를 함께 확인하며 운영 반영은 별도의 배포·실사용 증거로 기록한다.

### 공개 대상 동시 저장과 차단 사용자 변경 (2026-11-05)

게시 대상 교체는 같은 학원 게시글 행을 잠근 트랜잭션 안에서 현재 매핑을 읽고
추가·삭제한다. 동시에 제출된 변경은 잠금을 얻은 순서대로 각각의 전체 선택을
저장하며 서로 합쳐지지 않는다. 빈 매핑(전체 대상)에도 같은 규칙을 적용한다.
같은 노드를 포함한 재시도는 중복 오류 없이 완료한다. 다른 글은 독립적으로
저장할 수 있으며 요청 형식·역할·테넌트 검증은 위 계약을 유지한다. 실패한
트랜잭션은 기존 선택을 보존하고, 클라이언트는 선택을 유지해 재시도·재조회한다.
낙관적 버전 충돌 API를 새로 추가한 것은 아니며 마지막 직렬 저장 결과가 남는다.

커뮤니티 사용자 차단은 인증·학원 권한 확인 후 PostViewSet의 모든 POST/PUT/PATCH에
적용한다. 기존 글/댓글 수정·첨부 추가·대상 변경도 `403 user_blocked`이며 DB와
저장소를 변경하지 않는다. 글·댓글 작성과 반응별 중복 차단 조회는 공통 진입점으로
합쳤다. GET/HEAD/OPTIONS와 기존 권한으로 허용된 DELETE(본인 내용·반응 제거)는
유지한다. 차단이 다른 학원으로 퍼지지 않으며, 운영자의 기존 차단 해제 API 이후
정상 작성·수정·저장·재조회가 즉시 복구된다. 입력 초안은 실패 시 클라이언트가
보존하고 서버 오류를 빈 성공으로 바꾸지 않는다.

기존 데이터 일괄 변경·마이그레이션·API 응답 구조 변경은 없다. 회귀 소유는
`apps/domains/community/tests/test_post_mapping_concurrency_pg.py`와
`apps/domains/community/tests/test_user_block_mutations.py`다. 실제 PostgreSQL의
겹치는/서로 다른 대상 경쟁, 저장·재조회, 테넌트 거절, 차단 중 수정/첨부 거절과
읽기/삭제 유지, 해제 후 저장을 확인한다. 이 회귀 결과를 실제 운영 사고나
브라우저 실사용 검증으로 대체하지 않고, 후보별 isolated 실사용·배포 증거를
별도로 기록한다.

## 공개 게시판·수강후기 사진 저장

`landing_public`의 공개 글은 학원 내부 `PostEntity`와 다른 데이터 경계다.
기존 family 권한의 `POST /landing-public/uploads/review-photo/`를 공개 게시판과
수강후기가 공유한다. PNG/JPG/WebP, 서버 6MB 이하를 확인하고 이미지 검증 실패는
400, 검증 서비스 오류는 503으로 저장 없이 종료한다. 권한·테넌트 해석은 기존
`TenantResolvedAndMember`가 소유한다. 후기 작성은 여전히 학생·학부모만 가능하며
승인 전 비공개, 게시판 학부모 작성 제한도 유지한다.

업로드 키는 `landing-public/reviews/{tenant}/users/{user}/{sha256}.{ext}`다.
응답 유실 후 동일 바이트 재시도는 같은 객체에 기록한다. 반환 형식 `{key, url}`과
기존 경로를 유지하며 DB에는 게시판 `meta.photos`, 후기 `photos`의 키 배열을
저장한다. 새 참조는 해당 학원·업로더 경계와 최대 8장을 검증한다. 타 학원 키와
새 외부 URL은 거절한다. 기존 글의 타 작성자 사진은 권한 있는 편집자가 유지할 수 있다.

상세 조회는 현재 권한으로 URL을 새로 서명하므로 DB의 과거 7일 URL이 만료되어도
정확히 해당 학원의 관리 버킷 키라면 복구된다. 기존 외부 작성 사진은 보존하며
알 수 없는 키나 타 학원 객체를 재서명하지 않는다. 구 클라이언트의 URL 제출도
소유 경계 검증 후 키로 정규화하고, 메타 수정에서 photos를 생략하면 기존 사진을
보존한다. 사진 제거는 참조 배열만 변경하며 사용자 원본을 일괄 삭제하지 않는다.
스키마 마이그레이션·기존 데이터 일괄 변경은 없다. 백엔드 선배포 중 구 프런트의
URL 방식과 호환된다.

화면은 업로드 완료 후 글을 저장하고 실패한 파일·본문을 유지한다. 내부 게시판의
첨부는 기존 원자적 배치·idempotency key 계약을 사용하며 공개 사진 경로와 섞지 않는다.
화면 소유: frontend `docs/COMMUNITY-BOARD-ATTACHMENTS.md`.
회귀 소유: `apps/domains/landing_public/tests/test_public_photos.py`의 저장→재조회→수정,
만료 URL 복구, 응답 유실 재시도, 권한·테넌트 거절과 이미지 검증 실패.

## 강의·차시 삭제와 공개 범위 보존 (2026-11-05)

게시물의 마지막 대상 매핑이 사라지면 전체 공개로 해석되므로, 강의·차시 삭제가
그 매핑을 연쇄 삭제해서는 안 된다. 연결 게시물이 있는 강의·차시의 일반 DELETE는
기존 직원 권한 안에서도 403과 복구 안내를 반환하며 게시물·공개 상태·대상을
보존한다. 강의 삭제는 하위 차시의 게시물도 검사한다. 게시물 유형, 게시 여부,
남은 다른 대상의 수와 무관하게 모든 연결을 보호한다.

`PostMapping.node`의 `RESTRICT`가 ORM 단건·일괄·상위 cascade 삭제도 보호한다.
API의 사전 확인 뒤 참조가 생겨 ORM 수집 단계가 거부한 경우에도 403으로 안내한다.
DB 외래키도 유지되어 삭제와 참조 추가 경합이 고아 매핑이나 암묵적 전체 공개를
만들지 않는다. 일반 삭제 실패 시 원본을 숨기거나 비공개로 바꾸지 않는다.

운영자는 연결 글을 먼저 확인하고 불필요한 글만 기존 게시물 삭제 흐름으로 제거한
뒤 강의·차시 삭제를 재시도한다. 글을 보존하려면 연결 강의·차시를 유지한다.
기존 권한 있는 대상 변경 API로 다른 대상으로 옮기는 것도 가능하다. 전체 공개는
기존 `PATCH /posts/:id/nodes/`의 명시적 `node_ids: []`로만 선택하며 삭제를 위한
자동 복구 동작으로 사용하지 않는다. 관련 기록 없는 빈 강의·차시는 204로 삭제된다.

게시물 자체의 정상 삭제와 그 매핑 제거, 같은 작업에서 게시물까지 함께 제거하는
공식 QA tenant 전체 정리는 허용한다. `0023_protect_post_mapping_scope`는 삭제 관계
상태를 변경하며 기존 게시물·매핑·공개 상태를 일괄 수정하지 않는다. 구버전 프로세스는
기존 삭제 의미를 사용하므로 보호 완료는 새 런타임의 실제 교체·검증 이후로 판단한다.
이미 사라진 공개 대상을 추측해 복원하거나 운영 데이터 발생 여부를 단정하지 않는다.
저장소의 ForeignKey `AlterField` 계약 분류를 그대로 적용한다. SQL no-op·구/신버전
호환 증거를 확인한 정확 후보는 배포 소유자가 기존 공식 `workflow_dispatch`의
`allow_contract_migrations=true`로 실행하며 자동 push 게이트를 우회하지 않는다.

회귀 소유는 `tests/test_community_scope_deletion.py`다. 직원 API 삭제 거부와 재조회,
같은 학원의 비수강 학생·다른 학원 가시성, 강의 아래 차시/다중 대상 보존,
ORM 삭제, 사전 확인 이후 참조 보호, 빈 삭제·명시적 전체 공개·게시물 삭제 후
정상 재시도 및 tenant cascade 정리를 검사한다. 실제 isolated 실사용과 정확 후보
운영 배포·readback은 별도 증거로 확인한다.

## 학원 대화

모든 활성 학원에서 학생·학부모와 교직원이 메시지 목록을 통해 대화한다.
학원과 프로그램이 모두 활성 상태일 때 공개 프로그램 조회와 수정 응답의
읽기 전용 필드 `learning_features_enabled`가 참이다. 이 조건은
[맞춤 오답노트](exam-grading.md#맞춤-오답노트)와 [교사용 AI 초안](teacher-drafts.md)에도
적용한다. 학원별로 따로 켤 필요가 없다. 정성원영어의
[실모 분석표](exam-grading.md#정성원영어-전용-실모-분석표)와
[주간지 OMR](homework-grading.md#정성원영어-전용-주간지-omr)은 별도 권한을 확인한다.
기존 설정, 브랜딩과 자료는 유지하며 다른 학원으로 복사하지 않는다.
공통 기능 권한은 개발용 플래그에 의존하지 않는다. API와 작업 처리기는 요청이나
작업에 연결된 학원과 프로그램의 활성 상태를 다시 확인하며 기능별 역할을 검사한다.
프로그램 누락이나 비활성 상태에서는 사용을 거부하며, 복구 후 다시 조회한다.
`test_program_update_integrity.py`와 `test_weekly_omr.py`에서 기본 허용과 차단을 검증한다.

대화에는 로그인 계정과 같은 학원의 활성 멤버십이 필요하다.
학생은 삭제되지 않은 본인 프로필이 있어야 한다. 같은 학원에 활성 자녀가 연결된 학부모는
본인과 교직원의 개인방만 사용하며 자녀의 대화와 단체방을 열 수 없다. 학생과 학부모는
교직원을 선택해 개인방을 열고 교직원은 학생·학부모 여러 명과 각각 별도 방을 열 수 있다.
커뮤니티 차단 중에는 개인방 생성과 메시지 발신을 거부한다. 원장·관리자를 포함해 제삼자는 개인방이나 미리보기를
조회할 수 없다. 조교 등 교직원은 기존 학원 교직원 권한에 따라 교직원 전체방,
교직원 개인방 및 반 대화에 참여한다.

강의 전체방에는 해당 강의의 활성 수강생, 정규 수업 반에는 현재 그 반으로 배정된 활성
수강생이 참여한다. 시스템 강의와 비활성 강의·반은 제외한다. 목록·조회·발신·읽음 모두
요청 시점의 소속으로 판정한다. 개인방의 상대가 비활성화되면 목록에서도 사라진다.
학원 또는 방 범위를 벗어난 대상은 404이며 허용되지 않은 역할은 403이다.

API 기본 경로는 `/api/v1/community/review-chat/`다.

| 요청 | 동작 |
|---|---|
| `GET rooms/` | 권한 내 방과 마지막 메시지, 본인이 받았고 아직 읽지 않은 개수. 최신 대화순 |
| `GET contacts/?audience=student\|parent\|staff&q=&lecture_id=&offset=` | 상대 멤버십 ID·표시명·역할 50개. 강의 필터는 수강생·연결 학부모 검색용 |
| `POST direct/` | `member_ids` 1–50명. 전체 대상의 권한을 확인하고 입력순으로 기존 또는 새 개인방을 반환 |
| `GET rooms/{id}/messages/?before=` | 최신 50개를 시간순으로 반환. 이전 페이지는 현재 첫 ID 직전부터 조회 |
| `POST rooms/{id}/messages/` | 공백을 제외한 본문 1–2000자와 UUID `client_id`. 새 발신 201, 같은 방·발신자·번호·본문 재시도 200, 서로 다른 본문 재사용 409 |
| `POST rooms/{id}/read/` | 화면에서 확인한 `message_id`까지 본인의 읽음 커서를 전진. 다른 방 ID는 거부 |

방 목록과 본문 재조회는 데이터를 변경하지 않는다. 메시지는 서버 DB에 저장되므로 두
브라우저에서 다시 조회하거나 새로고침한 뒤에도 이어진다. 개인방은 양쪽 멤버십에 귀속되고
강의·반 방은 해당 강의·반에 귀속된다. 공동 대화가 있는 강의·반은 단독으로 삭제할 수
없다. 학원 전체의 정식 삭제 시 해당 학원의 대화가 함께 정리된다. 학생 영구 삭제 시
제거 대상인 멤버십의 발신 메시지·읽음 커서와 개인방을 같은 트랜잭션에서 정리한다.
다른 학생의 반 대화와 다른 학원의 멤버십은 보존하며 잘못된 타 학원 참조는 전체 작업을 롤백한다.
외부 알림 발송은 별도 메시징 도메인의 기능이다. 합성 학생·교직원 왕복, 전송 재시도,
페이징, 읽음, 등록 변경과 격리는 `apps/domains/community/tests/test_review_chat.py`에서 검증한다.
