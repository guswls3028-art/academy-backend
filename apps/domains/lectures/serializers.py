# PATH: apps/domains/lectures/serializers.py

from rest_framework import serializers
from drf_spectacular.extensions import OpenApiSerializerExtension
from .models import Lecture, Session, Section, SectionAssignment, SessionSchedule
from .services.schedules import SessionCreateScheduleInput
from apps.support.lectures.filter_dependencies import active_enrollment_count_for_lecture


class LectureScheduleWeekdayField(serializers.IntegerField):
    def to_internal_value(self, data):
        if type(data) is not int:
            self.fail("invalid")
        return super().to_internal_value(data)


class LectureScheduleDefaultSerializer(serializers.Serializer):
    label = serializers.CharField(max_length=40)
    weekday = LectureScheduleWeekdayField(min_value=1, max_value=7, help_text="ISO 요일 (1=월요일, 7=일요일)")

    def to_internal_value(self, data):
        if not isinstance(data, dict) or set(data) != {"label", "weekday"} or not isinstance(data["label"], str):
            raise serializers.ValidationError("수업일 기본값에는 반 이름과 숫자 요일을 입력해 주세요.")
        return super().to_internal_value(data)


class LectureSerializer(serializers.ModelSerializer):
    active_enrollment_count = serializers.IntegerField(read_only=True)
    schedule_defaults = LectureScheduleDefaultSerializer(many=True, required=False, max_length=20)

    class Meta:
        model = Lecture
        fields = [
            "id", "tenant", "title", "name", "subject", "description",
            "start_date", "end_date", "lecture_time",
            "schedule_mode", "schedule_defaults",
            "color", "chip_label", "is_active", "display_order", "is_system",
            "active_enrollment_count",
            "created_at", "updated_at",
        ]
        read_only_fields = ["tenant", "display_order", "active_enrollment_count"]
        # DRF 3.18 adds condition-field defaults; omitted PUT flags must retain their saved value.
        extra_kwargs = {"is_system": {"default": serializers.CreateOnlyDefault(False)}}
        ref_name = "Lecture"

    def validate(self, attrs):
        start = (
            attrs["start_date"]
            if "start_date" in attrs
            else (self.instance and self.instance.start_date)
        )
        end = (
            attrs["end_date"]
            if "end_date" in attrs
            else (self.instance and self.instance.end_date)
        )
        if start and end and start > end:
            raise serializers.ValidationError(
                {"end_date": "종료일은 시작일보다 같거나 이후여야 합니다."}
            )
        if "schedule_mode" in attrs or "schedule_defaults" in attrs:
            mode = attrs.get("schedule_mode", self.instance.schedule_mode if self.instance else Lecture.ScheduleMode.SINGLE)
            defaults = attrs.get("schedule_defaults", self.instance.schedule_defaults if self.instance else [])
            if len({row["label"].casefold() for row in defaults}) != len(defaults):
                raise serializers.ValidationError({"schedule_defaults": "반마다 서로 다른 이름을 입력해 주세요."})
            if mode == Lecture.ScheduleMode.SPLIT and len(defaults) < 2:
                raise serializers.ValidationError({"schedule_defaults": "여러 날짜로 운영하려면 기본 반을 두 개 이상 입력해 주세요."})
            if mode == Lecture.ScheduleMode.SINGLE and len(defaults) > 1:
                raise serializers.ValidationError({"schedule_defaults": "한 날짜로 운영할 때는 기본 수업일을 하나만 입력할 수 있습니다."})
        return attrs


class LectureScheduleSettingsSerializer(LectureSerializer):
    schedule_mode = serializers.ChoiceField(choices=Lecture.ScheduleMode.choices)
    schedule_defaults = LectureScheduleDefaultSerializer(many=True, max_length=20)

    class Meta(LectureSerializer.Meta):
        ref_name = "LectureScheduleSettings"

    def validate(self, attrs):
        # `partial_update` permits omitting ordinary lecture fields, but not either setting.
        required = {field: "이 필드는 필수입니다." for field in ("schedule_mode", "schedule_defaults") if field not in attrs}
        if required:
            raise serializers.ValidationError(required)
        return super().validate(attrs)


class SessionScheduleSummarySerializer(serializers.ModelSerializer):
    class Meta:
        model = SessionSchedule
        fields = ["id", "label", "date", "start_time", "end_time"]


class AttendanceRosterStudentSerializer(serializers.Serializer):
    enrollment_id = serializers.IntegerField()
    student_name = serializers.CharField()
    schedule_id = serializers.IntegerField(allow_null=True)


class UnsetAttendanceStudentSerializer(AttendanceRosterStudentSerializer):
    attendance_id = serializers.IntegerField()


class StaffAttendanceRosterSerializer(serializers.Serializer):
    session_id = serializers.IntegerField()
    date = serializers.DateField()
    unset = UnsetAttendanceStudentSerializer(many=True)
    roster_difference = AttendanceRosterStudentSerializer(many=True)


