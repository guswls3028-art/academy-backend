"""Central school exam collection, backed by the existing reported scores."""

from dataclasses import dataclass

from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Case, CharField, Count, Exists, F, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce, NullIf
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.core.models import TenantMembership
from apps.core.services.tenant_access import get_active_membership_role
from apps.domains.community.models import CommunityNotification
from apps.domains.enrollment.models import Enrollment
from apps.domains.lectures.models import Lecture
from apps.domains.results.models import StudentReportedScore
from apps.domains.students.models import Student, StudentTag, Tag
from apps.support.results.student_reported_scores import (
    lock_student_score_submission_references,
    serialize_reported_score,
    validate_student_score_submission,
)
from apps.support.students.namespace_lock import (
    lock_student_creation_tenant_reference,
    lock_student_creation_user_reference,
)

OPTIONAL_ENTRY_FIELDS = (
    "grade_rank", "grade_scale", "achievement_level", "subject_average",
    "standard_deviation", "cohort_size", "exam_date",
)

# Kept outside legacy review statuses so old readers cannot review these rows
# or accept them as survey evidence during an overlapping rollout.
DIRECT_ENTRY_STATUS = StudentReportedScore.Status.SELF_ENTERED
DIRECT_REMOVED_STATUS = StudentReportedScore.Status.SELF_REMOVED


SCHOOL = StudentReportedScore.Source.SCHOOL_EXAM
MOCK_SOURCES = (StudentReportedScore.Source.NATIONAL_MOCK, StudentReportedScore.Source.KICE_MOCK)
SCORE_METRICS = (
    "score", "max_score", "standard_score", "percentile", "grade_rank", "grade_scale",
    "achievement_level", "subject_average", "standard_deviation", "cohort_size",
)


@dataclass(frozen=True)
class SchoolReportTerm:
    academic_year: int
    semester: int | None = None
    exam_round: str | None = None
    source: str = SCHOOL
    exam_month: int | None = None

    @classmethod
    def from_values(cls, values):
        """Validate the period even when the input is a saved notification."""
        if not isinstance(values, dict):
            return None
        year = values.get("academic_year")
        if type(year) is not int or not 2000 <= year <= 2100:
            return None
        source = values.get("source", SCHOOL)
        semester, exam_round, month = values.get("semester"), values.get("exam_round"), values.get("exam_month")
        if source == SCHOOL:
            if type(semester) is int and semester in (1, 2) and exam_round in ("first", "second") and month is None:
                return cls(year, semester, exam_round)
        elif source in MOCK_SOURCES and type(month) is int and 1 <= month <= 12:
            if semester is None and exam_round in (None, ""):
                return cls(year, source=source, exam_month=month)
        return None

    def as_dict(self):
        if self.source == SCHOOL:
            return {"academic_year": self.academic_year, "semester": self.semester, "exam_round": self.exam_round}
        return {"academic_year": self.academic_year, "source": self.source, "exam_month": self.exam_month}


class SchoolReportTermSerializer(serializers.Serializer):
    academic_year = serializers.IntegerField(min_value=2000, max_value=2100)
    semester = serializers.IntegerField(min_value=1, max_value=2, required=False)
    exam_round = serializers.ChoiceField(choices=("first", "second"), required=False)
    source = serializers.ChoiceField(choices=(SCHOOL, *MOCK_SOURCES), required=False)
    exam_month = serializers.IntegerField(min_value=1, max_value=12, required=False)

    def validate(self, attrs):
        if not SchoolReportTerm.from_values(attrs):
            raise serializers.ValidationError("내신은 학기와 회차, 모의고사는 종류와 시행 월을 선택해 주세요.")
        return attrs

    def term(self):
        return SchoolReportTerm.from_values(self.validated_data)


def _active_students(tenant):
    return Student.objects.filter(tenant=tenant, deleted_at__isnull=True)


