# 메시징/알림톡 운영 정책 SSOT (2026-10-02 갱신)

## 정성원영어 수신자

클리닉 참가자 목록의 교직원 연락처에는 학생 식별자와 휴대폰 없음 표시를 넣지 않는다.
정성원영어에서 학생 번호가 비어 있거나 식별자 계정이고 학부모 수신이 가능한 경우에만
학부모 연락처에 `student_fallback=parent`를 붙인다. 잘못 저장된 학생 번호는 학부모 번호로
자동 전환하지 않는다. 반복 안내에도 회차마다 같은 수신자 기준을 사용한다. 학생과 학부모는
이 필드를 받지 않는다. `tests/test_clinic_participant_onsite_filter_api.py`에서 확인한다.

### 정성원영어 신규 완납 안내

원장·관리자가 등록한 수납으로 청구액이 전액 납부되면 학생 한 명에게 공용 채널의
승인된 ‘학원 수납 결제 완료 안내’를 보낸다. 학생 휴대폰이 없을 때만 등록된 보호자
번호를 쓴다. 학원에 연결된 활성 보호자 계정과 번호가 다르거나 수신자가 변경되면 발송하지 않는다. 변수는 학원명, 학생 이름
끝 두 글자, 해당 학원의 활성 대표 주소뿐이다. 납부 예정·부분납·수동·참관 사본·다른
학원·문자 대체 발송은 허용하지 않는다. 앱 조회는 기존 조회 권한과 성공 수납 기록을 따른다.

운영 전환은 API와 메시징 작업자의 동일 릴리스 검증 후 정성원영어의 학원 ID·코드,
활성 프로그램·대표 도메인, 공용 채널과 정확한 승인 양식·본문·변수, 자동 발송 설정을
다시 확인한 뒤 해당 Program.feature_flags의 `jsw_receipt_enabled_since`만 현재
시각으로 최초 기록한다. 학원 설정 API로 이 시각을 이동하거나 지울 수 없다. 장애 시
해당 학원 결제 완료 자동 발송을 끄고, 재개 전에는 대기 건과 미확정 결과를 대조한다.
과거 결제를 재처리하지 않는다. 발효 전·미래 입력 및 기존 기록은 소급 발송하지 않는다.

수납과 발송 대기는 함께 커밋하고 큐 등록은 그 뒤에 한다. 재시도는 같은 수납 키로만
진행한다. 전달 직전 같은 학원·학생·청구·수납, 완납 유지, 활성 설정, 승인 채널·양식,
학원과 공용 채널의 긴급 중지 여부, 큐 서명, 발송 대기 기록·수신자·본문을 대조한다. 취소·환불·삭제·변경은 중단하고 공급사 수락이
불확실한 경우 자동 재발송하지 않는다. `tests/test_jsw_payment_receipt.py`와 격리 개발
`weekly_guide_smoke`의 수납 두 건에서 모의 발송·중복 큐 수신·삭제 확인·잔여 0을 검증한다.

