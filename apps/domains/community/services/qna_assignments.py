"""Resolve current responsibility independently from post visibility and external delivery."""

import json

from django.db import transaction
from django.db.models import BigIntegerField, BooleanField, Case, Count, Exists, ExpressionWrapper, F, OuterRef, Q, Subquery, When
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from apps.core.models import Tenant, TenantMembership
from apps.core.services.tenant_access import STAFF_ROLES, get_active_membership_role
from apps.domains.community.models import (
    PostEntity, PostMapping, PostReply, QnaLectureOwner, QnaPostEnrollment, platform_support_q,
)
from apps.support.community.post_dependencies import get_request_student
from apps.support.community.qna_assignments import active_question_enrollments, routing_lectures


class AssignmentConflict(APIException):
    status_code = 409
    default_detail = "강의 또는 담당자가 변경되었습니다. 목록을 새로고침해 주세요."


def student_lectures(request):
    if get_active_membership_role(request.user, request.tenant) != "student":
        raise PermissionDenied()
    student = get_request_student(request)
    if student is None or student.user_id != request.user.pk:
        raise PermissionDenied()
    enrollments = active_question_enrollments(request.tenant).filter(student=student).order_by("lecture__title")
    return [{"id": pk, "title": title} for pk, title in enrollments.values_list("lecture_id", "lecture__title")]


@transaction.atomic
def create_routed_question(request, service, data, lecture_id):
    if type(lecture_id) is not int or not 0 < lecture_id <= 2**63 - 1:
        raise ValidationError({"qna_lecture_id": "강의를 선택해 주세요."})
    student = data["created_by"]
    if (
        data["post_type"] != "qna" or data["author_role"] != "student" or not student
        or student.user_id != request.user.pk or get_active_membership_role(request.user, request.tenant) != "student"
    ):
        raise PermissionDenied("학생 본인의 질문에만 강의를 선택할 수 있습니다.")
    enrollment = active_question_enrollments(request.tenant).select_for_update(of=("self",)).filter(
        student=student, lecture_id=lecture_id,
    ).first()
    if enrollment is None:
        raise ValidationError({"qna_lecture_id": "현재 수강 중인 강의를 확인해 주세요."})
    post = service.create_post(data, [])
    QnaPostEnrollment.objects.create(post=post, enrollment=enrollment)
    return post


def _members(tenant, *, lock):
    members = TenantMembership.objects.filter(
        tenant=tenant, is_active=True, role__in=STAFF_ROLES, user__is_active=True,
    ).filter(
        Q(user__staff_profile__isnull=True)
        | Q(user__staff_profile__tenant=tenant, user__staff_profile__is_active=True)
    ).order_by("pk")
    if lock:
        members = members.select_for_update(of=("self",))
    return {
        pk: {"id": user_id, "name": staff_name or user_name or "교직원", "role": role}
        for pk, user_id, role, staff_name, user_name in members.values_list(
            "pk", "user_id", "role", "user__staff_profile__name", "user__name",
        )
    }


def _legacy_route(tenant):
    # Never guess from category_label or a student's current course count.
    same_post = PostMapping.objects.filter(post_id=OuterRef("post_id"))
    valid = Q(node__tenant=tenant, node__lecture__tenant=tenant) & (
        Q(node__session_id__isnull=True) | Q(node__session__lecture_id=F("node__lecture_id"))
    )
    eligible = active_question_enrollments(tenant).filter(
        lecture_id=OuterRef("node__lecture_id"), student_id=OuterRef("post__created_by_id"),
    )
    return PostMapping.objects.filter(
        valid, Exists(eligible), ~Exists(same_post.exclude(valid)),
        ~Exists(same_post.exclude(node__lecture_id=OuterRef("node__lecture_id"))),
        post_id=OuterRef("pk"),
    ).values("node__lecture_id")[:1]