def own_student(tenant, user):
    if get_active_membership_role(user, tenant) != "student":
        raise PermissionDenied("학생 본인만 자기 학교 성적을 확인할 수 있습니다.")
    student = _active_students(tenant).filter(user=user).first()
    if student is None:
        raise PermissionDenied("학생 본인만 자기 학교 성적을 확인할 수 있습니다.")
    return student


def staff_student(tenant, student_id):
    student = _active_students(tenant).filter(pk=student_id).first()
    if student is None:
        raise NotFound("학생을 찾을 수 없습니다.")
    return student


def _account_access(tenant):
    return TenantMembership.objects.filter(
        tenant=tenant, role="student", is_active=True, user__is_active=True,
    )


def _active_scores(tenant):
    return StudentReportedScore.objects.filter(
        tenant=tenant, student__tenant=tenant, student__deleted_at__isnull=True,
    ).filter(
        Q(direct_entry=True, source=SCHOOL, evidence_file__isnull=True, status=DIRECT_ENTRY_STATUS)
        | Q(direct_entry=False, status__in=(StudentReportedScore.Status.PENDING, StudentReportedScore.Status.VERIFIED),
            evidence_file__tenant=tenant, evidence_file__scope="student",
            evidence_file__student_ps=F("student__ps_number"))
    )


def _term_scores(tenant, term):
    if term.source == SCHOOL:
        return _active_scores(tenant).filter(source=SCHOOL, exam_month__isnull=True, **term.as_dict())
    return _active_scores(tenant).filter(semester__isnull=True, exam_round="", **term.as_dict())


def _available_periods(tenant, student):
    periods = _active_scores(tenant).filter(student=student).order_by().values(
        "academic_year", "source", "semester", "exam_round", "exam_month",
    ).distinct()
    return [term for values in periods if (term := SchoolReportTerm.from_values(values)) is not None]


def outstanding_requests(tenant, student):
    requests = CommunityNotification.objects.filter(
        tenant=tenant, recipient_id=student.user_id, kind=CommunityNotification.KIND_SCHOOL_REPORT_REQUEST,
    ).order_by("-created_at", "-id").values_list("payload", flat=True)
    # Reading a notice never dismisses it. One distinct-period query covers all years.
    requested = dict.fromkeys(
        term for payload in requests.iterator() if (term := SchoolReportTerm.from_values(payload)) is not None
    )
    if not requested:
        return []
    fulfilled = set(_available_periods(tenant, student))
    return [term.as_dict() for term in requested if term not in fulfilled]


def _term_requests(tenant, term):
    return CommunityNotification.objects.filter(
        tenant=tenant,
        kind=CommunityNotification.KIND_SCHOOL_REPORT_REQUEST,
        **{f"payload__{key}": value for key, value in term.as_dict().items()},
    )


def outstanding_student_ids(tenant, term):
    """Batch shortlist for one reminder. Recheck the exact outstanding period before sending."""
    return _active_students(tenant).filter(
        user_id__in=_term_requests(tenant, term).values("recipient_id"),
    ).exclude(pk__in=_term_scores(tenant, term).values("student_id")).values("pk")


def _submission_order(row):
    # Direct corrections edit their existing row, review does not change submission time.
    return (row.updated_at if row.direct_entry else row.created_at, row.id)


def _current_scores(rows):
    latest, verified = {}, {}
    for row in sorted(rows, key=_submission_order):
        key = row.subject.casefold()
        latest[key] = row
        if row.status == StudentReportedScore.Status.VERIFIED:
            verified[key] = row
    scores, newer = [], []
    for key, row in sorted(latest.items()):
        primary = verified.get(key, row)
        scores.append(_serialize_score(primary))
        if primary != row and any(getattr(primary, field) != getattr(row, field) for field in SCORE_METRICS):
            newer.append({**_serialize_score(row), "verified_score_id": primary.id})
    return scores, newer


def _submitted_at(rows):
    latest = max((row.updated_at if row.direct_entry else row.created_at for row in rows), default=None)
    return latest.isoformat() if latest else None


def _school_name(student):
    current = {
        "ELEMENTARY": student.elementary_school,
        "MIDDLE": student.middle_school,
        "HIGH": student.high_school,
    }.get(student.school_type)
    return current or student.high_school or student.middle_school or student.elementary_school or ""