[학생 연락처 규칙](../domain/student-core.md#정성원영어-학생-연락처)이 적용되는 학원의
신규 발송은 아래 기준을 따른다. 다른 학원의 역할별 기본값과 기존 이력은 유지한다.

- 직접·예약·성적·출결 미리보기에서 수신 역할을 생략하면 학생으로 결정한다.
  `send_to=parent`는 교직원이 선택한 학부모 번호만 사용한다. 번호가 없는 경우
  해당 건을 제외하고 보낼 번호가 전혀 없으면 접수하지 않는다.
- 수업 출결과 클리닉 예약·변경·취소·결과, 학생의 질문·상담 답변,
  설정된 과제 미제출·수납·퇴원 안내는 학생을 기본 대상으로 한다.
  학생 번호가 없거나 휴대폰 없는 식별자 계정인 경우에만 등록된 학부모 번호를
  학생 안내의 수신처로 사용한다. 미리보기·예약과 워커의 현재 연락처 검증에 같은
  기준을 적용한다. 확인 후 번호가 달라지면 다른 번호로 넘기지 않고 실패 처리한다.
  최신 정보를 확인하고 다시 미리보기한다.
- 학생의 첫 계정 안내는 학생 양식 한 건이다. `parent_notice=auto`는 건너뛰며
  권한 있는 직원이 `send`를 선택한 경우에만 학부모 양식을 사용한다.
  학부모 번호 변경·연결·복원으로 학부모 계정 안내를 자동 발송하지 않는다.
  별도 수강 접수증이 없는 첫 수강 안내(`students.welcome.student`)도 발송 직전에
  같은 학원의 활성 학생 계정, 일반 강의 활성 수강과 현재 수신번호를 다시 확인한다.
  번호가 바뀌거나 수강 자격이 없어지면 `recipient_contact_changed`로 중단한다.
  교직원이 최신 학생 정보와 수강 상태를 확인한 후 필요한 안내만 새로 요청한다.
- 학부모 본인의 계정 복구·비밀번호 변경, 본인이 작성한 상담에 대한 답변과
  교직원이 학부모 전용으로 발행하는 주간 안내는 해당 학부모 대상으로 유지한다.
  담당 교사 안내와 알림톡 승인 양식·채널·권한·재시도·차감 정책도 유지한다.

기본값, 명시적 선택, 휴대폰 없는 학생의 예외와 예약 후 번호 변경은
`tests/test_jsw_contacts.py`에서 검사한다.

## 정책 분류 체계

코드 SSOT: `apps/domains/messaging/policy.py` → `TRIGGER_POLICY` dict

### SYSTEM_AUTO — 시스템 계정 안내 (기본 자동)

[엑셀 강의 통합 등록](../domain/student-core.md#강의에서-학생과-수강-함께-등록)은 검토 시 발송하지 않는다.
확정에서만 역할별 최초 안내(auto) 또는 생략(skip)을 접수하고 기존 수강생에게 재발송하지 않는다.
신규 학생의 첫 수강은 기본적으로 학생·학부모 안내를 각각 예약한다. 교직원이 강의 등록 시
해당 역할의 안내를 명시적으로 선택하면 그 등록에만 선택을 적용한다. 학원 전체 자동 설정과
계정 변경·복구 이벤트에는 영향을 주지 않는다. 새 수강 안내는 큐 접수 후에도 워커가
등록 당시 계정·연락처와 현재 수강 상태를 확인한 뒤 공급사를 호출한다. 격리 개발 환경의
모의 공급사 로그에는 생성한 접수 ID와 건수만 남긴다. 자세한 수신자 결정과 실제 결과 조회는
[학생 도메인](../domain/student-core.md#수강-등록과-계정-안내)을 따른다.

워커는 Solapi의 접수 건수와 전건 거절 예외를 구분해 기록한다. 전건 거절이면 차감을 되돌리고,
일부 접수·응답 유실은 미확정으로 보존해 중복 발송을 막는다. 공급사가 반환한 단건 메시지 ID는
메시지로, 그룹 ID는 그룹으로 조회한다. 기존 이력은 당시의 그룹 조회 방식을 사용한다.

| Trigger | 설명 | 수신자 | 발송 순간 |
|---------|------|--------|----------|
| registration_approved_student | 가입/계정 로그인 정보 안내(학생) | 학생(학생 번호 없으면 학부모) | 신규 학생의 첫 일반 강의 ACTIVE 수강 확정, 학생 아이디 변경, 학생 전화번호 최초 등록 시 |
| registration_approved_parent | 가입/계정 안내(학부모) | 학부모 | 신규 학생의 첫 일반 강의 ACTIVE 수강 확정, 학부모 전화번호 변경/계정 연결 시 |
| password_find_otp | 대표 본인 인증 | 해당 학원의 확인된 대표 번호 | [학원 대표 본인 인증](../domain/account-recovery.md#학원-대표-본인-인증)에서 아이디 확인 또는 비밀번호 변경을 요청할 때만 사용한다. 학생용 레거시 요청은 410을 유지한다. |
| password_reset_student | 비밀번호 변경/재설정(학생) | 학생(학생 번호 없으면 학부모) | 관리자/선생님/본인 비밀번호 변경 또는 재설정 시 |
| password_reset_parent | 비밀번호 변경/재설정(학부모) | 학부모 | 관리자/선생님/본인 비밀번호 변경 또는 재설정 시 |

### AUTO_DEFAULT — 학생 행동 즉시 통보 (자동 기본 on, 선생이 설정에서 끌 수 있음)
| Trigger | 설명 | 수신자 | 발송 순간 |
|---------|------|--------|----------|
| clinic_reservation_created | 클리닉 예약 완료 | 학생이 직접 예약하면 학생+학부모 | 예약 생성(booked/pending) 시 |
| clinic_reservation_changed | 클리닉 예약 변경 | 학생이 직접 변경하면 학생+학부모 | 예약 변경 시 |
| clinic_cancelled | 클리닉 예약 취소 | 학생이 직접 취소하면 학생+학부모 | 상태 → cancelled |
| clinic_check_in | 클리닉 등원/지각 등원 | 직원 선택(학생/학부모/둘 다) | 상태 → attended, 실제 `checked_in_at` 기록 시 |
| clinic_check_out | 클리닉 하원 | 직원 선택(학생/학부모/둘 다) | 정상 등원 또는 명시 확인한 미등원 하원의 별도 `checked_out_at` 기록 시. 승인된 공용 `clinic_info` 봉투에 하원 전용 본문을 담아 요청 |
| clinic_absent | 클리닉 결석 | 직원 선택(학생/학부모/둘 다) | 확인 팝업 승인 후 상태 → no_show, 1회만 요청 |
| clinic_reminder | 클리닉 시작 N분 전 또는 스태프 재촉 | 자동은 학생, 수동은 직원 선택(학생/학부모/둘 다) | EventBridge `academy-v1-send-clinic-reminders` → `send_clinic_reminders`; 수동은 1회 또는 사용자 간격 반복, 같은 날 최대 22:00. 명시적 재클릭은 매번 독립 occurrence |
| clinic_self_study_completed | 클리닉 자율학습 완료 | 학부모 | 자율학습 완료(`completed_at`) 시. 하원과 별도 이벤트 |
| clinic_result_notification | 클리닉 보충 결과 | 학생·학부모 | 시험·과제별 통과, 교사 완료 또는 면제 확정 시 |
| counseling_reservation_created | 상담 예약 완료 | 학부모 | 상담 예약 시 |
| video_encoding_complete | 영상 인코딩 완료 | 스태프(업로더) | 인코딩 완료 시. 해당 학원의 알림톡 설정이 활성이고 영상·업로더 소속이 일치해야 한다. 공용 owner의 동일 트리거에서 승인된 ID와 본문을 함께 사용하며 사이트 링크는 발신 학원의 대표 도메인을 따른다. |

### MANUAL_DEFAULT — 선생 검토 필요 (수동 기본, preview→confirm 또는 설정에서 자동화 가능)
| Trigger | 설명 | 수신자 | 발송 순간 |
|---------|------|--------|----------|
| exam_score_published | 성적 공개 | 학부모 | 선생이 수동 발송 |
| weekly_class_guide | 정규 차시 주간 성적·과제 안내 | 선택 학생의 학부모 | 권한 있는 교직원이 미리보기를 확인해 확정한다. 워커는 미리보기와 같은 공용 승인 성적 템플릿 한 개만 허용한다. 긴 안내는 요약과 학부모 로그인 링크를 사용한다. [공개 범위와 재시도](../domain/weekly-class-guide.md) |
| exam_not_taken | 시험 미응시 | 학부모 | 선생이 수동 발송 |
| retake_assigned | 재시험 배정 | 학부모 | 선생이 수동 발송 |
| assignment_not_submitted | 과제 미제출 | 학부모 | 선생이 수동 발송. 배치 명령은 있으나 운영 스케줄 미등록이므로 자동발화는 `manual_only` |
| assignment_registered | 과제 등록 알림 | 학부모 | 선생이 수동 발송 |
| assignment_due_hours_before | 과제 마감 N시간 전 | 학부모 | 스케줄러 미구현, `manual_only` |
| withdrawal_complete | 퇴원 안내 | 학부모 | 선생이 수동 발송 |
| check_in_complete | 일반 강의 입실 | 학부모 | 출결 알림 수동 확정 또는 무브먼트휘에서 명시적으로 예약한 정규 강의의 시작 1시간 후 확인된 입실. [정규 차시 예약](../domain/attendance.md) |
| absent_occurred | 일반 강의 결석 | 학부모 | 출결 알림 수동 확정 또는 무브먼트휘에서 명시적으로 예약한 정규 강의의 시작 1시간 후 확인된 결석. [정규 차시 예약](../domain/attendance.md) |
| monthly_report_generated | 월간 리포트 생성 | 학부모 | 선생이 수동 발송 |
| school_report_request | 학교 성적 제출 요청 | 선택한 미제출 학생만 | 선생이 회차별 취합 화면에서 미리보기 후 수동 확정. `manual_only`; 앱 알림과 별개 |
| exam_scheduled_days_before | 시험 D-N 리마인더 | 학부모 | 스케줄러 미구현, `manual_only` |
| exam_start_minutes_before | 시험 시작 N분 전 | 학부모 | 스케줄러 미구현, `manual_only` |
| lecture_session_reminder | 수업 리마인더 | 학부모 | 스케줄러 미구현, `manual_only` |
| payment_complete | 결제 완료 | 정성원영어 학생 우선 | 전환 후 신규 완납만 |
| payment_due_days_before | 결제 예정 D-N | 학부모 | 스케줄러 미구현, `manual_only` |

### DISABLED — 비활성 (정책상 의미 없는 트리거)
| Trigger | 사유 |
|---------|------|
| class_enrollment_complete | 수강등록=행정작업, 알림 의미 없음 |
| enrollment_expiring_soon | 미구현 |
| student_signup | 레거시 |

## 핵심 원칙

공용 발신 계정으로 보낸 알림의 원학원을 삭제하면 발송 기록 ID, 본문, 업무 키와 발송 결과를
보존하고 원학원 ID를 `NotificationLog.retired_source_tenant_id`에 남긴다. 이 기록은 발신 계정
직원의 발송 이력·등록 안내·수신자 연락처 조회나 요금 처리 대상에서 제외한다.
처리 중, 재시도 가능 또는 결과 확인 대기 중인 대리 발송이 있으면 원학원 삭제를 보류한다.
발송이 성공이나 확정 실패로 종료된 뒤 학원 삭제를 재시도할 수 있다.
원학원 삭제와 귀속 기록은 한 트랜잭션으로 처리한다. 기존 직접 발송과 활성 원학원의
대리발송은 기존 조회 범위를 따른다. 이전에 귀속을 잃은 기록의 출처는 추정하지 않는다.
원학원 삭제 전 같은 DB의 쓰기·조회 프로세스에 이 버전을 적용하고, 보존 기록이 생긴 DB를
이 필드를 모르는 버전으로 되돌릴 때는 먼저 조회 격리를 검증해야 한다.
1. **저장과 발송은 분리.** 학생 마스터 생성·가입 승인만으로는 발송하지 않는다. 신규 학생의 첫 `Enrollment.status=ACTIVE` 확정은 실제 수업 참여 확정이므로 계정 안내를 발송한다.
2. **SYSTEM_AUTO 외에는 사용자가 투명하게 보고 테넌트별로 통제 가능.** 한 학원의 선택을 다른 학원이나 공통 기본값에 복사하지 않는다.
3. **일반 강의와 클리닉 정책 절대 분리.**
4. **숨겨진 자동 발송 금지.** 모든 발송 경로가 설정 콘솔에 노출.
5. **검증 채널 알림톡 only.** 제품·고객·운영 경로 모두 SMS/LMS를 실발송하지 않는다. 공급자와 인증 키는 공용 Solapi만 사용한다. 기본은 공용 owner 채널이며, 운영자가 공급자 실조회로 새 `AlimtalkChannelBinding`을 만든 tenant만 본문 지문이 같은 승인 템플릿 매핑을 통해 자기 카카오 채널을 사용한다. 과거 `Tenant.kakao_pfid`, tenant provider, 자체 API 키는 읽지 않는다. 운영 오류는 [운영 점검 절차](../operations/runbooks/incidents.md)에 따라 내부 감사 로그에만 기록한다.
6. **fallback 금지.** exact trigger의 공용 승인 템플릿 또는 명시 unified category 템플릿이 없으면 발송하지 않는다.
7. **비알림톡 입력 실패 폐쇄.** SMS/LMS와 알 수 없는 `message_mode`를 알림톡으로 보정하지 않는다. 신규 코드에는 SMS 발송·enqueue 호환 callable이나 `sms_allowed` capability를 만들지 않는다.
8. **클리닉 하원과 학습 완료 분리.** `clinic_check_out`은 `checked_out_at`과 `checkout_mode`, `clinic_self_study_completed`는 `completed_at`을 소유한다. `arrival_not_recorded`는 등원 상태/시각을 만들지 않는다. 하원은 승인된 공용 `clinic_info` 봉투에 하원 전용 본문·실제 시각을 담고, 다른 trigger나 SMS/LMS로 대체하지 않는다.

   보충 결과는 커밋 후 ClinicLink의 등록·학원·강좌·차시와 처리 시각·유형을 대조한다.
   승인이 유지된 clinic_info 카드에 방문 일정 안내가 아님을 밝히고 처리일·시각을 표시한다.
   수업 차시 번호로 클리닉 일정을 조회하지 않는다. 본문에는 강좌·차시와 해당 시험·과제명,
   처리 결과를 먼저 넣는다. 통과 시 해당 기록의 점수를 사용하고 재시험을 구분한다.
   교사 완료와 면제는 점수·합격을 추정하지 않는다. 내부 메모는 공개하지 않는다.
   과거 기본 문의 문구는 발송 시 대체하며 학원 편집 문구는 결과 뒤에 붙인다.
   저장 템플릿·기존 이력은 변경하거나 재발송하지 않는다. 자동 발송 설정과 연락처 검증을 유지한다.
   동일 링크·처리 시각·유형과 수신 대상에 대한 재시도는 같은 업무 키를 사용한다.
   같은 차시의 다른 항목은 별도 발송한다. 커밋 시 취소되었거나 소속이 다른 건은 발송하지 않는다.
   실패 시 실제 발송 기록과 최신 보충 상태를 확인한 뒤 재안내한다.
   회귀 검증은 `tests/test_clinic_result_notices.py`에서 수행한다.
   **학교 성적 제출 요청 기본형**은 `school_report_request`에 연결된 전용 공용 owner 승인
   양식만 사용한다. 다른 trigger에 연결된 SID나 통합 양식은 쓸 수 없다. 전용 양식은
   실제 승인본과 같은 본문·변수로 등록한다. 기존 본문 링크형은 학교 앱 링크(`#{사이트링크}`)와
   회차(`#{시험명}` 또는 `#{학년도}`, `#{학기}`, `#{시험회차}`)를 포함해야 한다.
   강조형은 `school_report_card.py`의 전용 시스템 양식만 허용한다. 공용 계정에서
   공급사의 승인 상태·채널·양식 ID, 이용안내 분류 `004001`, 변수 네 개, 제목·본문과
   모바일 및 PC 웹 링크 버튼의 지문을 대조한 뒤 연결한다. 학원과 학생의 이름,
   시험명 및 주소는 발송 건마다 서버가 정한다. 주소 변수 `#{성적표제출주소}`는
   버튼에만 넣고 등록된 `https://`를 중복하지 않는다. 본문 링크와 혼용하지 않는다.
   미리보기와 확정은 제출 상태를 다시 확인하며 자동 발송·참관 사본은 금지한다.
   전용 양식은 채널 등록 목록에 유지하고 일반 알림톡 발송 상태 판정에서는 제외한다.
   학원 전용 채널에 이 양식의 승인 매핑이 없거나 본문 지문이 다르면 성적표 요청만 차단한다.
   학원명·시험명·사이트링크 세 변수로 승인받은 이용안내 양식을 복제할 때는
   공급사 분류 `004001`을 확인하고 그대로 사용한다.
   교직원이 직접 작성을 명시한 경우에만 별도 `school_report_memo` 이벤트로
   승인된 성적표 안내의 `#{선생님메모}`에 제출 안내를 담는다. 학원·학생·시험 회차와
   하단 제출 URL은 서버가 정한다. 기본형 사용 가능 여부와 해당 성적표 안내 채널을
   모두 확인하며, 미승인·미연결이면 중단한다. 기본형 대체 발송, 자동 발송, 참관,
   보호자 대체 발송은 허용하지 않는다. 이전 미리보기와 새 미리보기는 서로 대체하지 않는다.
   사진 한 장 요청도 직접 작성 승인 양식을 사용한다. 교직원이 사진용 문구를 확인한
   경우에만 회차가 담긴 학생앱 주소를 전송한다. 원본이 없는 회차만 허용하며 점수만
   입력한 학생도 포함할 수 있다. 공통 승인 경로와 수신자 대조, 발송 한도와 동일 업무
   중복 방지를 유지한다. 예약은 명시적으로 요청한 시각에만 실행한다. 학생 또는 학부모
   계정 로그인을 거쳐 본인이나 연결된 자녀만 제출할 수 있다.
   전체 업무 흐름은 [학교 성적 취합](../domain/school-report-collection.md)을 따른다.
위 정성원영어 수신자 예외를 제외하면 본인 번호가 없는 식별자 계정(`uses_identifier=True`)은 기존 전화번호 필드에 값이 남아 있어도 본인 수신 대상에서 제외한다. 보호자 수신은 별도 선택한 보호자 연락처를 사용한다. 직접 발송·예약·출결·Q&A 미리보기와 실제 접수에 같은 기준을 적용한다. 본인과 보호자 모두 발송 대상인 경우 번호가 있는 역할만 접수한다. 번호가 하나도 없으면 직접 발송은 422와 접수 0건을 반환한다. 계정 안내에서 허용된 보호자 경로는 유지한다. 번호 없음 대체값 `01000000000`은 공급사에 전달하지 않는다.

워커는 학생·보호자 대상 메시지의 공급사 호출 직전에 업무 학원·학생 ID·수신 역할로 현재 연락처와 원본 목적지를 대조한다. 번호가 바뀌거나 없어지면 `recipient_contact_changed`로 종료하고 차감을 되돌린다. 새 수신번호로 자동 전환하거나 같은 예약을 재전송하지 않는다. 교직원은 연락처를 확인하고 필요할 때 새로 미리보기·발송한다. 과거 발송 영수증과 원본 업무키는 보존한다. 최근 30분 동안 같은 업무 학원에서 서로 다른 두 건 이상이 워커 모듈 누락으로 재시도 대기에 들어가면 기존 발송 상태 경보에 학원 코드와 건수만 표시한다.

9. **성적 알림 수신자는 발송자가 선택하며 미확정 상태를 추정하지 않는다.** `grades` 수동 발송과 `exam_score_published`·`monthly_report_generated` 미리보기는 `send_to=parent`와 `send_to=student`를 모두 허용한다. 화면에서는 학생과 보호자를 독립적으로 선택할 수 있고, 둘 다 선택하면 각 수신자 경로를 별도로 사전검사한 뒤 발송한다. 점수가 `null`이면 교사가 `NOT_SUBMITTED`를 명시한 경우에만 미응시·미제출로 표시하고, 그 외 미입력 항목이 하나라도 있으면 성적 발송 진입점에서 실패 폐쇄한다. 미입력을 0점·불합격·보충 필요로 변환하지 않는다. `grades` 수동 발송은 서버가 해석한 전체 수신 학생 ID와 `alimtalk_extra_vars_per_student`의 키가 정확히 일치하고 각 학생의 비어 있지 않은 `_body_subst`가 있을 때만 허용한다. 누락·초과·잘못된 키나 본문이 있으면 공용 `raw_body` 또는 첫 학생의 전역 성적값으로 대체하지 않고 미리보기와 confirm을 모두 차단한다.
10. **학부모 계정 알림의 자녀 문맥은 명시적이다.** 학생 상세에서 시작한 학부모 비밀번호 재설정은 그 exact 학생만 안내 변수와 감사 target에 사용한다. 학부모 본인 변경처럼 학생 문맥이 없는 `password_reset_parent`는 학부모 계정 정보만 사용하며, 연결 목록의 첫 행·최근 행을 골라 학생 이름이나 아이디를 채우지 않는다.

## 현재 학원 역할과 설정 권한 (2026-12-14)

모든 학원의 활성 교직원(`owner/admin/teacher/staff`)은 학생·학부모 알림톡의
사전검사, 미리보기·확정, 직접·예약 발송, 예약 조회와 대기 건 취소를 수행한다.
수강 등록 안내와 학교 성적표 요청도 같은 권한을 사용한다. 일반 직원·조교가
발송 단계에서 거절되지 않도록 현재 학원의
`TenantResolvedAndStaff`와 `user_has_active_staff_access` 판정으로 통일했다.
다른 학원의 역할, 전역 `is_staff/is_superuser` 표시는 근거가 되지 않는다.
활성 멤버십이 없거나 학생·학부모이면 발송을 거절한다. 학원 전체 알림톡 사용 여부와
자동발송 설정 변경은 계속 `owner/admin` 전용이다. [주간 안내와 출결 알림](../domain/weekly-class-guide.md)은
기능이 제공되는 학원의 활성 교직원이 강의별 위임 없이 사용한다.

`GET /messaging/info/`의 `can_manage_messaging`도 같은 판정을 사용한다. 설정 저장
403은 기존 활성화 상태·자동발송 config를 보존하며 발송을 접수하지 않는다. 대표·관리자는
전역 직원/관리자 표시 없이도 설정 저장→재조회가 가능하다. 가입 역할·채널 바인딩·승인
템플릿·원본 outbox·발송 데이터의 일괄 변경이나 마이그레이션은 없다.

회귀 소유는 `tests/test_messaging_current_role_boundary.py`의 실제 tenant JWT 요청과
기존 messaging 도메인 검사다. 역할별 정상 설정 저장/재조회, 권한 회수·타 학원,
강사·직원의 설정 변경 거부, 수동 발송 진입과 예약 취소를 검사한다.
`apps/domains/messaging/tests/test_send_views.py`는 조교가 선택한 학생·보호자별
발송과 동일 요청 재시도의 저장 건수·큐 등록 대상을 확인한다. 이 권한 검증은 공급자
발송·실제 수신을 실행하거나 도착 성공을 주장하지 않는다. 승인 템플릿·채널과
발송 접수/수신 구분의 기존 규칙은 그대로 적용한다.

## 클리닉 일정 알림 활성화

학생의 예약 생성·일정 변경·예약 취소 세 이벤트만 일괄 활성화할 때는 먼저
`python manage.py activate_clinic_schedule_notifications`로 변경 계획을 확인하고,
동일 명령에 `--apply`를 붙여 적용한다. 이 명령은 `Tenant.is_active=True`이면서
`Tenant.messaging_is_active=True`인 테넌트만 대상으로 아래 세 config만 생성하거나
ON 한다.

- `clinic_reservation_created`
- `clinic_reservation_changed`
- `clinic_cancelled`

다른 `AutoSendConfig`, 학원 전체 메시징 스위치, 메시지 본문과 발송 시점은 변경하지
않는다. 기존 템플릿이 연결되어 있으면 그대로 보존하고, 새 config에만 해당
트리거의 기본 클리닉 템플릿을 생성·연결한다. 삭제 보류 기본 문구나 연결이 빈 기존
config가 있으면 사용자가 명시적으로 문구를 복원·선택할 때까지 전체 적용을 거절한다.
대상 config 중 비알림톡 모드가 한
건이라도 있거나 공용 승인 알림톡 매핑이 없으면 전체 적용을 실패 폐쇄한다. 설정
활성화 자체는 메시지를 발송하거나 과거 이벤트를 재발송하지 않는다.

일반 강의의 개별·일괄 출결 상태 저장과 차시 명단 생성은 알림 발송과 분리한다.
`PRESENT`/`ABSENT` 전환은 `check_in_complete`/`absent_occurred` outbox를 만들지
않으며, 일반 강의 입실·결석 안내는 메시징 도메인의 출결 알림
preview→confirm 경로에서 선생이 명시적으로 확인한 경우에만 생성한다.
두 트리거의 설정 API 구현 상태도 `manual_only`로 표시하며 자동발송 기본 활성화
대상에서 제외한다. 기존 설정·발송 이력은 보존하고 과거 출결을 재발송하지 않는다.

## 검증 채널 라우팅 정책

- 모든 알림톡 큐 payload는 계속 `OWNER_TENANT_ID`와 공용 template ID로 정규화하며, 원 업무 테넌트는 서명된 `source_tenant_id`로 보존한다.
- worker는 공용 template 허용 검증을 먼저 끝낸 뒤 provider 호출 직전에만 `AlimtalkChannelBinding`을 조회한다. binding이 `active`이고 같은 공용 template ID의 `AlimtalkTemplateBinding`이 `APPROVED`이며 source/channel 본문 지문이 같을 때만 tenant PFID/template ID로 치환한다.
- 검수 중(`pending_templates`)에는 공용 owner 채널을 계속 사용한다. 활성 채널은 아래 기준으로 필요한 양식이 빠졌거나 승인·지문 검증에 실패하면 API/UI에 `suspended`로 표시한다. 실제 발송은 요청한 양식마다 검증하고 공용 채널로 우회하지 않는다.
- 메시지 화면의 **알림톡 보내기**와 설정의 **발송 상태 확인**은 같은 학원의 필수 양식을 기준으로 한다. 통합 양식과 가입·인증 등 공용 필수 양식은 항상 포함한다. `TENANT_OPT_IN_AUTO_TRIGGERS`에 속하는 질문 답변 등의 전용 양식은 해당 학원이 그 트리거를 켰을 때만 포함한다. 공용 계정이 선택 양식을 승인해도 사용하지 않는 학원의 일반 발송은 계속 가능하다. 설정 변경은 다음 조회부터 반영한다.
- 활성 채널의 필수 양식은 승인 상태, 비어 있지 않은 전용 양식 ID와 일치하는 비어 있지 않은 전달 지문을 모두 확인한다. 누락 시 운영자가 해당 연결을 복구한 뒤 다시 확인한다. 등록 명령의 전체 승인 목록, 기존 연결·설정·이력, 교직원 발송 권한과 대표·관리자 전용 진단 권한은 유지한다. 진단은 메시지를 보내지 않는다. 회귀 검증은 `apps/domains/messaging/tests/test_tenant_channels.py`의 학원별 선택 여부, 필수 양식 손상, 복구 후 재조회 및 전용 경로 검사를 따른다.
- tenant별 AutoSendConfig는 enabled/delay/본문 메모 등 업무 설정으로만 사용한다. 과거 `Tenant.kakao_pfid`, `messaging_provider`, 자체 Solapi/Ppurio 키와 MessageTemplate 승인 흔적은 새 binding의 출처가 될 수 없다.
- 공급자·API 키·발신번호는 공용 Solapi 설정만 사용하며 tenant별 credential/provider 분기는 복구하지 않는다.
- `send_alimtalk_via_owner()`는 `OWNER_TENANT_ID`의 exact trigger AutoSendConfig에 연결된 APPROVED 템플릿만 사용한다.
- 학원별 기본 **문구**의 삭제·선택 복원은 [메시징 도메인](../domain/messaging.md#기본-문구의-삭제와-복원)을 따른다. 삭제 의도와 기존 자동발송 연결을 보존하며, 이 콘텐츠 관리 작업은 공용 승인 봉투·owner exact 템플릿·공급사 검수 정책을 바꾸지 않는다.
- 대표 복구는 공용 채널의 승인된 정확한 `password_find_otp`와 단일 변수 `#{인증번호}`를 확인한다. 학원 발송 중지나 공용 채널 보류 중에는 접수하지 않는다. 수신자 참관·문자 대체·인증번호 원문 영수증을 허용하지 않는다. 요청별 outbox를 저장하고 워커에서 공급사 접수 결과를 확인한다.
- `password_reset_*` 또는 `password_find_otp`가 `registration_approved_*` 템플릿으로 대체되는 fallback은 금지한다.
- 일반 `notice_payment` 매핑은 비워 둔다. 정성원영어 신규 완납만 전용 자동 발송 경로를 사용한다.
- Community/Q&A 외부 알림톡은 owner의 exact `qna_answered` 고정 문구 템플릿만 사용한다. 학생 이름과 사이트 링크 외 자유문구를 넣지 않으며, provider와 DB가 모두 `APPROVED`가 아니면 발송하지 않는다. 자유양식·출석·성적 봉투로 fallback하지 않고 기존 답변도 소급 발송하지 않는다.

## 수동 발송 요청 식별·재시도와 결과 조회

직접 발송과 과제 미제출 안내는 공급사 호출 직전에 워커에서 과제 상태를 확인한다.
과제 참조가 있는 건은 같은 학원의 원본 outbox와 현재 제출·통과 상태를 대조한다.
이 조회는 API 전용 패키지 없이 실행되며, 워커 회귀 테스트는 일반 직접 발송과
잘못된 과제 참조의 차단을 외부 발송 없이 검증한다.

`POST /api/v1/messaging/send/`는 선택한 학생/학부모 경로의 원본 outbox와
`ManualSendRequest` 접수 기록을 같은 transaction에 저장한다. 외부 큐 등록은
커밋 후에만 실행한다. 요청 본문의 `client_request_id`는 UUID이며 응답과
`GET /api/v1/messaging/log/?request_id=<UUID>`의 `request_id`와 같은 값이다.
기존 호출자가 UUID를 생략하면 서버가 새 UUID를 발급한다. 본문에 잘못된
`request_id` 이름을 보내면 자동으로 새 요청을 만들지 않고 400으로 거절한다.

화면은 동일 작성 내용의 학생·학부모 부분 요청과 응답 유실 후 재시도에서
UUID를 유지한다. 다른 수신 학생, 문구, 양식, 성적 치환값, 예약 시각을 선택하거나
성공한 발송을 명시적으로 다시 보내면 새 UUID를 사용한다. 업무 Tenant 행 잠금과
(tenant, UUID, 수신 경로) 유일 제약으로 최초 접수를 직렬화한다. 동일 UUID의
모든 부분 요청은 최초 요청자와 동일 작성 지문이어야 하며, 다르면 409로 거절한다.
이미 접수된 경로의 재시도는 최초 outbox ID를 재사용한다. 템플릿이나 전화번호가
그 뒤 바뀌어도 outbox·참관 사본을 새로 만들거나 현재 데이터로 재구성하지 않는다.
최초 접수하지 않은 다른 수신 경로는 현재의 권한·승인 봉투·수신자 검증을 거친다.

접수 기록은 요청자 ID, 작성 지문, 원본 outbox ID, 전화번호 제외 건수만 보관하며
본문·전화번호를 복제하지 않는다. 기존 outbox의 종단 개인정보 제거를 유지한다.
이전 발송 행을 backfill하거나 현재 승인 채널·템플릿 매핑을 변경하지 않는다.

| 응답/조회 값 | 의미 |
| --- | --- |
| `accepted_count` | 원본 outbox가 영속 저장되어 요청을 접수한 건수 |
| `enqueued` | outbox에 실제 SQS 접수 시각이 기록된 건수 |
| `scheduled` | 예약 또는 즉시 재시도 대기·큐 등록 중인 건수(기존 필드 유지) |
| `enqueue_failed`, `cancelled_count` | 저장된 큐 등록 실패·취소 건수 |
| `provider_accepted_count` | 같은 요청의 실제 `NotificationLog.sent`·성공 기록, 공급사 발송 접수 |
| `provider_pending_count`, `provider_failed_count`, `provider_ambiguous_count` | 저장된 공급사 처리 중·실패·접수 여부 확인 필요 상태 |
| `delivered_count` | 요청 집계에서는 `null`; 공급사 접수를 수신 완료로 추정하지 않음 |

정확한 요청 필터의 `request_trace`는 로그가 아직 없어도 영속 접수/대기 상태를
반환한다. 상태·페이지 필터는 결과 행만 제한하고 요청 전체의 접수 단계는 유지한다.
owner/admin은 허용된 동일 tenant의 요청을, 그 외 직원·강사는 본인 요청만 조회하며
기존 로그 저장값의 비식별화와 본문·공급사 식별자 권한을 유지한다. 조회 권한이 있는
교사·조교의 현재 업무 연락처는 전체 표시하며, 과거 수신 기록과 분리한 API 계약은
[발송 기록](../domain/messaging-delivery-log.md)을 따른다. 존재하지 않거나 접근할 수
없는 UUID는 동일한 빈 결과와 `request_trace=null`로 반환한다. 다른 tenant로
넘어가거나 UUID 접두사로 별도 요청을 합치는 fallback은 없다.

발송 가능한 전화번호가 없으면 422로 거절하며 성공 접수를 표시하지 않는다.
DB 실패·검증 거절·transaction rollback은 receipt/outbox와 커밋 후 큐 호출을 모두
남기지 않는다. 커밋 후 큐의 일시 실패는 원본 outbox의 재시도 대기 상태를 유지한다.
확정 큐 등록 실패는 접수 기록과 실패를 함께 반환하므로 동일 UUID 재전송으로
새 outbox를 만들지 않는다. 이미 접수한 예약 시각이 지나도 원본 기록은 조회·재사용할
수 있지만 새 요청의 과거 예약은 거절한다. 기존 common owner/검증 채널과 exact
승인 봉투 gate, 안정 occurrence/business key, provider 호출 전 claim,
`ambiguous`의 자동 재발송 금지를 모두 유지한다. 확정 미접수 실패의 기존 재시도는
허용하며 공급사 exactly-once를 보장한다고 표현하지 않는다. 실제 수신 결과의
개별 조회는 기존 13-A 계약을 따른다.

차시 성적 안내가 생성한 과제 ‘미제출’은 접수할 때 학생별 배정과 대조한다.
이전 미제출 판정 뒤에 사진이 새로 도착했거나 교사가 제출을 통과시킨 경우
교사는 성적표를 다시 열어 최신 내용을 확인할 수 있다. 정상 미제출 대상의 즉시
발송과 예약은 모두 지원한다. 새 접수에는 해당 배정의 식별자만 보관하며, 만기
처리와 공급사 호출 직전에 동일 tenant·차시·학생의 판정을 다시 읽는다. 달라진
수신자의 원본과 참관 사본만 중단하고 나머지 수신자의 예약은 진행한다. 큐에
들어가기 전 중단은 요청 기록의 취소 건수에 나타난다. 큐 접수 이후 중단의
공급사 기록에는 `grade_homework_review_changed`가 남으며 공급사 호출과
크레딧 차감은 없다. 다시 보내려면 차시 성적표에서 새 요청을 연다. 이전에
저장된 예약에는 정확한 배정 참조가 없어 그대로 처리한다. 점수·과제 판정·본문은
자동 변경하지 않는다.

검증은 정상 요청→원본 접수/큐→공급사 기록→요청 필터 reload, 학생·학부모 부분
재시도, 응답 유실, 최초 데이터 보존, PostgreSQL 동시 요청, 다른 작성값/요청자
409, rollback 외부 호출 0, 강사 마스킹/tenant 격리, 중복 SQS의 두 번째 공급사
호출 0와 `ambiguous` 보존을 포함한다. 프런트엔드 동선은
[메시징 운영 흐름](https://github.com/guswls3028-art/academy-frontend/blob/main/docs/MESSAGING-OPERATIONS.md)을 따른다.

## 수강 등록 안내의 큐 처리 확인

일반 워커에서 큐 삭제가 실패하면 운영 감사 로그에 업무 키의 지문을 남긴다. 업무 키가 확정되기 전에 거부한 메시지는 SQS가 부여한 메시지 ID로 지문을 만든다. 5분 주기 발송 상태 점검은 최근 30분 동안 서로 다른 작업 두 건 이상에서 삭제가 실패하면 기존 운영 보고에 건수와 시간 범위를 표시한다. 같은 작업의 재시도는 한 건으로 센다. 반복 실패 건수는 점검 감사의 `repeated_failures`에 기록한다. 운영자는 발송 결과와 별도로 DLQ 적체와 재시도 결과를 조회할 수 있다.

메시징 워커는 SQS 삭제가 성공하면 해당 메시지의 중복 방지 잠금을 해제한다. 삭제 실패 때에는 잠금 만료 후 같은 메시지를 다시 처리하며 이미 저장된 발송은 업무 키로 확인한다. 발송 전 차감 오류처럼 안전하게 재시도할 수 있는 경우에는 삭제와 별개로 잠금을 해제한다.

격리 개발 검증은 학생만 선택한 등록과 학부모만 선택한 등록을 다른 합성 학원에서 각각 실행한다. 두 역할 모두 유효한 계정과 연락처를 가진다. 선택한 역할의 결과는 해당 계정과 연락처 지문에 결속하고, 제외한 역할은 건너뜀으로 저장하며 발송 작업을 만들지 않는다. 전용 mock 워커는 지정된 한 가족의 결과를 저장한 뒤 같은 SQS 메시지를 다시 수신한다. 업무 키와 기존 발송 로그가 일치하면 공급사 호출을 반복하지 않고 큐 삭제를 확인한다. 감사 기록에는 mock 접수와 성공한 삭제를 원 학원·공용 발송 학원·역할별 수신자·로그 ID에 연결한다. 연락처, 본문, 로그인 정보는 보관하지 않는다.

## 업무별 미리보기와 확인 재시도

출결·범용 수동 알림의 `preview → confirm`은 같은 tenant와 화면 종류의 토큰만
받는다. 승인 봉투와 권한 검사는 기존대로 적용한다. `sent_count`는 레거시 **SQS
접수** 건수이며 실제 수신 완료가 아니다. `accepted_count`는 영속 outbox 접수,
`pending_count`는 큐 처리 대기를 뜻한다. 확정 실패·차단 건수도 함께 반환한다.

첫 confirm에서 원본 outbox와 토큰 소비를 원자 저장한다. 사용된 토큰에는 본문·번호
대신 outbox ID와 차단 건수만 24시간 보관하며, 같은 토큰 재확인은 원래 batch와
현재 처리 상태를 반환한다. 새 outbox·SQS·공급사 호출을 만들지 않는다. 이전 버전의
접수 증거가 없는 소비 토큰은 재발송하지 않고 기록 확인을 안내한다. 미사용 토큰은
기존 5분 만료를 유지하고 만료/업무 상태 변경은 각각 `preview_expired`와
`preview_changed`로 재미리보기 경로를 제공한다. 기존 개인정보 삭제와 만료 정리,
공급사 `ambiguous` 자동 재발송 금지는 유지한다.

퇴원 처리 직후의 `withdrawal_complete` 미리보기만 같은 학원의 삭제된 학생을
조회하며 재원생은 제외한다. 일반 성적·과제·출결 발송은 기존 활성 학생 범위를
유지한다. 퇴원 시점을 토큰에 함께 저장하고 confirm에서 다시 비교하므로
복원·재퇴원된 학생에게 오래된 퇴원 안내를 새로 접수하지 않는다. 승인된 퇴원
고정 봉투는 변경하지 않으며 설정/미리보기 자체로 발송하지 않는다.

검증: 실제 삭제 상태 → 미리보기 → confirm → 원본 outbox → 같은 토큰 재조회,
응답 유실 후 새 큐 호출 0, rollback 토큰 미소비, 다른 화면/tenant 거절,
복원·재퇴원 거절, 번호/본문 제거와 TTL을 회귀 테스트한다.

## 안전장치 체계

공용 채널, 승인 템플릿 또는 참관 사본 정책이 공급사 호출 전에 발송을 거절하면 워커는 원천 테넌트·업무 키·수신자 지문·원천 객체와 실패 사유를 하나의 트랜잭션에 기록한 뒤 큐 수신을 확인한다. 저장에 실패하면 SQS가 재전달한다. 동일한 업무 키로 재전달해도 최초 확정 결과와 차감액을 유지한다.

학생별 계정 안내 내역에서도 공급사 접수와 최종 전달을 구분한다. 교직원의 명시적
최종 결과 조회는 기존 `logs/{id}/?verify_provider=true`를 사용하며 자동 재발송이나
비밀번호 변경을 하지 않는다. Solapi `3058`은 “전송경로 없음”으로 표시하고 등록
번호 확인을 안내한다. 해당 코드만으로 카카오톡 미가입·채널 차단 여부를 단정하지
않는다. 최종 상태는 SDK의 선택적 `status` 문자열보다 공급사 결과 코드를 기준으로
판정한다. 근거: [Solapi 상태 코드](https://solapi.com/guides/message-status-codes).
최초 안내 접수가 누락된 학생의 교직원 복구는 [학생 생성 계약](../domain/student-creation.md)의
대기 상태·부분 outbox 롤백·기존 접수 재사용 경계를 따른다.
1. **Tenant.messaging_is_active** — 대표·관리자가 화면에서 직접 제어하는 학원 전체 on/off. 신규·기존 사용 중 학원은 기본 on이며 개인 고객의 선호를 코드나 운영 환경변수에 넣지 않는다.
2. **AutoSendConfig.enabled** — 트리거별 DB on/off (설정 콘솔에서 제어)
3. **TRIGGER_POLICY** — 코드 레벨 정책 분류 (SYSTEM_AUTO는 토글 비활성화)
4. **is_event_dry_run()** — `MESSAGING_DRY_RUN_TRIGGERS` 환경변수로 이벤트 생산 자체를 dry-run한다. 상시 persistent development는 제품의 저장→outbox 생명주기를 실사용 형태로 검증해야 하므로 이 값을 비워 두고, API와 전용 Messaging worker의 `SOLAPI_MOCK=true`가 공급자 호출·비용을 차단한다. preprod와 운영자가 명시한 dry-run의 기존 동작은 바꾸지 않는다.
5. **check_recipient_allowed()** — `MESSAGING_RECIPIENT_DENYLIST`의 운영 차단번호를 우선 거부하고, 테스트 환경에서는 `MESSAGING_TEST_WHITELIST`로 추가 제한한다. API enqueue와 워커 소비 입구에서 검사하며 공용 Solapi 호출 직전에도 다시 검사한다.
6. **NotificationPreviewToken** — preview→confirm 핸드셰이크 (최초 접수 1회, 미사용 5분 TTL·소비 후 비개인 접수 증거 24시간). confirm 성공 즉시 수신자/본문을 비우며, 1분 주기 `process_scheduled_notifications`가 만료 행을 회당 500건 정리한다. 수동 대량 정리는 `python manage.py purge_expired_notification_preview_tokens [--dry-run]`을 사용한다.
7. **멱등성 키** — business_idempotency_key (trigger + student_id + 날짜)
8. **일반 강의 출결 수동 발송 경계** — 출결 상태 PATCH·일괄 출석·차시 명단 생성은 자동 outbox를 만들지 않는다. 입실·결석 안내는 `NotificationPreviewToken`을 사용하는 출결 알림 preview→confirm 경로만 허용한다.
9. **계정 알림 event metadata** — `registration_approved_*`, `password_*` 발송은 큐 payload에 원 trigger를 `event_type`으로 싣는다. `NotificationLog.message_body` 보안 마스킹과 운영 추적은 이 값에 의존한다.
   신규 계정의 초기 안내값은 암호화해 보관한다. 수신자별 선택을 받는 수강 등록은 첫 수강 결정과 역할별 발송 작업을 함께 저장하고 초기 대기를 해제한다. 기존 자동 등록 경로는 필요한 outbox를 모두 확보한 뒤 초기 대기를 해제한다. 아이디 변경, 비밀번호 변경, 학생 전화번호 최초 등록은 기존 SYSTEM_AUTO 규칙을 따른다.
   첫 수강 계정 안내는 legacy `AutoSendConfig.enabled`의 영향을 받지 않는다. 선택된 역할별로 공용 owner의 정확한 APPROVED 템플릿이 있어야 발송한다.
10. **DB dispatch/outbox** — 수동·시스템·영상·매치업·커뮤니티의 즉시 발송과 `AutoSendConfig.delay_mode` 예약 발송은 모두 `ScheduledNotification`을 먼저 저장한다. product producer의 `enqueue_alimtalk()` 직접 호출은 금지한다. `dispatch_key`에서 안정 occurrence key를 만들고 `pending → dispatching → sent(SQS 접수)`로 전이한다.
11. **SQS enqueue 복구** — transient enqueue 실패는 30초 지수 백오프, 최대 8회 재시도한다. `dispatching` 5분 stale claim도 같은 dispatch key로 회수한다. 입력 오류와 일반 알림의 업무 tenant 전체 발송 중지는 SQS 호출·재시도 없이 즉시 terminal `failed`로 전이해 payload를 제거하며, transient 재시도 소진도 terminal `failed`다. 첫 수강 계정 안내 2종은 운영 중지 중 15분 간격 `pending`으로 보류해 일회용 비밀번호를 잃지 않는다.
12. **provider 호출 경계** — 워커는 공급사 호출 전에 `NotificationLog.status=sending`을 영속화한다. `sending` 이후 crash/중복 SQS는 공급사를 다시 호출하지 않는다. 같은 SQS 메시지 재전달은 `sending→ambiguous`로 원자 승격하며 차감액을 유지한다. timeout처럼 접수 여부가 불명확한 결과와 함께 operations의 `action_required`로 운영 확인한다.
13. **provider 결과/크레딧 추적** — 성공 응답 group/message id는 `provider_message_id`에 저장한다. 크레딧 예약/롤백은 NotificationLog와 함께 멱등 처리하며 `ambiguous`는 자동 환불하지 않는다.
13-A. **접수와 최종 전달 분리** — `NotificationLog.status=sent`와 provider ID는 공급사 접수 근거다. 권한 있는 교직원이 상세에서 명시적으로 최종 상태를 확인할 때만 저장된 group ID로 Solapi 메시지 목록을 read-only 조회한다. provider `2000`은 접수, `3000`은 통신사 결과 대기, 모든 메시지의 `4000`만 최종 전달 성공이며 다른 terminal 코드는 실패다. 조회 오류는 접수 상태를 전달 성공으로 승격하지 않는다. provider 호출 경계 뒤 응답을 받지 못해 ID가 없는 `ambiguous`는 저장된 원문 오류의 종류와 관계없이 사용자 projection을 `provider_unconfirmed`로 유지한다. 조회 식별자가 실제로 없으므로 최종 상태는 추측하지 않고 확인 불가로 표시하며, 자동 재발송·환불·상태 강제변경 없이 operations의 전체 미확정 수에 남긴다.
14. **outbox 개인정보 보존 최소화** — `ScheduledNotification.payload` 원문은 재시도 가능한 `pending/dispatching` 동안에만 보존한다. `sent/cancelled/terminal failed` 전이 시 수신번호, 본문, 치환값, 이름을 제거하고 전달 식별 메타데이터만 남긴다. 비-object legacy payload는 포렌식 원형을 보존한 채 terminal failed로 격리한다.
15. **계정 target key 무전화번호 원칙** — 학생/학부모 계정 알림의 `target_id`는 `student:{student_id}`, `parent:{student_id}`, `parent-account:{parent_id}`만 사용한다. 저장 어댑터와 API는 legacy `parent:{student_id}:{phone}` suffix를 제거한다.
16. **첫 수강 계정 안내 멱등성** — 변경 배포 후 생성된 학생만 암호화된 pending 안내를 가진다. 학생-only 등록·가입 승인·학생 Excel 등록은 발송하지 않는다. 수강 bulk 등록, 수강 Excel 등록, `PENDING|INACTIVE → ACTIVE` 전이에서 커밋 후 pending 안내를 확인하며, 계정 target 기반 outbox가 이미 있으면 재사용한다. 모든 유효 수신자 outbox 확보 전에는 암호문을 유지하고 동일 수강 요청으로 재시도한다. 기존 학생과 두 번째 이후 수강은 pending 값이 없으므로 발송하지 않는다.
17. **업무 tenant 긴급 중지** — `MESSAGING_DISABLED_TENANT_IDS`는 확인된 오발송·중복 확산 같은 긴급 사고에만 원 업무 tenant 기준으로 API enqueue와 워커 소비를 모두 중단한다. 일반 알림은 terminal 처리하지만 `registration_approved_student|parent` outbox는 암호화된 업무 payload를 `pending`으로 유지하고, 이미 SQS에 들어간 동일 이벤트는 12시간 visibility 연장으로 보류한다. 해제 전에는 outbox·SQS·DLQ·provider pending과 연락처 정본을 확인한다. 화면은 이 운영 hold를 고객 설정과 구분해 표시하며 고객 토글이 이를 덮어쓰지 못한다.
18. **공용 owner와 고객 설정 분리** — 공용 owner tenant는 승인 채널 인프라의 소유자일 뿐 고객별 전체 사용 설정의 전역 기준이 아니다. owner 학원이 자기 알림톡을 꺼도 다른 업무 tenant의 발송·계정 복구는 계속되며, owner 경계에서 전역으로 공유되는 차단은 테스트 tenant와 긴급 운영 hold뿐이다.
19. **공급자 계정 일일 브레이크** — 시간당 tenant 한도와 별개로 모든 업무 tenant가 공유하는 공급자 계정에 KST 날짜 기준 `MESSAGING_PROVIDER_DAILY_DISPATCH_LIMIT`(기본 900) 한도를 적용한다. `ScheduledNotification.last_attempt_at` 예약과 outbox가 없는 legacy `NotificationLog`를 중복 없이 합산하며, 한도에 도달한 신규 outbox는 실패/폐기하지 않고 다음 날 00:05 KST로 이월한다. PostgreSQL transaction advisory lock이 tenant 간 동시 claim을 직렬화하며 owner tenant 행의 존재 여부에는 의존하지 않는다. 공급자가 `QuotaExceeded` 또는 `NotEnoughBalance`로 접수 전 거절하면 provider ID·차감이 없는 확정 실패로 닫고 `ambiguous`로 남기지 않는다. 자동 재발송은 하지 않는다.
20. **개인정보 없는 incident trace** — outbox와 worker log는 원문 번호 대신 `MESSAGING_TENANT_BINDING_KEY` HMAC `recipient_fingerprint`를 저장하고, `origin_type`/`origin_id`로 Excel job·수동 batch·domain object를 연결한다. terminal payload에는 이 비식별 메타데이터와 기존 dispatch/business key만 남긴다. 키 순환 중 조회는 fallback key 지문도 함께 계산한다.
20-A. **tenant 채널 등록·검수·테스트** — `configure_tenant_alimtalk_channel`은 dry-run 기본이며 tenant code를 정확히 1건으로 확정하고 공용 Solapi 계정에서 새 channel ID가 실제 조회될 때만 새 binding을 기록한다. 현재 공용 승인 템플릿의 본문·버튼·강조 구조를 복제하고 별도 검수를 요청한다. legacy `TE` 카테고리는 현재 Kakao 6자리 분류(가입, 인증, 예약, 서비스 신청, 피드백)로 의미에 따라 명시 변환하며, 검수 분류값과 provider의 빈 응답 기본값은 전달 동작 지문에서 제외한다. 모두 `APPROVED`이고 전달 동작 지문이 같을 때만 `--activate-if-ready`로 활성화한다. `send_tenant_alimtalk_channel_test`는 binding에 기록된 승인 `인증번호` 템플릿을 live로 다시 조회하고 denylist/whitelist와 idempotency key를 확인한 뒤 정확히 1건만 보낸다. 테스트도 `disable_sms=True`, PII-free recipient fingerprint, `NotificationLog.status`와 provider ID를 남기며 raw 번호·본문·provider ID를 출력하지 않는다. provider adapter 로그의 channel ID도 마지막 네 자리만 남긴다.
21. **Excel 계정 안내 provenance** — Excel로 신규 학생을 만든 job ID는 암호화 pending 계정 안내와 함께 저장한다. 첫 ACTIVE 수강에서 `origin_type=excel_import`, `origin_id=<AIJob job_id>`를 학생/학부모 outbox로 전달하고, 모든 유효 outbox 확보 뒤 비밀번호 암호문과 provenance를 함께 제거한다.
22. **canonical payload 무결성** — 신규 SQS payload는 `occurrence_key`를 명시하고 worker가 수신자·event·target·template을 다시 조합한 business key와 producer key가 같은지 확인한다. signed key를 복사한 뒤 수신자 등을 바꾼 payload는 `invalid_business_idempotency_key`로 공급자 호출 전에 폐기한다.
23. **공급자 잔액/재시도 감시** — 5분 주기 `check_dev_alerts`는 공용 계정의 [Solapi 잔액 조회](https://solapi.com/developers/api/getBalance) 한 번으로 잔액과 자동충전 설정을 함께 확인한다. 잔액이 `MESSAGING_PROVIDER_LOW_BALANCE_ALERT_THRESHOLD`(기본 10,000원) 미만이면 운영자에게 알린다. 단, `autoRecharge`가 활성이고 기준액과 목표액이 유효하면 자동충전 기준액(`minimumCash`) 이하일 때만 이 경고를 보낸다. 자동충전 해제·불명확한 설정에는 원래 경고 기준을 적용한다. 조회 실패·잘못된 잔액은 별도 경고한다.
    - 실제 공급사 잔액 거절(`provider_not_enough_balance` 또는 기존 `NotEnoughBalance`)은 충전 후에도 업무 학원·상태·발송 분별로 집계한다. 학원 자체 크레딧 부족은 제외한다. 예약 실행이 30분 넘게 지연될 수 있어 메일 등록 점검은 직전 성공한 등록 점검의 시작 시각보다 30분 앞선 분부터 다시 읽는다. 첫 실행이나 기록 부재 시에는 최근 12시간으로 제한한다. 수동 조회·모의 실행·관련 규칙 생략·등록 실패는 기준을 옮기지 않는다. 다른 재시도 규칙과 일반 조회의 30분 기준은 유지한다.
    - 잔액 거절 메일은 점검 날짜 대신 학원·상태·발송 분·집계 건수로 중복을 막는다. 같은 분의 발송이 늦게 확정되면 갱신된 누적 건수를 표시한다. 날짜가 바뀌어도 같은 집계는 다시 보내지 않는다. 기존 메일 이력은 보존하며, 종전의 일 단위 키는 새 집계 키로 이전하지 않는다. 운영자는 실제 발송 시각과 공급사 접수·최종 전달 내역을 대조한다. 미접수 건도 자동 재발송하지 않는다.
    - 자동충전 설정·결제·발송·복구 기준은 변경하지 않는다. 단일 운영자 메일에는 잔액과 유효 경고 기준 또는 실패 유형·건수와 잔액 거절 시 발송 시각(한국 시간)만 포함한다. SMS/LMS는 사용하지 않는다. `MessagingDeliveryAlertTests` 및 격리 개발 메일 점검에서 경계 금액·조회 실패·지연 집계·중복 방지·메일 수령 처리를 검증한다.
24. **2026-08-22 첫 수강 계정 안내 복구** — `repair_failed_first_enrollment_notices`는 tenant 11과 reviewed student allowlist `3656,4102,4103,4104,4105`만 받는 incident 전용 dry-run 기본 명령이다. 적용 직전 공용 PFID·발신번호·live 승인 template SID/body, exact 학생·학부모 placeholder envelope 9건, provider 잔액과 main queue·DLQ 0을 개인정보 없이 transaction 밖에서 먼저 읽는다. 실제 apply transaction은 `SET LOCAL lock_timeout='5s'`를 방어 설정한 뒤 pending reset → Student → ScheduledNotification → NotificationLog 순서로 `SHARE ROW EXCLUSIVE NOWAIT` table lock을 먼저 얻고, 그 뒤에만 tenant·학생·모든 parent linkage(비활성·soft-deleted·cross-tenant 포함)·학부모·계정·수강·기존 outbox/log·owner template을 `NO KEY UPDATE NOWAIT`로 한 번 authoritative 조회한다. 선행 DML 또는 row lock이 있으면 대기·교착 없이 `recovery_quiescence_unavailable`로 전체 중단하며 자동 재시도하지 않고, 후발 DML은 복구 transaction 뒤에 직렬화된다. external main/DLQ 0 확인 뒤 apply lock 안에서 committed `ScheduledNotification.status=dispatching` 전역 0을 DB-only로 다시 확인하며, claim이 있으면 같은 operator error로 중단한다. lock 내부에는 DB authoritative 검증·DML·`on_commit` 등록만 두고 SQS/provider network 호출은 하지 않는다. SQS readback client는 transaction 밖 preflight에서 요청당 2초·SDK 재시도 0으로 제한하며, commit 뒤 queue/provider 완료는 별도 운영 readback에서 확인한다. 3656의 broad first-enrollment history 집합은 `registration_approved_student|parent` trigger의 outbox `{1174,1654,1759}`와 log `{4570,5060,5145}`가 정확히 일치해야 하며 해당 trigger의 추가·누락 행은 모두 fail-closed다. 같은 target의 별도 `password_reset_*` history는 이 incident 집합에서 제외해 불변 보존하지만, first-enrollment trigger 범위의 pending·later sent·provider acceptance·cross-tenant 이력은 계속 차단한다. `1174↔4570`은 dispatch `e3b6c52e-1890-4ee9-b549-60d789a8507b`, business `f1645e709a33ffa71c1687743eccf169774a583f02fd1995f06736c434788a69`, blank origin, exact `provider_quota_exceeded_not_accepted` failed/no-provider/차감 0 이력이다. 이 exact 1174 reviewed pair에서 legacy payload의 blank origin 두 key가 없을 때만 missing을 blank로 정규화하며, 명시적 빈 문자열 외의 falsey 값은 거절한다. row origin과 nonblank 1654/1759 payload origin은 계속 exact key/value를 요구한다. `1654↔5060`은 dispatch `3055120a-c519-487e-b4ac-20b8057bc588`, business `6403f10f32e0633115ffd041b1e188822abb4c7bdded5b8ab66277dcfb40bcbb`, `system_account/student:3656`, 운영 DB에 기록된 exact literal backslash+n `NotEnoughBalance` ambiguous/no-provider/차감 0 이력이며 실제 LF로 정규화하지 않는다. `1759↔5145`는 dispatch `707ce6d8-756d-4a1f-86ff-1c5eb26811de`, business `ac83900afd8620f05e14a4d37fa33054367d63446bfd9a9e4564707dd051e4b0`, `credential_incident/godmin-20260822`, sent/success/provider-present/차감 0 canonical 학부모 이력이다. 세 쌍 모두 row tenant·trigger·status·error·keys·origin, payload source/event/target/mode/origin, log owner/source/type/target/mode/status/result/keys/origin이 exact여야 하며 history를 범용 상태나 느슨한 개수 조건으로 인정하지 않는다. 4102–4105의 failed pair outbox도 row tenant, source/event/target/mode/origin, dispatch/business key와 exact failed reason을 모두 만족해야 하며 잘못된 tenant 행도 target 기준 broad 조회에서 숨기지 않는다. generic ambiguous/processing/sending/비정형 provider evidence는 거절한다. 공유 학부모 계정과 canonical 학부모 성공 이력은 불변이고, 4102–4105는 parent를 가리키는 다른 Student row가 하나도 없을 때만 pair 회전한다. locked 계정은 실제 렌더 ID와 일치하고 usable password·active·미로그인·token version 2·pending 0이어야 한다. exact 결과는 회전 9계정과 `origin_type=recovery`, Alimtalk-only outbox 9건이다. 후보·템플릿·수신자·공유관계 drift, 안내 생성 false 또는 예상 수 불일치는 outer transaction 전체를 rollback하고 `on_commit` callback/SQS enqueue는 0이어야 한다. 비밀번호·전화번호·사용자명은 출력하지 않고 기존 failed/ambiguous/sent 이력은 수정·삭제하지 않는다.
25. **공용 발신번호 런타임 동치** — `/academy/api/env`와 `/academy/workers/env`의 `SOLAPI_API_KEY`, `SOLAPI_API_SECRET`, `SOLAPI_SENDER`는 서로 exact여야 하며 sender는 같은 자격으로 조회한 공급자의 유일한 ACTIVE 번호여야 한다. `reconcile_common_alimtalk_sender.py`는 번호를 입력·출력하지 않는 dry-run 기본 운영 도구다. apply는 clean latest main과 성공 manifest를 요구하고 shared production lock을 얻은 뒤 두 SSM 문서의 sender 한 key만 메모리에서 변경한다. Messaging과 API만 launch-before-terminate로 갱신하고 모든 InService 컨테이너의 sender를 일회성 HMAC으로 확인하며, main queue·DLQ 0과 API health까지 확인한 뒤에만 lock을 반환한다. refresh 전 부분 실패는 원문 파일 백업 없이 메모리의 exact SSM 값으로 rollback하고, refresh 시작 뒤 실패는 inactive 값으로 되돌리지 않고 lock을 유지해 forward-converge한다.
26. **공용 owner 런타임 명시성** — 코드의 호환 기본값은 owner tenant 1이지만 production `/academy/api/env`와 `/academy/workers/env`에는 `OWNER_TENANT_ID`가 같은 고정 JSON 문자열로 명시되어야 한다. API와 Django worker settings가 모두 이 환경변수를 정수로 직접 읽으며, malformed 값은 worker 시작 단계에서 실패한다. 숫자·null·문자열 강제 변환은 명시 상태로 인정하지 않는다. `reconcile_common_alimtalk_owner_tenant.py`는 owner 값을 입력·출력하지 않는 dry-run 기본 운영 도구이며 absent 또는 exact 기본값만 허용한다. apply는 shared production lock 아래 누락된 owner key만 worker→API 순서로 추가하고 SOLAPI sender를 포함한 다른 key/value를 exact 보존한다. 이미 SSM이 명시돼도 InService runtime HMAC, API health, main queue·DLQ 0을 확인하며 runtime 값이 stale 또는 missing이면 같은 Messaging→API terminal refresh로 forward-converge한다. SSM version/raw/KMS와 최종 lock ownership까지 확인한 뒤에만 lock을 반환한다. refresh 전 부분 실패는 lock ownership을 다시 증명한 뒤 exact 원문으로 rollback하고, write 뒤 lock loss에서는 unowned 보상 write를 하지 않는다. refresh·readback·concurrency·rollback 불확실성은 lock을 유지한다. 이 도구는 sender-only 정합화 도구를 대체하거나 확장하지 않는다.
27. **클리닉 T-30 중복 방지** — `clinic_reminder`는 enabled tenant의 `minutes_before`(기본 30분) 시점에 `booked` 학생만 대상으로 한다. 고정시간 방식은 기존 세션 시작시각과 `clinic_session:<session_id>:reminder` origin+학생 target을 보존한다. 시간범위 방식은 실제 예약 시작시각과 `clinic_booking:<participant>:<session>:<date>:<start>` origin을 사용한다. EventBridge가 5분 보정 창에서 매분 실행되어도 이미 durable `ScheduledNotification`에 있는 occurrence는 다시 만들지 않으며, 시간범위 보정은 기존 세션 기준 이력을 재생하지 않는다. 범위 예약은 dispatcher와 공급자 호출 직전에도 취소·날짜·시각·tenant를 재검증한다. 이 검증은 기존 명시 참관 사본에도 적용한다. 공급사 잔액의 확정 미접수 거절은 audited retry에서도 같은 business key와 단일 `NotificationLog`만 사용하며, provider id는 접수 증거이고 최종 전달은 13-A의 별도 상태 확인을 따른다. 수동 `clinic.manual_reminder`는 별도 occurrence이므로 자동 T-30 dedup과 섞이지 않는다. 상세 시간범위 계약은 [클리닉 예약](../domain/clinic-booking.md#자동-시작-리마인더)을 따른다.
28. **클리닉 수동 재촉의 예약 생명주기 결속** — 예약 취소·거절·일정 변경과 세션 삭제는 같은 DB transaction에서 이전 participant의 미발송 수동 `clinic_reminder`를 `cancelled`로 끝내고 `next_attempt_at`과 수신 payload를 제거한다. dispatcher도 claim 직전에 origin의 tenant/participant가 여전히 활성 학생의 `booked` 예약인지 확인하므로, 이미 due가 된 stale 행도 외부 발송하지 않는다. 합법적인 새 예약에는 새 participant occurrence를 사용하며 이전 occurrence를 재개하지 않는다. 재촉의 최초 접수·outbox claim·메시징 worker의 공급자 호출 직전에 같은 예약의 실제 종료 시각과 등원·하원·완료 기록을 확인한다. 종료된 1회·반복·회차 일괄 재촉과 그 참관 사본은 발송하지 않는다. 회차 일괄 참관 사본은 원 outbox의 학원·회차·학생을 확인한다. 기존 승인 접수 영수증과 과거 출결 정정 이력은 유지한다.
28. **테넌트별 참관 수신자** — 명시적으로 설정된 `MessagingObserver`는 해당 업무 tenant에서 새로 생성되는 비계정 알림톡의 동일 본문·승인 봉투 사본을 별도 outbox로 받는다. durable outbox의 `trigger` 또는 payload `event_type`이 `registration_approved_student`, `registration_approved_parent`, `password_find_otp`, `password_reset_student`, `password_reset_parent` 중 하나이면 아이디·비밀번호·OTP를 포함할 수 있으므로 참관 사본을 무조건 만들지 않는다. 두 값이 어긋나는 legacy/malformed producer도 중앙 `is_sensitive_notification()` 판정으로 fail-closed한다. 원 수신자 outbox와 UI 접수 건수는 바꾸지 않고, 허용된 사본은 `target_type=messaging_observer`, `origin_type=messaging_observer`, `origin_id=outbox:<원본 ID>`로 추적한다. 원 수신번호와 같은 참관 번호 및 참관자 간 중복 번호는 한 번만 발송한다. 발송 순간에도 활성 사용자, 활성 `owner/admin/staff` tenant membership, `010` 11자리 전화번호를 모두 요구한다. 즉시 발송의 참관 사본은 원본과 같은 commit 후 처리 묶음에 포함한다. 참관 사본에는 학생 이름·출결 등 개인정보가 포함될 수 있으므로 owner의 명시적 승인 아래 `python manage.py set_messaging_observers --tenant-id <id> --user-id <id> ... --apply --ack-sensitive-content`로만 전체 집합을 교체한다. 중단은 `--clear --apply`로 즉시 적용하며 기존 로그와 outbox는 감사 이력으로 보존한다.

### 예약 취소와 참관 사본의 최종 확인

교직원이 대기 중인 원본을 취소하면 같은 학원에서 그 원본에 연결된 대기 사본도
한 트랜잭션으로 취소한다. 재시도 시각과 수신번호·본문은 지우고 감사용 식별자는
보존한다. 사본만 취소해도 원본에는 영향을 주지 않는다. 이미 큐 등록이 시작된
원본은 409로 거절하므로 발송 내역에서 진행 상태를 확인한다. 공급사가 접수한
발송은 회수하지 않는다.

예약 처리와 공급사 호출 직전에 원본이 취소·실패했거나 같은 학원의 참관 지정,
활성 계정·역할 또는 원래 번호가 유효하지 않으면 해당 사본을 보내지 않는다.
큐 등록 전에는 취소하고 등록 뒤에는 `observer_delivery_changed`로 기록하며
차감하지 않는다. 원본이 아직 대기 중이면 워커가 사본을 먼저 보내지 않고 재시도한다.
참관자가 바뀌어도 기존 문구를 다른 번호로 넘기지 않는다. 담당자는 참관 설정과
원본 상태를 확인한다. 30분 안에 서로 다른 사본 두 건 이상에서 기술적 오류로
재시도가 계속되면 기존 알림톡 상태 점검이 건수로 알린다. 정상적인 취소는 제외한다.

새 수동 일괄 발송은 원본별 참관 사본에 서로 다른 처리 키를 사용한다. 최초
요청의 재시도·큐 재수신은 기존 키를 재사용하며, 이전 예약과 발송 기록을 변경하거나
누락분을 자동 재발송하지 않는다. 원본 접수 건수는 이전과 동일하다.
`test_manual_send_requests.py`, `test_messaging_observers.py`와
`test_messaging_delivery_alerts.py`에서 취소와 동시 처리, 다중 수신자,
권한·번호 변경, 중복 소비·차감 및 운영 알림을 검사한다.

## 운영 검증

- 배포 후 실발송 검증은 `pwsh scripts/v1/run-messaging-verify-send.ps1 -AwsProfile default`만 사용한다.
- 이 스크립트는 API 인스턴스에서 `messaging_verify_common_alimtalk`을 실행하며, 수신번호는 통제번호 `01031217466` 하나만 허용한다.
- 검증 트리거는 owner exact approved template(`password_reset_student` 기본)을 사용한다. SMS/LMS, tenant별 PFID/provider, 템플릿 fallback을 쓰지 않는다.
- 성공 판정은 SQS enqueue가 아니라 워커가 만든 `NotificationLog.status=sent`, `message_mode=alimtalk`, `tenant_id=OWNER_TENANT_ID`, `provider_message_id` 기록까지다.
- 림글리쉬 클리닉 취소 배포 readback은 개인정보 없이 `limglish` binding 활성 상태,
  공용 `clinic_change` ID에 대응하는 `APPROVED`·동일 지문 template binding, API/worker의
  동일 owner/binding 설정, queue·DLQ 깊이를 확인한다. 합성 QA에서는 학생·학부모 양쪽의
  서명된 `clinic_cancelled` payload와 `tenant_verified` route 준비까지만 검증하고 provider
  호출·실수신·SMS/LMS는 0으로 유지한다. 실제 `sent` 확인은 승인된 실사용 취소 이벤트가
  발생한 뒤 recipient 원문 없이 business key·target type·provider 상태로만 수행한다.
- 제품 메시징 사고는 `python manage.py diagnose_messaging_incident --tenant-id <id> --recipient <번호> [--origin-id <job-id>] [--since-hours 72] [--provider]`로 조회한다. 출력은 상태/트리거/연결 건수와 공급자 type/status 집계만 포함하고 번호·본문·비밀번호·provider ID·입력한 origin ID를 출력하지 않는다.
- 잔액 충전/자동충전 뒤 audited recovery가 기존 이력을 보존하며 `sent`와 provider id까지 닫혔는지 확인한다. `ambiguous`는 접수 여부가 불명확하므로 자동 재발송하지 않고 공급자 대사 후 수동 조치한다.

## 변경 이력
- 2026-09-10: persistent development에서 dry-run 조기 반환 때문에 클리닉 직접 취소의 필수 학생·학부모 outbox가 생성되지 않아 503으로 롤백되던 경계를 수정했다. 개발 API와 Messaging worker는 durable outbox와 전용 개발 SQS를 실제로 통과하되 `SOLAPI_MOCK=true`로 공급자 호출을 0건 보장한다. preprod·production 정책은 변경하지 않았다.
- 2026-09-03: 하원 알림을 승인된 공용 `clinic_info` 봉투로 복구하고, 기존 테넌트에 하원 전용 본문/config를 기본 ON으로 프로비저닝했다. 정상 하원과 명시 확인한 미등원 하원 모두 직원이 수신자를 선택하며, 중복 하원은 재발송하지 않는다.
- 2026-08-29: 일반 강의 개별 출결 PATCH에 재유입된 입실·결석 자동 훅을 제거하고, 출결 알림 preview→confirm 수동 발송만 허용하는 회귀 계약을 복구
- 2026-08-23: 참관 사본에서 계정 아이디·비밀번호·OTP를 포함할 수 있는 5개 계정 트리거를 fail-closed로 제외했다. durable trigger와 payload event type을 중앙 민감도 판정으로 함께 검사해 legacy mismatch도 차단하며, 기존 감사 로그와 outbox는 보존한다.
- 2026-08-23: tenant membership으로 재검증되는 명시적 참관 수신자를 추가했다. 참관 사본은 원본과 분리된 outbox/provider 로그로 추적하며 동일 번호를 중복 발송하지 않는다.
- 2026-08-23: API와 Messaging worker의 공용 Solapi 설정이 서로 같아도 공급자의 유일 ACTIVE sender와 다르면 발송 전 fail-closed하도록 운영 정합화 경계를 추가했다. sender-only 교정은 shared lock, 두 SSM exact 보존, API+Messaging 제한 refresh, HMAC runtime readback을 모두 통과해야 한다.
- 2026-08-22: 숨은 테넌트별 코드 차단을 제거하고 대표·관리자가 직접 바꾸는 전체 알림톡 설정을 발송 정책에 연결했다. 환경변수 hold는 긴급 사고 전용으로 분리해 화면에 명시하며, 공급자 quota/잔액 접수 전 거절은 확정 실패로 종결한다.
- 2026-08-22: Solapi `NotEnoughBalance` 확정 거부를 미확정 결과와 분리하고, 5분 주기 저잔액/거절 Slack 경보를 추가했다.
- 2026-08-22: 운영 중지 중 첫 수강 계정 안내는 terminal 삭제하지 않고 outbox/SQS에 보류한다. 과거 유실 복구는 tenant 11의 reviewed 5명만 대상으로 공유 학부모 1명 불변, 학생 5+비공유 학부모 4 회전, Alimtalk outbox 9건을 한 transaction에서 보장하는 audited dry-run 명령으로 제한했다.
- 2026-08-23: 클리닉 등원·지각·결석·하원을 분리하고 직원별 수신자 선택, 1회/반복 재촉의 22시 상한, 하원 exact-template fail-closed 계약을 고정했다. `completed_at`은 자율학습 완료로 보존한다.
- 2026-08-22: 클리닉 T-30은 세션+학생별 durable outbox로 반복 scheduler tick을 제거하고, 확정 잔액 거절의 같은 로그 회복과 provider id 완료 증거를 고정했다.
- 2026-08-21: `enqueue_sms`/`send_sms`/provider SMS 호환 callable, `sms_allowed` API 필드, SMS 이름의 계정 알림 throttle을 제거했다. 명시된 비알림톡 `message_mode`는 API·outbox·SQS·worker 경계에서 알림톡으로 보정하지 않고 terminal fail-closed하도록 고정했다. 기존 로그·테넌트 설정 데이터는 이력으로 보존한다.
- 2026-08-20: 플랫폼 운영자 장애 SMS 예외와 활성화 스크립트·워크플로 입력·provider 호출 코드를 제거했다. 운영 오류는 Slack으로만 알리고, 기존 SMS audit action은 이력 조회와 짧은 중복 억제 기간에만 읽는다.
- 2026-08-20: 공유 공급자 KST 일일 900건 기본 브레이크, 수신번호 HMAC 지문, Excel job provenance, canonical business-key 재검증, 개인정보 없는 단일 incident 진단 명령을 추가했다.
- 2026-08-19: 신규 학생 계정 안내 발송 시점을 학생 마스터 생성/가입 승인에서 첫 ACTIVE 수강 확정으로 이동. 초기 안내값은 암호화 보관하고 전체 계정 outbox 확보 후 제거하며, 기존 학생·추가 수강·동일 요청 재시도는 중복 발송하지 않도록 고정.
- 2026-08-19: 잘못 등록된 외부 수신번호와 대량 계정 알림 사고 대응을 위해 운영 수신번호 denylist를 API enqueue·워커 소비·Solapi 호출 직전의 세 경계에 적용하고, tenant 긴급 중지의 재기동/해제 조건을 명시.
- 2026-07-26: 제품 메시징과 분리된 운영자 장애 SMS 단일 예외를 명시. 고정 통제번호에는 플랫폼 발급 테넌트 코드/내부 ID와 통제된 장애 분류/건수만 90-byte 집계로 보내며 owner 수정 테넌트명·사용자 본문·경로·개인정보는 금지. 발송 전 attempt receipt와 접수 직후 group ID를 저장하고, 공급사 미확정은 보존 기간 동안 자동 재발송하지 않는 at-most-once 보류와 실행당 10건 공정 순환 재조회, 확정 실패 5분 cooldown, 시간당 12회 상한으로 중복·폭주를 제한.
- 2026-07-13: 즉시/예약 수동 발송 DB dispatch, SQS enqueue 지수 백오프, stale dispatch 회수, provider `processing→sending→sent|failed|ambiguous` 경계를 도입. 공급사 exactly-once 미지원 구간은 중복 방지를 우선해 자동 재발송하지 않고 operations risk로 노출. `notice_payment` SID 누락은 preflight/send/operations에서 명시적으로 fail-close. 종단 outbox/사용된 preview payload의 PII를 즉시 제거하고 만료 preview token 자동 purge 및 전화번호 없는 계정 target key를 적용.
- 2026-07-08: Solapi provider 실등록 상태와 코드 변수표를 재대조. score ITEM_LIST 등록 변수는 학원이름/학생이름/강의명/차시명/선생님메모/사이트링크 6개로 고정하고, 시험1~4/총점/숙제완성도는 선생님메모 내부 치환 값으로만 사용한다. `notice_payment` SID 누락 상태를 fail-closed로 고정. manual default/community 자유양식 fallback과 Q&A 출석 봉투 fallback을 제거.
- 2026-06-06: SMS/LMS 및 tenant별 알림톡 채널/provider 사용을 금지하고, exact 공용 승인 템플릿 없으면 fail-closed하도록 정책 갱신. 운영 검증 수신번호를 `01031217466`으로 고정하고 provider id 로그를 추가.
- 2026-05-25: `clinic_reminder` 운영 EventBridge 연결. `process_scheduled_notifications` 운영 스케줄 추가. 운영 스케줄이 없는 `assignment_not_submitted`는 자동발화 구현상태에서 제외해 원장 화면 혼선 방지.
- 2026-05-23: 학생 등록 welcome/가입 승인 알림도 `registration_approved_student|parent` event metadata를 큐에 싣도록 정렬. 계정성 알림 로그 마스킹 기준을 문서화.
- 2026-05-21: 공개 로그인 화면 계정복구 SSOT를 `/api/v1/auth/account-recovery/dispatch/`로 정리. `password_find_otp`는 legacy OTP 경로로 명시.
- 2026-04-10: 당시 코드 기준 `clinic_check_out`을 `clinic_self_study_completed`로 통합했으나, 2026-08-23 실제 하원과 학습 완료의 의미 분리로 폐기된 결정이다.
- 2026-03-28: 정책 확정 — 4분류 체계 (SYSTEM_AUTO/AUTO_DEFAULT/MANUAL_DEFAULT/DISABLED)
- 2026-03-28: 클리닉 트리거 세분화 (cancelled, check_in, check_out, absent)
- 2026-03-28: 설정 콘솔 재정렬 (정책 배지, 템플릿 읽기 전용, DISABLED 숨김)
- 2026-03-28: 일반 강의 출결 자동 발송 코드 완전 제거
- 2026-03-28: 행정 화면 AutoSendToggle 전면 제거


계정 안내의 비밀번호 변수에는 실제 로그인 가능한 값만 넣는다.
초기 규칙·기존 계정 보존·암호화 저장·30일 legacy 안내용 credential은
[학부모 계정](../domain/parent-account.md)의 현재 계약을 따른다.
가입자가 입력한 비밀번호라는 설명이나 변경 여부 문구로 비밀번호를 대체하지 않는다.
계정 안내·찾기·초기화 링크는 업무 테넌트 primary domain을 사용한다.

계정 초기 비밀번호의 설정·최종 선택은 [계정 초기 비밀번호 SSOT](account-initial-password-policy.md)를 따른다.
승인된 계정 안내 비밀번호 변수에는 실제 로그인 가능한 값만 넣는다. 초기 설정은 발송 채널/템플릿 승인을 대신하지 않는다.

### 민감 계정 알림 참관 사본의 재전달 차단

계정·인증 알림은 참관 사본 생성 시뿐 아니라 기존 outbox 재시도와 SQS 워커 소비에서도 차단한다. `target_type` 또는 `origin_type`이 `messaging_observer`인 민감 알림은 `sensitive_observer_copy_blocked`로 종결하고 공급자를 호출하지 않는다. 원 수신자의 계정 안내와 일반 업무 참관 사본은 기존 정책을 유지한다. 이력의 원문을 복원하거나 과거 발송을 재실행하지 않는다. outbox 재시도와 워커 경계 회귀에서 차단 사유·실패 상태·enqueue 0을 검증한다.

과제 제출함의 미제출 안내는 서버가 현재 차시·과제의 활성 배정으로 수신자를 선정한다. 실제 업로드, 교사 파일 통과, 수기 확인 완료, 점수 없는 통과 판정, 입력된 점수(0점 포함), 영상 검사 보류가 있으면 제외한다. 제출 증거가 없는 명시적 미제출은 포함한다. 미리보기 뒤 제출·통과 또는 배정 변경으로 검토한 수신자가 제외되면 확정은 409를 반환한다. 새 미리보기에서 대상을 다시 확인해야 한다. 이전 버전의 과제 식별자 없는 미리보기는 재사용할 수 없다.

선생님이 제출함에서 미제출 안내를 확정하면 수신자별로 확인한 배정을 발송 기록에 보관한다. 발송 한도나 대기열 때문에 전달이 늦어지면 대기열 처리 시점과 공급사 호출 직전에 해당 배정의 제출 여부를 다시 확인한다. 그사이 제출하거나 통과한 학생의 원본과 참관 사본은 중단하며, 계속 미제출인 학생에게는 안내를 보낸다. 이전에 접수한 안내에 배정 근거가 없으면 메시지 문구로 대상을 추정해 취소하지 않는다.

차시 성적 알림은 교사가 본문에 넣은 과제 결과와 해당 학생의 배정을 미리보기와 최종 발송 접수에서 다시 확인한다. 학생별 내부 필드 `_homework_notice_states`에는 표시 순번·과제 ID와 파일 통과, 명시적 미제출, 그 밖의 상태가 들어간다. 이 필드는 공급자에 전달하기 전에 제거한다. 확정 시에는 제출·통과 처리와 같은 배정 행을 잠근다. 결과가 바뀐 경우 `grade_homework_review_changed`로 재검토를 안내하며 발송 대기열에는 추가하지 않는다. 이전 화면에서도 원래 템플릿의 과제 결과가 특정 배정에 대해 오래된 미제출 문구를 생성하는지 확인한다. 교사가 직접 적은 문구와 다른 과제의 유효한 미제출 안내는 보존한다.

같은 학원의 발송 요청은 순서대로 접수한다. 발송 접수와 학생의 사진 제출이 겹치면, 먼저 배정 행을 확보한 제출은 저장을 마칠 수 있다. 이어서 발송 요청이 저장된 제출 상태를 기준으로 처리된다.
### 클리닉 예약 상태별 안내와 회차 담당자

`clinic_reservation_created`는 기존 공용 승인 `clinic_info` 양식을 사용한다.
학생·학부모 및 회차 담당자 참조의 이름 슬롯은 예약 학생을 가리킨다. 승인 고정 항목은
장소·날짜·시간이며 자유지정 예약은 실제 이용 구간과 실제 등원일을 넣는다.
승인 대기, 마감 후 승인 대기, 자동 확정 및 교직원 승인 문구는 `#{선생님메모}`로 보낸다.
저장된 기본 문구는 발송 시 상태에 맞게 조립하고, 학원이 편집한 문구는 유지한다.
편집 문구 안의 `#{예약상태}`는 해당 위치에서 치환하고, 없으면 상태를 첫 줄에 표시한다.
이미 발송한 안내와 편집된 원문은 다시 쓰지 않는다.

회차 담당자 참조는 해당 학원의 예약 생성 알림 설정을 따르며 학생 신청·새 회차로 변경 시
해당 회차에 명시한 담당자 한 명을 대상으로 한다. 참조 본문을 다시 전체 참관자에게
복제하지 않는다. 대기 접수와 실제 승인 전이는 별도의 발송 건이다. 대기 알림이 지연된 동안
승인·취소되었거나 담당자·번호·활성 소속이 달라지면 해당 사본의 발송을 중단한다.
발송 재시도에는 기존 outbox와 업무 멱등 키를 사용한다. 예약 정책·API 경계와 검증 시나리오는
[클리닉 예약](../domain/clinic-booking.md#학생-예약-마감과-담당자-참조)에 있다.