class QnaRouting:
    """One request-local directory for the whole page, including filtered counts."""

    def __init__(self, tenant, viewer_id, *, lock=False):
        self.tenant = tenant
        self.viewer_id = viewer_id
        self.members = _members(tenant, lock=lock)
        self.member_ids = {member["id"]: pk for pk, member in self.members.items()}
        self.viewer = self.members.get(self.member_ids.get(viewer_id))
        self.lectures = {}
        raw = list(routing_lectures(tenant, lock=lock))
        for row in raw:
            teacher = self.members.get(row["qna_owner__membership_id"])
            self.lectures[row["id"]] = {
                "id": row["id"], "title": row["title"],
                "teacher_id": teacher["id"] if teacher else None,
                "teacher_name": teacher["name"] if teacher else "",
                "state": "assigned" if teacher else "inactive" if row["qna_owner__id"] else "unassigned",
            }
        self.version = salted_hmac(
            "community.qna_assignments", json.dumps([tenant.pk, self.members, raw], default=str), algorithm="sha256",
        ).hexdigest()

    @property
    def can_manage(self):
        return bool(self.viewer and self.viewer["role"] in ("owner", "admin"))

    def scoped(self, posts, mode="all"):
        tenant = self.tenant
        student = TenantMembership.objects.filter(
            tenant=tenant, user_id=OuterRef("created_by__user_id"), role="student", is_active=True, user__is_active=True,
        )
        active = Q(
            qna_context__enrollment__tenant=tenant, qna_context__enrollment__student_id=F("created_by_id"),
            qna_context__enrollment__status="ACTIVE", qna_context__enrollment__lecture__tenant=tenant,
            qna_context__enrollment__lecture__is_active=True, qna_context__enrollment__lecture__is_system=False,
        )
        eligible = (
            Q(post_type="qna", author_role="student", status="published", created_by__tenant=tenant,
              created_by__deleted_at__isnull=True, tenant=tenant)
            & (Q(published_at__isnull=True) | Q(published_at__lte=timezone.now()))
            & Exists(student) & ~platform_support_q() & (Q(qna_context__isnull=True) | active)
        )
        posts = posts.annotate(
            qna_eligible=ExpressionWrapper(eligible, output_field=BooleanField()),
            qna_course_id=Case(
                When(qna_context__isnull=False, then=F("qna_context__enrollment__lecture_id")),
                default=Subquery(_legacy_route(tenant)), output_field=BigIntegerField(),
            ),
        )
        if mode != "all":
            if not self.viewer:
                raise PermissionDenied()
            posts = posts.filter(qna_eligible=True).filter(self._condition(mode))
        return posts

    def _condition(self, mode):
        if mode == "mine":
            return Q(qna_course_id__in=[
                key for key, row in self.lectures.items() if row["teacher_id"] == self.viewer_id
            ])
        assigned = [key for key, row in self.lectures.items() if row["teacher_id"] is not None]
        return Q(qna_course_id__isnull=True) | ~Q(qna_course_id__in=assigned)

    def assignment(self, post):
        if not self.viewer or not post.qna_eligible:
            return None
        row = self.lectures.get(post.qna_course_id)
        return {
            "lecture_id": row["id"] if row else None, "lecture_title": row["title"] if row else "",
            "teacher_id": row["teacher_id"] if row else None, "teacher_name": row["teacher_name"] if row else "",
            "state": row["state"] if row else "no_lecture",
            "is_mine": bool(row and row["teacher_id"] == self.viewer_id),
        }

    def pending(self):
        if not self.viewer:
            return {"my_pending": 0, "unassigned_pending": 0}
        replies = PostReply.objects.filter(tenant=self.tenant, post_id=OuterRef("pk"))
        posts = PostEntity.objects.filter(~Exists(replies), tenant=self.tenant, post_type="qna")
        return self.scoped(posts).filter(qna_eligible=True).aggregate(
            my_pending=Count("id", filter=self._condition("mine")),
            unassigned_pending=Count("id", filter=self._condition("unassigned")),
        )

    def directory(self):
        if not self.viewer:
            raise PermissionDenied()
        return {
            "version": self.version, "can_manage": self.can_manage,
            "teachers": [{"id": row["id"], "name": row["name"]} for row in self.members.values()],
            "lectures": list(self.lectures.values()), **self.pending(),
        }


@transaction.atomic
def update_owners(tenant, user_id, data):
    # A stable tenant row serializes edits even when no lecture has an owner yet.
    get_object_or_404(Tenant.objects.select_for_update(no_key=True), pk=tenant.pk, is_active=True)
    routes = QnaRouting(tenant, user_id, lock=True)
    if not routes.can_manage:
        raise PermissionDenied("원장 또는 관리자만 질문 담당자를 변경할 수 있습니다.")
    if not constant_time_compare(routes.version, data["expected_version"]):
        raise AssignmentConflict()
    changes = {row["lecture_id"]: row["teacher_id"] for row in data["items"]}
    if len(changes) != len(data["items"]) or not set(changes).issubset(routes.lectures):
        raise ValidationError("현재 학원의 활성 강의를 한 번씩 지정해 주세요.")
    if any(uid is not None and uid not in routes.member_ids for uid in changes.values()):
        raise ValidationError("현재 학원의 활성 교직원을 선택해 주세요.")
    remove = [lid for lid, uid in changes.items() if uid is None]
    QnaLectureOwner.objects.filter(lecture_id__in=remove, lecture__tenant=tenant).delete()
    QnaLectureOwner.objects.bulk_create([
        QnaLectureOwner(lecture_id=lid, membership_id=routes.member_ids[uid])
        for lid, uid in changes.items() if uid is not None and routes.lectures[lid]["teacher_id"] != uid
    ], update_conflicts=True, unique_fields=["lecture"], update_fields=["membership", "updated_at"])
    return QnaRouting(tenant, user_id).directory()