def _serialize_score(row):
    score = serialize_reported_score(row)
    if row.status == DIRECT_ENTRY_STATUS:
        score["status"] = StudentReportedScore.Status.PENDING
    return score


def term_detail(tenant, student, term):
    rows = list(_term_scores(tenant, term).filter(student=student).select_related("evidence_file"))
    scores, newer = _current_scores(rows)
    periods = sorted(
        _available_periods(tenant, student),
        key=lambda p: (p.academic_year, p.semester or 0, p.exam_round or "", p.exam_month or 0, p.source),
        reverse=True,
    )
    requested_at = (
        _term_requests(tenant, term).filter(recipient_id=student.user_id)
        .order_by("-created_at").values_list("created_at", flat=True).first()
    )
    return {
        **term.as_dict(),
        "student_id": student.pk,
        "student_name": student.name,
        "school": _school_name(student),
        "grade": student.grade,
        "status": "submitted" if rows else "missing",
        "submitted_at": _submitted_at(rows),
        "requested_at": requested_at.isoformat() if requested_at else None,
        "scores": scores,
        "newer_scores": newer,
        "available_periods": [period.as_dict() for period in periods],
        "direct_scores": [
            _serialize_score(row)
            for row in sorted(rows, key=lambda row: row.id)
            if row.direct_entry and row.status == DIRECT_ENTRY_STATUS
        ],
    }


@transaction.atomic
def save_direct_scores(tenant, student, user, term, subjects):
    if term.source != SCHOOL:
        raise ValidationError({"source": "모의고사 성적은 성적표 원본과 함께 제출해 주세요."})
    keys = {item["subject"].casefold() for item in subjects}
    if len(keys) != len(subjects):
        raise ValidationError({"subjects": "동일한 과목을 두 번 입력할 수 없습니다."})
    try:
        locked = lock_student_score_submission_references(validated_rows=[
            {"tenant": tenant, "student": student, "submitted_by": user},
        ])
    except ValueError as exc:
        raise PermissionDenied("학생 정보를 다시 확인해 주세요.") from exc
    if not _account_access(tenant).filter(user_id=user.id).exists():
        raise PermissionDenied("학생 계정이 활성 상태가 아닙니다.")
    direct = StudentReportedScore.objects.filter(
        tenant=tenant, student=locked, direct_entry=True, source=StudentReportedScore.Source.SCHOOL_EXAM,
        status=DIRECT_ENTRY_STATUS, **term.as_dict(),
    )
    existing = {row.subject.casefold(): row for row in direct}
    for index, subject in enumerate(subjects):
        match = existing.pop(subject["subject"].casefold(), None)
        previous = {field: getattr(match, field) for field in OPTIONAL_ENTRY_FIELDS} if match else {}
        try:
            values = validate_student_score_submission(
                tenant=tenant,
                student=locked,
                user=user,
                student_ps=locked.ps_number,
                payload={
                    **term.as_dict(), **previous, **subject,
                    "score_source": StudentReportedScore.Source.SCHOOL_EXAM,
                },
            )
        except ValueError as exc:
            raise ValidationError({"subjects": {index: str(exc)}}) from exc
        if match is None:
            StudentReportedScore.objects.create(**values, direct_entry=True, status=DIRECT_ENTRY_STATUS)
            continue
        changes = [
            key for key in ("subject", "score", "max_score", *OPTIONAL_ENTRY_FIELDS)
            if getattr(match, key) != values[key]
        ]
        if changes:
            for key in changes:
                setattr(match, key, values[key])
            match.save(update_fields=[*changes, "updated_at"])
    for removed in existing.values():
        removed.status = DIRECT_REMOVED_STATUS
        removed.save(update_fields=["status", "updated_at"])
    return term_detail(tenant, locked, term)