class SessionSerializer(serializers.ModelSerializer):
    schedule_dates = SessionScheduleSummarySerializer(source="schedules", many=True, read_only=True)
    title = serializers.CharField(required=False, allow_blank=True, max_length=255)
    order = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    session_type = serializers.ChoiceField(
        choices=Session.SessionType.choices,
        required=False,
        default=Session.SessionType.REGULAR,
    )
    regular_order = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    insert_after_order = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=0,
        write_only=True,
    )
    display_label = serializers.CharField(read_only=True)
    section_label = serializers.CharField(source="section.label", read_only=True, default=None)
    section_type = serializers.CharField(source="section.section_type", read_only=True, default=None)

    # Display helpers (선생앱 모바일 카드 등 외부 노출용 read-only)
    lecture_title = serializers.CharField(source="lecture.title", read_only=True)
    lecture_color = serializers.CharField(source="lecture.color", read_only=True, default=None)
    start_time = serializers.TimeField(source="section.start_time", read_only=True, default=None)
    end_time = serializers.TimeField(source="section.end_time", read_only=True, default=None)
    location = serializers.CharField(source="section.location", read_only=True, default=None)

    # 진척률(`?include_progress=1` 시에만 계산) — N+1 방지 위해 viewset에서 annotate
    attendance_filled = serializers.IntegerField(read_only=True, required=False)
    attendance_total = serializers.SerializerMethodField()
    attendance_unset = serializers.IntegerField(read_only=True, required=False)
    attendance_roster_difference = serializers.IntegerField(read_only=True, required=False)
    attendance_roster_total = serializers.IntegerField(read_only=True, required=False)

    class Meta:
        model = Session
        fields = [
            "id", "lecture", "section", "order", "session_type", "regular_order",
            "insert_after_order", "display_label", "title", "date", "schedule_dates",
            "section_label", "section_type",
            "lecture_title", "lecture_color",
            "start_time", "end_time", "location",
            "attendance_filled", "attendance_total",
            "attendance_unset", "attendance_roster_difference", "attendance_roster_total",
            "created_at", "updated_at",
        ]
        ref_name = "LectureSession"
        # UniqueConstraint validators를 비활성화 — order auto-assign과 충돌 방지
        # 커스텀 validate() + DB 제약에서 중복 검증
        validators = []

    def get_attendance_total(self, obj) -> int | None:
        """
        기존 진척률 분모. 날짜별 수업일 배정, 분반, 강의 순으로 활성 수강 범위를 적용한다.
        실제 미입력은 date와 include_progress=1로 조회한 attendance_unset을 사용한다.
        """
        if not self.context.get("include_progress"):
            return None
        if "attendance_total" in getattr(obj, "__dict__", {}):
            return int(obj.attendance_total or 0)
        section = getattr(obj, "section", None)
        if section is not None:
            from apps.domains.lectures.models import SectionAssignment
            return SectionAssignment.objects.filter(
                class_section=section,
                enrollment__status="ACTIVE",
            ).count()
        return active_enrollment_count_for_lecture(
            lecture_id=obj.lecture_id,
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # include_progress 미사용 시 진척 필드 제거 (응답 노이즈 감소)
        if not self.context.get("include_progress"):
            data.pop("attendance_filled", None)
            data.pop("attendance_total", None)
        elif "attendance_unset" in data:
            data["attendance_roster_total"] = data["attendance_filled"] + data["attendance_unset"]
        return data

    def validate(self, attrs):
        """
        section이 제공된 경우, 해당 section이 같은 tenant + 같은 lecture에 속하는지 검증.
        날짜가 강의 기간 범위를 벗어나면 경고 (차단하지는 않음 — 보강 차시 등 운영 패턴 존재).
        order 중복 시 명확한 에러 메시지.
        """
        section = attrs.get("section") if "section" in attrs else (
            self.instance.section if self.instance else None
        )
        lecture = attrs.get("lecture") or (self.instance.lecture if self.instance else None)
        session_type = attrs.get("session_type") or (
            self.instance.session_type if self.instance else Session.SessionType.REGULAR
        )
        if session_type == Session.SessionType.SUPPLEMENT and "title" in attrs and not attrs["title"].strip():
            raise serializers.ValidationError({"title": "보강 차시 이름은 비울 수 없습니다."})

        if section and lecture:
            if section.lecture_id != lecture.id:
                raise serializers.ValidationError(
                    {"section": "반은 해당 강의에 속한 반이어야 합니다."}
                )
            if section.tenant_id != lecture.tenant_id:
                raise serializers.ValidationError(
                    {"section": "반과 강의의 학원이 일치하지 않습니다."}
                )

        regular_order_provided = "regular_order" in attrs
        regular_order = attrs.get("regular_order")

        if session_type == Session.SessionType.SUPPLEMENT:
            if attrs.get("regular_order") is not None:
                raise serializers.ValidationError(
                    {"regular_order": "보강 차시는 정규 차시 번호를 가질 수 없습니다."}
                )

        # regular_order 중복 검증 (정규 n차시 번호)
        candidate_regular_order = regular_order
        if self.instance and session_type == Session.SessionType.REGULAR:
            if regular_order_provided and regular_order is None:
                raise serializers.ValidationError(
                    {"regular_order": "정규 차시 번호는 비울 수 없습니다."}
                )
            if not regular_order_provided:
                candidate_regular_order = (
                    self.instance.regular_order
                    if self.instance.regular_order is not None
                    else self.instance.order
                )

        # Bundled creates check order under the lecture lock, after replay lookup.
        if not attrs.get("create_request_id") and candidate_regular_order is not None and lecture and session_type == Session.SessionType.REGULAR:
            qs = Session.objects.filter(
                lecture=lecture,
                section=section,
                session_type=Session.SessionType.REGULAR,
                regular_order=candidate_regular_order,
            )
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                section_label = f" ({section.label}반)" if section else ""
                raise serializers.ValidationError(
                    {"regular_order": f"이 강의{section_label}에 이미 {candidate_regular_order}차시가 존재합니다."}
                )

        # update의 order 중복 검증. create의 order는 삽입 위치로 해석해 view에서 shift한다.
        order = attrs.get("order")
        if self.instance and order is not None and lecture:
            qs = Session.objects.filter(lecture=lecture, order=order, section=section)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                section_label = f" ({section.label}반)" if section else ""
                raise serializers.ValidationError(
                    {"order": f"이 강의{section_label}에 이미 {order}차시가 존재합니다."}
                )

        # 날짜 범위 경고 (ValidationError가 아닌 non_field_errors 수준 경고)
        date = attrs.get("date")
        if date and lecture:
            if lecture.start_date and date < lecture.start_date:
                # 경고만 — 차단하지 않음 (보강 차시 등 정상 운영 패턴)
                pass
            if lecture.end_date and date > lecture.end_date:
                pass

        return attrs


class SessionProgressSchema(OpenApiSerializerExtension):
    """Spectacular otherwise marks every read-only field as present on every response."""

    target_class = SessionSerializer

    def map_serializer(self, auto_schema, direction):
        schema = super().map_serializer(auto_schema, direction)
        if direction == "response" and "required" in schema:
            optional = {"attendance_total", "attendance_filled", "attendance_roster_total",
                        "attendance_unset", "attendance_roster_difference"}
            schema["required"] = [name for name in schema["required"] if name not in optional]
        return schema


class SessionCreateSerializer(SessionSerializer):
    initial_schedules = SessionCreateScheduleInput(many=True, write_only=True, allow_empty=False, max_length=20)
    create_request_id = serializers.UUIDField(write_only=True)

    class Meta(SessionSerializer.Meta):
        fields = [*SessionSerializer.Meta.fields, "initial_schedules", "create_request_id"]
        ref_name = "LectureSessionCreate"


class SectionSerializer(serializers.ModelSerializer):
    day_of_week_display = serializers.CharField(source="get_day_of_week_display", read_only=True)
    section_type_display = serializers.CharField(source="get_section_type_display", read_only=True)
    assignment_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Section
        fields = [
            "id", "tenant", "lecture", "label", "section_type",
            "day_of_week", "day_of_week_display", "section_type_display",
            "start_time", "end_time", "location", "max_capacity",
            "is_active", "assignment_count",
            "created_at", "updated_at",
        ]
        read_only_fields = ["tenant"]
        ref_name = "LectureSection"


class SectionAssignmentSerializer(serializers.ModelSerializer):
    student_name = serializers.CharField(source="enrollment.student.name", read_only=True)
    student_id = serializers.IntegerField(source="enrollment.student_id", read_only=True)
    lecture_id = serializers.IntegerField(source="enrollment.lecture_id", read_only=True)
    class_section_label = serializers.CharField(source="class_section.label", read_only=True)
    clinic_section_label = serializers.CharField(
        source="clinic_section.label", read_only=True, default=None,
    )
    source_display = serializers.CharField(source="get_source_display", read_only=True)

    class Meta:
        model = SectionAssignment
        fields = [
            "id", "tenant", "enrollment", "class_section", "clinic_section", "source",
            "student_name", "student_id", "lecture_id",
            "class_section_label", "clinic_section_label", "source_display",
            "created_at", "updated_at",
        ]
        read_only_fields = ["tenant"]
        ref_name = "SectionAssignment"

    def validate(self, attrs):
        class_section = attrs.get("class_section")
        if class_section and class_section.section_type != "CLASS":
            raise serializers.ValidationError(
                {"class_section": "수업 반에는 CLASS 타입의 반만 지정할 수 있습니다."}
            )
        clinic_section = attrs.get("clinic_section")
        if clinic_section and clinic_section.section_type != "CLINIC":
            raise serializers.ValidationError(
                {"clinic_section": "클리닉 반에는 CLINIC 타입의 반만 지정할 수 있습니다."}
            )
        return attrs
