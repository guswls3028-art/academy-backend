# PATH: apps/core/models/tenant.py
from datetime import time
from decimal import Decimal

from django.db import models


class Tenant(models.Model):
    """
    Tenant == Academy
    SaaS 단위의 학원
    """

    name = models.CharField(max_length=255)
    code = models.CharField(max_length=50, unique=True)
    account_password_policy = models.JSONField(default=dict, db_default={}, blank=True, editable=False)
    student_message_policy = models.JSONField(default=dict, db_default={}, blank=True, editable=False)

    owner_name = models.CharField(max_length=100, blank=True)
    phone = models.CharField(max_length=50, blank=True)
    address = models.CharField(max_length=255, blank=True)
    # 본부 전화번호 (실장님 전화받는 곳). 학생앱 "본부 진입게이트"에 노출
    headquarters_phone = models.CharField(max_length=50, blank=True)

    # 소속 학원 목록 (선생 한 명이 여러 학원 소속). [{ "name": "학원명", "phone": "전화" }, ...]
    # 비어 있으면 name + headquarters_phone 을 단일 항목으로 사용
    academies = models.JSONField(
        default=list,
        blank=True,
        help_text='소속 학원 목록. 예: [{"name": "OO학원", "phone": "02-1234-5678"}]',
    )

    logo = models.ImageField(
        upload_to="academy/logo/",
        null=True,
        blank=True,
    )

    is_active = models.BooleanField(default=True)

    # ---------- 메시징(알림톡) ----------
    class MessagingProvider(models.TextChoices):
        SOLAPI = "solapi", "솔라피(Solapi)"
        PPURIO = "ppurio", "뿌리오(Ppurio)"

    # 레거시 테넌트별 공급자 값. 제품 실발송은 공용 Solapi 알림톡만 사용한다.
    messaging_provider = models.CharField(
        max_length=10,
        choices=MessagingProvider.choices,
        default=MessagingProvider.SOLAPI,
        help_text="레거시 공급자 기록. 제품 실발송에는 사용하지 않음",
    )
    # 학원 개별 카카오 프로필 ID (연동 시 저장)
    kakao_pfid = models.CharField(max_length=100, blank=True, default="")
    # 레거시 학원별 발신번호. 데이터 보존용이며 제품 실발송에는 사용하지 않는다.
    messaging_sender = models.CharField(max_length=20, blank=True, default="")
    # 선불 충전 잔액 (원)
    credit_balance = models.DecimalField(
        max_digits=12, decimal_places=0, default=Decimal("0")
    )
    # 레거시 직접 연동 값. 데이터 보존용이며 제품 실발송에는 사용하지 않는다.
    own_solapi_api_key = models.CharField(
        max_length=200, blank=True, default="",
        help_text="학원 자체 솔라피 API Key (직접 연동 시)",
    )
    own_solapi_api_secret = models.CharField(
        max_length=200, blank=True, default="",
        help_text="학원 자체 솔라피 API Secret (직접 연동 시)",
    )
    own_ppurio_api_key = models.CharField(
        max_length=200, blank=True, default="",
        help_text="뿌리오 API Key (인증키 — 뿌리오 아이디 대체 값)",
    )
    own_ppurio_account = models.CharField(
        max_length=100, blank=True, default="",
        help_text="뿌리오 계정 ID (로그인 아이디 — 토큰 발급 인증에 사용)",
    )
    own_ppurio_password = models.CharField(
        max_length=200, blank=True, default="",
        help_text="(미사용) 향후 확장용 예비 필드",
    )
    # 학원 대표/관리자가 직접 제어하는 알림톡 전체 사용 여부.
    # 공급자 장애 대응용 운영 hold와는 별개의 제품 설정이다.
    messaging_is_active = models.BooleanField(default=True)
    # 건당 발송 단가 (원, 학원마다 다르게 책정 가능)
    messaging_base_price = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("0")
    )

    # 클리닉 패스카드 배경 색상 (위조 방지용, 선생님이 날마다 변경 가능)
    # 예: ["#ef4444", "#3b82f6", "#22c55e"] (빨강, 파랑, 초록)
    clinic_idcard_colors = models.JSONField(
        default=None,
        null=True,
        blank=True,
        help_text="클리닉 패스카드 배경 그라데이션 색상 3개 (예: [\"#ef4444\", \"#3b82f6\", \"#22c55e\"])",
    )
    # 매일 날짜별로 임의의 3가지 색상 자동 부여 (True 시 저장 색상 대신 사용)
    clinic_use_daily_random = models.BooleanField(
        default=True,
        help_text="매일 자동 3색 사용 시 True",
    )
    # 예약 신청 시 자동 승인 (학생 신청이 pending 대신 booked로 저장)
    clinic_booking_cutoff_mode = models.CharField(max_length=16, default="none", db_default="none")
    clinic_booking_cutoff_time = models.TimeField(default=time(21), db_default=time(21))
    clinic_booking_cutoff_minutes = models.PositiveIntegerField(default=120, db_default=120)
    clinic_allow_late_requests = models.BooleanField(default=False, db_default=False)
    clinic_auto_approve_booking = models.BooleanField(
        default=False,
        help_text="True면 학생 예약 신청을 자동 승인(booked)합니다.",
    )
    clinic_allow_multi_slot_booking_default = models.BooleanField(
        default=False,
        db_default=False,
        help_text="새 클리닉 세션의 같은 날 여러 시간대 예약 허용 기본값입니다.",
    )
    clinic_booking_mode = models.CharField(
        max_length=16,
        choices=(("fixed_slot", "고정 시간대"), ("time_range", "시간 범위")),
        default="fixed_slot",
        db_default="fixed_slot",
        help_text="새 클리닉 세션의 예약 방식 기본값입니다.",
    )
    clinic_booking_interval_minutes = models.PositiveSmallIntegerField(
        default=60,
        db_default=60,
        help_text="시간 범위 예약의 선택 간격(30분 또는 60분)입니다.",
    )
    clinic_booking_max_stay_minutes = models.PositiveIntegerField(
        default=240,
        db_default=240,
        help_text="시간 범위 예약에서 한 학생이 머물 수 있는 최대 분입니다.",
    )
    # 학생 가입 신청(회원가입) 자동 승인 — True면 신청 즉시 Student 생성·승인
    student_registration_auto_approve = models.BooleanField(
        default=False,
        help_text="True면 학생 가입 신청을 즉시 자동 승인합니다.",
    )

    # ---------- 영상 시청 정책 (테넌트별) ----------
    # 학생 1인당 동시 활성 재생 세션 수 (계정 공유 방지).
    # 기본 0 = 제한 없음(settings.VIDEO_MAX_SESSIONS fallback). 운영자가 어드민 UI에서
    # 명시적으로 1~10을 입력해야 제한이 켜짐 — 운영 학원에 사전 공지 없이 영향 0.
    video_max_sessions = models.PositiveSmallIntegerField(
        default=0,
        help_text="학생 1인당 동시 재생 세션 수. 0=제한 없음(권장: 명시 ON 전까지). 1~10=제한.",
    )
    # 학생 1인당 동시 활성 디바이스 수
    video_max_devices = models.PositiveSmallIntegerField(
        default=0,
        help_text="학생 1인당 동시 디바이스 수. 0=제한 없음. 1~10=제한.",
    )

    # ---------- 합격/불합격 라벨 (테넌트별 커스텀) ----------
    # 학원장이 합/불 라벨을 자유 텍스트로 지정 가능.
    # 예: "통과/재시험", "OK/재학습". 빈 문자열이면 기본값("합격"/"불합격") 사용.
    pass_label = models.CharField(
        max_length=20, blank=True, default="",
        help_text="합격 표기 라벨 커스텀. 빈값=기본값 '합격'.",
    )
    fail_label = models.CharField(
        max_length=20, blank=True, default="",
        help_text="불합격 표기 라벨 커스텀. 빈값=기본값 '불합격'.",
    )

    # ---------- OG(Open Graph) 미리보기 ----------
    og_title = models.CharField(
        max_length=100, blank=True, default="",
        help_text="카카오톡/SNS 링크 미리보기 제목 (비어 있으면 학원명 사용)",
    )
    og_description = models.CharField(
        max_length=300, blank=True, default="",
        help_text="카카오톡/SNS 링크 미리보기 설명",
    )
    og_image_url = models.CharField(
        max_length=500, blank=True, default="",
        help_text="카카오톡/SNS 링크 미리보기 이미지 URL (절대 경로 또는 /tenants/... 상대 경로)",
    )

    class Meta:
        app_label = "core"
        verbose_name = "Tenant"
        verbose_name_plural = "Tenants"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(credit_balance__gte=0),
                name="credit_balance_non_negative",
            ),
            models.CheckConstraint(
                condition=models.Q(clinic_booking_mode__in=("fixed_slot", "time_range")),
                name="tenant_clinic_booking_mode_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(clinic_booking_interval_minutes__in=(30, 60)),
                name="tenant_clinic_booking_interval_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    clinic_booking_max_stay_minutes__gte=models.F(
                        "clinic_booking_interval_minutes"
                    )
                ),
                name="tenant_clinic_booking_stay_gte_interval",
            ),
        ]

    def __str__(self):
        return self.name