def _filterable_students(tenant):
    # Mirror _school_name for rows with a missing current school or a previous school.
    current = Case(
        When(school_type="ELEMENTARY", then="elementary_school"),
        When(school_type="MIDDLE", then="middle_school"),
        When(school_type="HIGH", then="high_school"),
        output_field=CharField(),
    )
    return _active_students(tenant).annotate(
        report_school=Coalesce(
            NullIf(current, Value("")), NullIf("high_school", Value("")),
            NullIf("middle_school", Value("")), "elementary_school", Value(""),
        ),
        report_class=Coalesce("high_school_class", Value("")),
        report_grade=Coalesce("grade", Value(0)),
    )


def roster_filter_options(tenant):
    fields = _filterable_students(tenant).order_by().values_list(
        "report_school", "report_grade", "report_class",
    ).distinct()
    schools, grades, classes = set(), set(), set()
    for school, grade, school_class in fields:
        schools.add(school)
        grades.add(grade)
        classes.add(school_class)
    lectures = Lecture.objects.filter(
        tenant=tenant, is_system=False, enrollments__tenant=tenant, enrollments__status="ACTIVE",
        enrollments__student__tenant=tenant, enrollments__student__deleted_at__isnull=True,
    ).order_by("title", "id").values("id", "title").distinct()
    tags = Tag.objects.filter(
        tenant=tenant, students__tenant=tenant, students__deleted_at__isnull=True,
    ).order_by("name", "id").values("id", "name").distinct()
    return {
        "schools": sorted(schools), "grades": sorted(grades), "classes": sorted(classes),
        "lectures": list(lectures), "tags": list(tags),
    }


def roster_query(tenant, term, filters):
    roster = _filterable_students(tenant)
    for field, alias in (("school", "report_school"), ("grade", "report_grade"), ("school_class", "report_class")):
        if filters.get(field):
            roster = roster.filter(**{f"{alias}__in": filters[field]})
    lecture_ids = set(filters.get("lecture_id", ()))
    if lecture_ids:
        if Lecture.objects.filter(tenant=tenant, pk__in=lecture_ids, is_system=False).count() != len(lecture_ids):
            raise NotFound("강의를 찾을 수 없습니다.")
        roster = roster.filter(Exists(Enrollment.objects.filter(
            tenant=tenant, lecture_id__in=lecture_ids, student_id=OuterRef("pk"), status="ACTIVE",
        )))
    tag_ids = set(filters.get("tag_id", ()))
    if tag_ids:
        if Tag.objects.filter(tenant=tenant, pk__in=tag_ids).count() != len(tag_ids):
            raise NotFound("태그를 찾을 수 없습니다.")
        roster = roster.filter(Exists(StudentTag.objects.filter(tag_id__in=tag_ids, student_id=OuterRef("pk"))))
    roster = roster.annotate(
        report_submitted=Exists(_term_scores(tenant, term).filter(student_id=OuterRef("pk"))),
    )
    counts = roster.aggregate(
        total_count=Count("pk"), submitted_count=Count("pk", filter=Q(report_submitted=True)),
    )
    counts["missing_count"] = counts["total_count"] - counts["submitted_count"]
    return roster, counts


def roster_page(tenant, term, roster, search=None, status=None):
    if search:
        roster = roster.filter(
            Q(name__icontains=search) | Q(elementary_school__icontains=search)
            | Q(middle_school__icontains=search) | Q(high_school__icontains=search)
        )
    if status:
        roster = roster.filter(report_submitted=status == "submitted")
    return roster.annotate(
        request_account_active=Exists(_account_access(tenant).filter(user_id=OuterRef("user_id"))),
        requested_at=Subquery(
            _term_requests(tenant, term).filter(recipient_id=OuterRef("user_id"))
            .order_by("-created_at").values("created_at")[:1]
        ),
    ).only(
        "id", "name", "grade", "phone",
    ).order_by("name", "id")


def roster_selection(roster):
    eligible, remindable = [], []
    unavailable = 0
    for pk, active, requested in roster.filter(report_submitted=False).values_list(
        "pk", "request_account_active", "requested_at",
    ):
        if not active:
            unavailable += 1
        elif requested:
            remindable.append(pk)
        else:
            eligible.append(pk)
    return {
        "eligible_ids": eligible, "remindable_ids": remindable,
        "already_requested_count": len(remindable), "unavailable_count": unavailable,
    }


