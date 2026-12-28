"""Enrollment data used by the dedicated review inbox."""
from django.db.models import F

from apps.domains.enrollment.models import Enrollment
from apps.domains.lectures.models import Lecture, Section, SectionAssignment


def active_enrollments(tenant_id):
    return Enrollment.objects.filter(
        tenant_id=tenant_id, status="ACTIVE", student__tenant_id=tenant_id, student__deleted_at__isnull=True,
        lecture__tenant_id=tenant_id, lecture__is_active=True, lecture__is_system=False,
    )


def group_targets(member):
    lectures = Lecture.objects.filter(tenant_id=member.tenant_id, is_active=True, is_system=False)
    sections = Section.objects.filter(
        tenant_id=member.tenant_id, lecture__in=lectures, is_active=True, section_type="CLASS",
    )
    if member.role == "student":
        enrolled = active_enrollments(member.tenant_id).filter(student__user_id=member.user_id)
        lectures = lectures.filter(pk__in=enrolled.values("lecture_id"))
        allocated = SectionAssignment.objects.filter(
            tenant_id=member.tenant_id, enrollment__in=enrolled,
            class_section__lecture_id=F("enrollment__lecture_id"),
        )
        sections = sections.filter(pk__in=allocated.values("class_section_id"))
    return lectures, sections


def linked_parent(tenant, user):
    from apps.domains.parents.models import Parent

    return Parent.objects.filter(
        tenant=tenant, user=user, students__tenant=tenant, students__deleted_at__isnull=True,
    ).exists()


def student_recipients(room):
    enrolled = active_enrollments(room.tenant_id)
    if room.section_id:
        allocated = SectionAssignment.objects.filter(
            tenant_id=room.tenant_id, class_section_id=room.section_id,
            class_section__lecture_id=F("enrollment__lecture_id"),
        )
        enrolled = enrolled.filter(pk__in=allocated.values("enrollment_id"))
    else:
        enrolled = enrolled.filter(lecture_id=room.lecture_id)
    return enrolled.values("student__user_id")
