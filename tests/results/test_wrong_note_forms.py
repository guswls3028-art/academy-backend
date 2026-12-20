import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import fitz
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import resolve
from hwpx import HwpxDocument
from PIL import Image
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import Tenant, TenantMembership
from apps.domains.results.models import WrongNoteTemplate
from apps.domains.results.serializers.wrong_note_pdf_serializers import authorized_document_options
from apps.domains.results.services.wrong_note_forms import render_form, validate_source
from apps.domains.results.services.wrong_note_native_form import sample_hwpx


class WrongNoteFormTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(code="qa-print-forms", name="Academy")
        self.teacher = get_user_model().objects.create_user(username="forms", tenant=self.tenant)
        TenantMembership.ensure_active(tenant=self.tenant, user=self.teacher, role="teacher")
        self.objects = {}
        self.factory = APIRequestFactory()

        def save(*, fileobj, key, **kwargs):
            self.objects[key] = fileobj.read()

        for target, replacement in (
            ("apps.infrastructure.storage.r2.upload_fileobj_to_r2_storage", save),
            ("apps.infrastructure.storage.r2.get_object_bytes_r2_storage", lambda *, key, **kw: self.objects.get(key)),
            ("apps.domains.results.views.wrong_note_templates.jsw_enabled", lambda tenant: tenant == self.tenant),
            ("apps.core.services.jsw_academy.jsw_enabled", lambda tenant: tenant == self.tenant),
            ("apps.domains.results.throttles.WrongNotePDFCreateThrottle.allow_request", lambda *args: True),
            ("apps.domains.results.services.wrong_note_pdf_service._load_question_image",
             lambda *args, **kw: Image.new("RGB", (340, 190), "#441122")),
            ("apps.domains.results.services.wrong_note_pdf_service._load_explanation_image", lambda *a, **kw: None),
        ):
            self.enterContext(patch(target, replacement))

    def call(self, method, path="", data=None, user=None):
        url = "/api/v1/results/wrong-notes/forms/" + path
        handle = resolve(url)
        request = getattr(self.factory, method)(url, data or {}, format="multipart" if data and "file" in data else "json")
        request.tenant = self.tenant
        force_authenticate(request, user=user or self.teacher)
        return handle.func(request, **handle.kwargs)

    def render(self, fmt, options):
        return render_form(
            job=SimpleNamespace(output_format=fmt), tenant=self.tenant,
            enrollment=SimpleNamespace(student=SimpleNamespace(name="Student One")),
            items=[{"exam_title": "English", "question_number": n, "session_order": 2, "correct_answer": "A"}
                   for n in (1, 2)],
            options=options, deadline_monotonic=None,
        )

    def test_shared_design_permissions_uniqueness_and_archive(self):
        student = get_user_model().objects.create_user(username="example", tenant=self.tenant)
        TenantMembership.ensure_active(tenant=self.tenant, user=student, role="student")
        for url in ("", "sample/", "preview/"):
            self.assertEqual(self.call("get", url, user=student).status_code, 403)
        design = {"name": "Review", "settings": {"layout": "journal", "title": "Daily", "accent": "#803826"}}
        result = self.call("post", data=design)
        self.assertEqual(result.status_code, 201)
        self.assertEqual(self.call("post", data=design).status_code, 400)
        other = Tenant.objects.create(code="qa-print-other", name="Other")
        foreign = WrongNoteTemplate.objects.create(tenant=other, name="Other", kind="hwpx", settings={})
        self.assertEqual([row["name"] for row in self.call("get").data], ["Review"])
        self.assertEqual(self.call("delete", f"{foreign.pk}/").status_code, 404)
        with self.assertRaises(ValidationError):
            authorized_document_options(self.tenant, {"template_id": foreign.pk}, output_format="hwpx")
        self.assertEqual(self.call("delete", f"{result.data['id']}/").status_code, 204)
        self.assertEqual(self.call("post", data=design).status_code, 201)
        self.assertEqual(self.call("get", "preview/").status_code, 400)

    def test_editable_original_and_retry_with_archived_form(self):
        raw = self.call("get", "sample/").content
        data = {"name": "My form", "file": SimpleUploadedFile("form.hwpx", raw)}
        response = self.call("post", data=data)
        self.assertEqual(response.status_code, 201, response.data)
        pk = response.data["id"]
        options = {"template_id": pk, "title": "My & Review"}
        authorized_document_options(self.tenant, options, output_format="hwpx")
        with self.assertRaises(ValidationError):
            authorized_document_options(self.tenant, options, output_format="pdf")
        self.call("delete", f"{pk}/")
        with self.assertRaises(ValidationError):
            authorized_document_options(self.tenant, options, output_format="hwpx")
        result = self.render("hwpx", options)
        with HwpxDocument.open(io.BytesIO(result)) as document:
            self.assertEqual(len(document.sections), 2)
        with zipfile.ZipFile(io.BytesIO(result)) as package:
            section = package.read("Contents/section1.xml")
            for expected in (b"Student One", b"My &amp; Review", b":tbl ", b":pic "):
                self.assertIn(expected, section)
            self.assertNotIn(b"{{", section)
        self.objects[next(iter(self.objects))] = b"modified"
        with self.assertRaisesRegex(ValueError, "원본"):
            self.render("hwpx", options)

    def test_pdf_background_preserves_vectors_and_overlays_question(self):
        with fitz.open() as source:
            page = source.new_page(width=420, height=585)
            page.insert_text((30, 36), "ORIGINAL")
            raw = source.tobytes()
        settings = {"boxes": {"학생명": [0.1, 0.1, 0.4, 0.05], "문제": [0.1, 0.2, 0.7, 0.5]}}
        created = self.call("post", data={
            "name": "Blank", "file": SimpleUploadedFile("template.PDF", raw), "settings": json.dumps(settings),
        })
        self.assertEqual(created.status_code, 201, created.data)
        result = self.render("pdf", {"template_id": created.data["id"]})
        with fitz.open(stream=result, filetype="pdf") as doc:
            self.assertEqual(len(doc), 2)
            for page in doc:
                self.assertEqual(page.rect.width, 420)
                self.assertIn("ORIGINAL", page.get_text())
                self.assertIn("Student One", page.get_text())
                self.assertTrue(page.get_images())
        for invalid in ({}, {"문제": [0, 0, 2, 1]}, {"문제": [0, 0, float("nan"), 1]}):
            with self.assertRaises(ValueError):
                validate_source("pdf", raw, {"boxes": invalid})
        with fitz.open(stream=self.render("pdf", {"layout": "journal"}), filetype="pdf") as doc:
            self.assertIn("RETRY", doc[0].get_text())
            self.assertEqual(len(doc), 2)

    def test_corrupt_sources_and_external_objects_rejected(self):
        for name in ("fake.hwpx", "fake.pdf", "fake.hwp"):
            bad = self.call("post", data={"name": "Bad", "file": SimpleUploadedFile(name, b"bad")})
            self.assertEqual(bad.status_code, 400)
        self.assertFalse(self.objects)
        for replacement in (b"missing", b'<hp:script/>', b'<hp:pic href="http://example.invalid"/>'):
            buf = io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(sample_hwpx())) as src, zipfile.ZipFile(buf, "w") as dest:
                for name in src.namelist():
                    dest.writestr(name, src.read(name).replace("{{학생명}}".encode(), replacement)
                                  if replacement != b"missing" else src.read(name).replace("{{문제}}".encode(), replacement))
            with self.assertRaises(ValueError):
                validate_source("hwpx", buf.getvalue(), {})