def roster_entries(tenant, term, students, *, alimtalk_available=False):
    grouped = {student.pk: [] for student in students}
    if grouped:
        for row in _term_scores(tenant, term).filter(student_id__in=grouped).only(
            "id", "student_id", "subject", "direct_entry", "created_at", "updated_at",
        ):
            grouped[row.student_id].append(row)
    return [
        {
            "student_id": student.pk,
            "name": student.name,
            "school": student.report_school,
            "school_class": student.report_class,
            "can_remind": student.request_account_active and not student.report_submitted and student.requested_at is not None,
            "grade": student.grade,
            "status": "submitted" if student.report_submitted else "missing",
            "score_count": len({row.subject.casefold() for row in grouped[student.pk]}),
            "submitted_at": _submitted_at(grouped[student.pk]),
            "requested_at": student.requested_at.isoformat() if student.requested_at else None,
            "can_request": student.request_account_active and not student.report_submitted and student.requested_at is None,
            "can_request_alimtalk": (
                alimtalk_available and student.request_account_active and not student.report_submitted
                and len((student.phone or "").replace("-", "").strip()) >= 10
            ),
        }
        for student in students
    ]


def _request_targets(tenant, student_ids, *, lock):
    targets = _active_students(tenant).filter(pk__in=student_ids)
    original = dict(targets.values_list("id", "user_id"))
    if len(original) != len(student_ids):
        raise ValidationError({"student_ids": "요청 대상 학생을 다시 선택해 주세요."})
    if not lock:
        return original
    # Match score writes and student lifecycle: tenant/User FK gates precede
    # Student row locks. Concurrent submission and request then serialize.
    try:
        lock_student_creation_tenant_reference(tenant_id=tenant.id)
        for user_id in sorted(original.values()):
            lock_student_creation_user_reference(user_id=user_id)
    except ObjectDoesNotExist as exc:
        raise ValidationError({"student_ids": "요청 대상 학생을 다시 선택해 주세요."}) from exc
    locked = dict(targets.select_for_update().order_by("id").values_list("id", "user_id"))
    if locked != original:
        raise ValidationError({"student_ids": "요청 대상 학생을 다시 선택해 주세요."})
    return locked


def missing_student_accounts(tenant, term, student_ids, *, lock=False):
    targets = _request_targets(tenant, student_ids, lock=lock)
    submitted = set(_term_scores(tenant, term).filter(student_id__in=targets).values_list("student_id", flat=True))
    active_accounts = set(
        _account_access(tenant).filter(user_id__in=targets.values()).values_list("user_id", flat=True)
    )
    return {
        student_id: user_id
        for student_id, user_id in targets.items()
        if student_id not in submitted and user_id in active_accounts
    }


@transaction.atomic
def request_missing_scores(tenant, term, student_ids, *, reminder_key=None):
    missing = missing_student_accounts(tenant, term, student_ids, lock=True)
    sent = _term_requests(tenant, term).filter(recipient_id__in=missing.values())
    already_requested = set(sent.values_list("recipient_id", flat=True))
    payload = term.as_dict()
    if reminder_key is None:
        targets = set(missing.values()) - already_requested
    else:
        # Existing student locks serialize same-command retries, including overlapping batches.
        payload["reminder_key"] = str(reminder_key)
        repeated = sent.filter(payload__reminder_key=str(reminder_key)).values_list("recipient_id", flat=True)
        targets = already_requested.difference(repeated)
    notifications = [
        CommunityNotification(
            tenant=tenant,
            recipient_id=user_id,
            kind=CommunityNotification.KIND_SCHOOL_REPORT_REQUEST,
            payload=payload,
        )
        for user_id in sorted(targets)
    ]
    CommunityNotification.objects.bulk_create(notifications)
    return {"requested": len(notifications), "skipped": len(student_ids) - len(notifications)}
