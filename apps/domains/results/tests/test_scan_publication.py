from io import BytesIO
from unittest.mock import patch

import pytest
from PIL import Image
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.domains.results.tests.test_omr_reassignment import correct_student, scored_paper  # noqa: F401
from apps.domains.results.views.admin_exam_result_detail_view import AdminExamResultDetailView
from apps.domains.results.views.scan_publication import AdminScanDecisionView, AdminScanPageView, StudentScanPageView
from apps.domains.results.views.student_exam_result_view import MyExamResultView


def _call(view, user, tenant, exam, *, enrollment=None, version=None, data=None):
    factory = APIRequestFactory()
    kwargs = {"exam_id": exam.pk}
    if enrollment:
        kwargs["enrollment_id"] = enrollment.pk
    if version:
        kwargs["page"] = 1
    if data is not None:
        request = factory.put("/", data, format="json")
    else:
        request = factory.get("/", {"version": version} if version else {})
    request.tenant = tenant
    force_authenticate(request, user=user)
    return view.as_view()(request, **kwargs)


@pytest.fixture
def paper(scored_paper):  # noqa: F811
    tenant, exam, first, second, sub = scored_paper
    exam.answer_visibility = "always"
    exam.save()
    sub.file_key = f"tenants/{tenant.id}/ai/submissions/{sub.id}/{'a' * 32}.jpg"
    sub.save()
    return tenant, exam, first, second, sub


def _settings(paper):
    tenant, exam, first, _, sub = paper
    response = _call(AdminExamResultDetailView, sub.user, tenant, exam, enrollment=first)
    assert response.status_code == 200
    return response.data["scan_publication"]


def _decide(paper, version, published=True, verified=True):
    tenant, exam, first, _, sub = paper
    return _call(AdminScanDecisionView, sub.user, tenant, exam, enrollment=first, data={
        "expected_version": version, "published": published, "verified": verified,
    })


def test_staff_confirmation_owner_only_no_storage_url_and_old_link_revocation(paper):
    tenant, exam, first, second, sub = paper
    student = first.student.user
    assert "scan_review" not in _call(MyExamResultView, student, tenant, exam).data
    initial = _settings(paper)
    assert not initial["published"]
    assert _decide(paper, initial["version"], verified=False).status_code == 400
    source = BytesIO()
    Image.new("RGB", (70, 45), color="white").save(source, format="JPEG", comment=b"private-metadata")
    with patch("apps.infrastructure.storage.r2.read_ai_submission", return_value=source.getvalue()) as storage:
        preview = _call(AdminScanPageView, sub.user, tenant, exam, enrollment=first, version=initial["version"])
        assert preview.status_code == 200
        published = _decide(paper, initial["version"])
        assert published.status_code == 200
        assert _decide(paper, initial["version"]).status_code == 409
        version = published.data["version"]
        assert _settings(paper)["version"] == version
        assert _call(MyExamResultView, student, tenant, exam).data["scan_review"]["version"] == version
        response = _call(StudentScanPageView, student, tenant, exam, version=version)
        assert response.status_code == 200
        assert response["Cache-Control"] == "private, no-store"
        assert response["Content-Type"] == "image/jpeg"
        assert b"private-metadata" not in response.content
        storage.reset_mock()
        assert _call(StudentScanPageView, second.student.user, tenant, exam, version=version).status_code == 404
        assert _call(AdminScanPageView, student, tenant, exam, enrollment=first, version=version).status_code == 403
        exam.answer_visibility = "hidden"
        exam.save()
        assert _call(StudentScanPageView, student, tenant, exam, version=version).status_code == 404
        exam.answer_visibility = "always"
        exam.save()
        revoked = _decide(paper, version, published=False)
        assert revoked.status_code == 200
        assert _call(StudentScanPageView, student, tenant, exam, version=version).status_code == 404
        assert _decide(paper, revoked.data["version"]).status_code == 200
        assert _call(StudentScanPageView, student, tenant, exam, version=version).status_code == 404
        storage.assert_not_called()


def test_correction_never_moves_publication(paper):
    tenant, exam, first, second, sub = paper
    version = _decide(paper, _settings(paper)["version"]).data["version"]
    assert correct_student(tenant, sub, second).status_code == 200
    with patch("apps.infrastructure.storage.r2.read_ai_submission") as storage:
        for enrollment in (first, second):
            assert _call(StudentScanPageView, enrollment.student.user, tenant, exam, version=version).status_code == 404
        storage.assert_not_called()


def test_cross_tenant_storage_key_never_eligible(paper):
    tenant, exam, first, _, sub = paper
    sub.file_key = sub.file_key.replace(f"/{tenant.pk}/ai/", f"/{tenant.pk + 1}/ai/")
    sub.save()
    response = _call(AdminExamResultDetailView, sub.user, tenant, exam, enrollment=first)
    assert "scan_publication" not in response.data
