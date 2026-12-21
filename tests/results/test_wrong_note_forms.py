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
from hwpx import HwpxDocument, validate_package
from lxml import etree
from PIL import Image
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import Tenant, TenantMembership
from apps.domains.results.models import WrongNoteTemplate
from apps.domains.results.serializers.wrong_note_pdf_serializers import authorized_document_options
from apps.domains.results.services.wrong_note_forms import render_form, validate_source
from apps.domains.results.services.wrong_note_hwpx_merge import combine_hwpx
from apps.domains.results.services.wrong_note_native_form import blank_hwpx, sample_hwpx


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
        handle = resolve(url.partition("?")[0])
        request = getattr(self.factory, method)(url, data or {}, format="multipart" if data and "file" in data else "json")
        request.tenant = self.tenant
        force_authenticate(request, user=user or self.teacher)
        return handle.func(request, **handle.kwargs)

    def render(self, fmt, options, *, student="Student One", explanation=""):
        return render_form(
            job=SimpleNamespace(output_format=fmt), tenant=self.tenant,
            enrollment=SimpleNamespace(student=SimpleNamespace(name=student)),
            items=[{"exam_title": "English", "question_number": n, "session_order": 2, "correct_answer": "A",
                    "extra": {"explanation_text": explanation}}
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

    def test_paper_hwpx_preserves_editable_cells_positions_and_batch_members(self):
        raw = self.call("get", "sample/?variant=blank").content
        boxes = {"문제": [0.16, 0.21, 0.66, 0.25], "해설": [0.16, 0.52, 0.66, 0.25],
                 "학생명": [0.23, 0.134, 0.22, 0.04], "문항번호": [0.57, 0.134, 0.23, 0.04]}
        saved = self.call("post", data={
            "name": "Paper", "file": SimpleUploadedFile("blank.hwpx", raw),
            "settings": json.dumps({"boxes": boxes, "fields": ["문제"]}),
        })
        self.assertEqual(saved.status_code, 201, saved.data)
        self.assertEqual(self.call("get").data[0]["settings"], {"boxes": boxes})
        self.assertEqual(self.objects[next(iter(self.objects))], raw)
        pk = saved.data["id"]
        options = {"template_id": pk}
        authorized_document_options(self.tenant, options, output_format="hwpx")
        target = "apps.domains.results.services.wrong_note_pdf_service._load_explanation_image"
        with patch(target, side_effect=lambda *a, **kw: Image.new("RGB", (170, 480), "#107521")):
            first = self.render("hwpx", options)
        self.assertEqual(self.call("delete", f"{pk}/").status_code, 204)
        second = self.render("hwpx", options, student="Two", explanation="정답은 A & B")
        archive, combined = io.BytesIO(), io.BytesIO()
        with zipfile.ZipFile(archive, "w") as students:
            students.writestr("one.hwpx", first)
            students.writestr("two.hwpx", second)
        combine_hwpx(archive, combined)
        self.assertTrue(validate_package(combined.getvalue()).ok)
        with zipfile.ZipFile(combined) as package:
            ids = set()
            for i in range(4):
                section = etree.fromstring(package.read(f"Contents/section{i}.xml"))
                self.assertEqual(len(section.findall(".//{*}tbl")), 2)
                self.assertEqual(section.find("{*}p").get("pageBreak"), "1" if i else "0")
                text = "".join(section.itertext())
                self.assertIn("나의 오답노트", text)
                self.assertIn("Student One" if i < 2 else "Two", text)
                self.assertNotIn("{{", text)
                if i >= 2:
                    self.assertIn("정답은 A & B", text)
                page = section.find(".//{*}pagePr")
                width, height = int(page.get("width")), int(page.get("height"))
                pictures = section.findall(".//{*}pic")
                self.assertEqual(len(pictures), 2 if i < 2 else 1)
                for shape in pictures + section.findall(".//{*}rect"):
                    self.assertNotIn(shape.get("id"), ids)
                    ids.add(shape.get("id"))
                    pos = shape.find("{*}pos")
                    self.assertEqual(shape.get("textWrap"), "IN_FRONT_OF_TEXT")
                    self.assertEqual(pos.get("treatAsChar"), "0")
                    self.assertEqual(pos.get("horzRelTo"), "PAPER")
                    self.assertEqual(pos.get("vertRelTo"), "PAPER")
                for pic, key, ratio in zip(pictures, ("문제", "해설"), (340 / 190, 170 / 480)):
                    x, y, w, h = boxes[key]
                    pos, size = pic.find("{*}pos"), pic.find("{*}sz")
                    pw, ph = int(size.get("width")), int(size.get("height"))
                    self.assertAlmostEqual(pw / ph, ratio, delta=0.001)
                    self.assertAlmostEqual(int(pos.get("horzOffset")) + pw / 2, (x + w / 2) * width, delta=2)
                    self.assertAlmostEqual(int(pos.get("vertOffset")) + ph / 2, (y + h / 2) * height, delta=2)
                    self.assertAlmostEqual(max(pw / (w * width), ph / (h * height)), 1, delta=0.001)

    def test_question_only_paper_keeps_native_logo_and_equation_with_no_solution_lookup(self):
        with HwpxDocument.new() as doc:
            png = io.BytesIO()
            with Image.new("RGB", (18, 24), "#256ABD") as logo:
                logo.save(png, "PNG")
            p = doc.sections[0].paragraphs[0]
            p.add_picture(doc.media.add_image(png.getvalue(), "png").item_id)
            p.add_equation("x + y")
            p.element.find(".//{*}pagePr").set("landscape", "NARROWLY")
            raw = doc.to_bytes()
        saved = self.call("post", data={
            "name": "Landscape", "file": SimpleUploadedFile("landscape.hwpx", raw),
            "settings": json.dumps({"boxes": {"문제": [0.5, 0.5, 0.5, 0.5]}}),
        })
        self.assertEqual(saved.status_code, 201, saved.data)
        with patch("apps.domains.results.services.wrong_note_pdf_service._load_explanation_image") as load:
            result = self.render("hwpx", {"template_id": saved.data["id"]})
            load.assert_not_called()
        with zipfile.ZipFile(io.BytesIO(result)) as package:
            section = etree.fromstring(package.read("Contents/section1.xml"))
            self.assertEqual(section.find(".//{*}equation/{*}script").text, "x + y")
            self.assertEqual(len(section.findall(".//{*}pic")), 2)
            self.assertIn(png.getvalue(), [package.read(k) for k in package.namelist() if k.startswith("BinData/")])
            new_pic = next(pic for pic in section.findall(".//{*}pic") if pic.get("textWrap") == "IN_FRONT_OF_TEXT")
            self.assertEqual(int(new_pic.find("{*}sz").get("width")), 42093)
            self.assertEqual(int(new_pic.find("{*}pos").get("horzOffset")), 42093)

    def test_paper_rejects_bad_boxes_unsafe_controls_and_unusable_pages_before_storage(self):
        raw = blank_hwpx()
        for invalid in (None, {}, {"해설": [0, 0, 1, 1]}, {"문제": [0, 0, 0.3, True]},
                        {"문제": [0.6, 0.5, 0.5, 0.5]}, {"문제": [0, 0, 1, 1], "기타": [0, 0, 1, 1]}):
            with self.assertRaisesRegex(ValueError, "문제 영역"):
                validate_source("hwpx", raw, {"boxes": invalid})
        valid = {"boxes": {"문제": [0, 0, 1, 1]}}
        for old, new in ((b'width="59528"', b'width="0"'), (b'pageBreak="0"', b'pageBreak="1"'),
                         (b"<hp:t/>", b'<hp:pic href="https://invalid.example"/>'),
                         (b"<hp:t/>", b"<hp:script>test</hp:script>"),
                         (b"<hp:t/>", b'<hp:equation><hp:script src="x"/></hp:equation>')):
            buf = io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(raw)) as src, zipfile.ZipFile(buf, "w") as dest:
                for name in src.namelist():
                    data = src.read(name)
                    if name == "Contents/section0.xml":
                        self.assertIn(old, data)
                        data = data.replace(old, new, 1)
                    dest.writestr(name, data)
            rejected = self.call("post", data={
                "name": "Bad", "file": SimpleUploadedFile("broken.hwpx", buf.getvalue()),
                "settings": json.dumps(valid),
            })
            self.assertEqual(rejected.status_code, 400)
        self.assertFalse(self.objects)

    def test_multiline_explanation_reserves_the_whole_block_inside_the_paper_box(self):
        response = self.call("post", data={
            "name": "Multiline", "file": SimpleUploadedFile("blank.hwpx", blank_hwpx()),
            "settings": json.dumps({"boxes": {"문제": [0, 0, 1, 0.5], "해설": [0.1, 0.6, 0.8, 0.2]}}),
        })
        lines = ["정답의 근거", "첫 문장을 확인하세요.", "", "단서 찾기", "둘째 문장의 접속사를 확인하세요.", "", "다시 읽기", "마지막 줄"]
        data = self.render("hwpx", {"template_id": response.data["id"]}, explanation="\n".join(lines))
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            section = etree.fromstring(z.read("Contents/section0.xml"))
            shape = section.find(".//{*}rect")
            body = shape.find("{*}drawText/{*}subList")
            self.assertEqual(body.get("vertAlign"), "TOP")
            self.assertEqual(["".join(p.itertext()) for p in body], lines)
            height = int(shape.find("{*}sz").get("height"))
            inset = int(shape.find("{*}drawText/{*}textMargin").get("top"))
            self.assertGreaterEqual(inset, 0)
            self.assertLessEqual(inset + len(lines) * 1760, height)

    def test_overflowing_paper_text_requires_more_space(self):
        response = self.call("post", data={
            "name": "Narrow", "file": SimpleUploadedFile("blank.hwpx", blank_hwpx()),
            "settings": json.dumps({"boxes": {"문제": [0, 0, 1, 0.5], "해설": [0, 0.6, 0.02, 0.01]}}),
        })
        with self.assertRaisesRegex(ValueError, "해설.*영역을 넓히거나"):
            self.render("hwpx", {"template_id": response.data["id"]}, explanation="줄이지 말아야 할 긴 문장")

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
