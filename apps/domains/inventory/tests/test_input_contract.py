import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.core.models import Tenant, TenantMembership
from apps.domains.inventory.models import InventoryFile, InventoryFolder
from apps.infrastructure.storage.r2 import generate_presigned_get_url_storage


class InventoryDownloadDispositionTests(SimpleTestCase):
    @patch("apps.infrastructure.storage.r2._storage_bucket", return_value="test-storage")
    @patch("apps.infrastructure.storage.r2._get_s3_client")
    def test_unicode_original_filename_and_header_controls(self, client, bucket):
        generate_presigned_get_url_storage(key="owned-key", filename='qa-한글"\r\n\\.HWP', content_type="application/x-hwp")
        params = client.return_value.generate_presigned_url.call_args.kwargs["Params"]
        self.assertEqual(params["ResponseContentDisposition"],
                         'attachment; filename="download"; filename*=UTF-8\'\'qa-%ED%95%9C%EA%B8%80_.HWP')
        self.assertEqual(params["ResponseContentType"], "application/x-hwp")
        generate_presigned_get_url_storage(key="owned-key")
        self.assertEqual(client.return_value.generate_presigned_url.call_args.kwargs["Params"],
                         {"Bucket": "test-storage", "Key": "owned-key"})


class InventoryInputContractTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Tenant.objects.create(code="qa-inventory-input", name="Input QA")
        cls.user = get_user_model().objects.create_user(username="qa-inventory-input", tenant=cls.tenant)
        TenantMembership.ensure_active(tenant=cls.tenant, user=cls.user, role="teacher")
        cls.folder = InventoryFolder.objects.create(tenant=cls.tenant, scope="admin", name="Original")
        cls.file = InventoryFile.objects.create(
            tenant=cls.tenant, scope="admin", display_name="Original", original_name="qa.pdf",
            r2_key=f"tenants/{cls.tenant.pk}/qa.pdf", description="Original description",
        )

    def setUp(self):
        token = AccessToken.for_user(self.user)
        token["tenant_id"] = self.tenant.pk
        token["token_version"] = self.user.token_version or 0
        self.client = APIClient(HTTP_HOST="api.hakwonplus.com", HTTP_X_TENANT_CODE=self.tenant.code)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.client.raise_request_exception = False

    def call(self, endpoint, body, method="post"):
        return getattr(self.client, method)(
            f"/api/v1/storage/inventory/{endpoint}", json.dumps(body), content_type="application/json",
        )

    def test_non_object_json_never_mutates_or_crashes(self):
        endpoints = [("folders/", "post"), ("move/", "post"), ("presign/", "post"),
                     (f"folders/{self.folder.pk}/", "patch"), (f"files/{self.file.pk}/", "patch")]
        for endpoint, method in endpoints:
            for body in (None, [], True, 1, "value"):
                with self.subTest(endpoint=endpoint, body=body):
                    response = self.call(endpoint, body, method)
                    self.assertEqual(response.status_code, 400, response.content[:200])
        self.file.refresh_from_db()
        self.folder.refresh_from_db()
        self.assertEqual(self.file.display_name, "Original")
        self.assertEqual(self.folder.name, "Original")
        self.assertEqual(InventoryFolder.objects.count(), 1)

    def test_non_string_fields_rejected_without_clearing_existing_data(self):
        cases = [("folders/", "post", {"name": 1}), ("folders/", "post", {"name": "New", "scope": []}),
                 ("move/", "post", {"source_id": self.file.pk, "on_duplicate": True}),
                 ("presign/", "post", {"file_id": self.file.pk, "r2_key": []}),
                 (f"files/{self.file.pk}/", "patch", {"description": False}),
                 (f"folders/{self.folder.pk}/", "patch", {"name": ["New"]})]
        for endpoint, method, body in cases:
            with self.subTest(endpoint=endpoint, body=body):
                self.assertEqual(self.call(endpoint, body, method).status_code, 400)
        self.file.refresh_from_db()
        self.assertEqual(self.file.description, "Original description")

    @patch("apps.domains.inventory.views.generate_presigned_get_url_storage", return_value="https://example.test/qa")
    @patch("apps.domains.inventory.views.do_move_file", return_value={"ok": True})
    def test_invalid_ids_never_select_another_object(self, move, presign):
        for value in (True, False, 1.9, 0, -1, "1.0", "1e0", 2**63, "9" * 5000, []):
            cases = [("folders/", {"name": "New", "parent_id": value}),
                     ("presign/", {"file_id": value, "fileId": self.file.pk}),
                     ("move/", {"source_id": value}),
                     ("move/", {"source_id": self.file.pk, "target_folder_id": value})]
            for endpoint, body in cases:
                with self.subTest(endpoint=endpoint, value=str(value)[:30]):
                    self.assertEqual(self.call(endpoint, body).status_code, 400)
        move.assert_not_called()
        presign.assert_not_called()
        self.assertEqual(InventoryFolder.objects.count(), 1)

    @patch("apps.domains.inventory.views.generate_presigned_get_url_storage", return_value="https://example.test/qa")
    def test_explicit_download_uses_owned_original_metadata_without_changing_preview(self, presign):
        response = self.call("presign/", {"file_id": self.file.pk, "download": True, "filename": "ignored.hwp"})
        self.assertEqual(response.status_code, 200)
        presign.assert_called_once_with(key=self.file.r2_key, expires_in=3600,
                                       filename=self.file.original_name, content_type=self.file.content_type or "application/octet-stream")
        presign.reset_mock()
        self.assertEqual(self.call("presign/", {"file_id": self.file.pk, "download": "true"}).status_code, 400)
        presign.assert_not_called()

    @patch("apps.domains.inventory.views.generate_presigned_get_url_storage", return_value="https://example.test/qa")
    def test_expiry_requires_positive_integer_and_keeps_one_hour_cap(self, presign):
        for expiry in (True, False, 0, -1, 1.5, "1.5", [], 2**63):
            with self.subTest(expiry=expiry):
                self.assertEqual(self.call("presign/", {"file_id": self.file.pk, "expires_in": expiry}).status_code, 400)
        presign.assert_not_called()
        for expiry, expected in ((None, 3600), ("60", 60), (7200, 3600)):
            response = self.call("presign/", {"file_id": str(self.file.pk), "expires_in": expiry})
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["url"], "https://example.test/qa")
            presign.assert_called_with(key=self.file.r2_key, expires_in=expected)
        for primary in (None, ""):
            response = self.call("presign/", {"file_id": primary, "fileId": str(self.file.pk)})
            self.assertEqual(response.status_code, 200, response.content)

    def test_create_rename_and_reload_keep_numeric_string_ids_and_root(self):
        response = self.call("folders/", {"name": "Child", "parent_id": str(self.folder.pk)})
        self.assertEqual(response.status_code, 200, response.content)
        child = InventoryFolder.objects.get(pk=response.json()["id"])
        self.assertEqual(child.parent_id, self.folder.pk)
        for root in (None, ""):
            self.assertEqual(self.call("folders/", {"name": f"Root{root}", "parent_id": root}).status_code, 200)
        self.assertEqual(self.call(f"files/{self.file.pk}/", {"displayName": "Updated", "description": None}, "patch").status_code, 200)
        self.file.refresh_from_db()
        self.assertEqual(self.file.display_name, "Updated")
        self.assertEqual(self.file.description, "")

    def _deep_target(self, depth=5, letter="x"):
        folder = None
        for _ in range(depth):
            folder = InventoryFolder.objects.create(
                tenant=self.tenant, scope="admin", name=letter * 100, parent=folder,
            )
        return folder

    @patch("apps.domains.inventory.views.compensate_unattached_storage_object")
    @patch("apps.domains.inventory.views.upload_fileobj_to_r2_storage")
    def test_upload_checks_stored_metadata_before_put_and_allows_retry(self, put, cleanup):
        def upload(**fields):
            file = SimpleUploadedFile("qa.pdf", b"%PDF-1.4", content_type="application/pdf")
            return self.client.post(
                "/api/v1/storage/inventory/upload/", {"file": file, **fields}, format="multipart",
            )

        for invalid in (
            {"display_name": "가" * 256}, {"icon": "x" * 65}, {"folder_id": self._deep_target().pk},
            {"folder_id": self._deep_target(4, "가").pk},  # Fits varchar(512), exceeds 1024 UTF-8 bytes.
        ):
            with self.subTest(field=next(iter(invalid))):
                response = upload(**invalid)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.json()["code"], "inventory_metadata_too_long")
        put.assert_not_called()
        cleanup.assert_not_called()
        self.assertEqual(InventoryFile.objects.count(), 1)
        response = upload(display_name="가" * 255, icon="x" * 64)
        self.assertEqual(response.status_code, 200, response.content)
        saved = InventoryFile.objects.get(pk=response.json()["id"])
        self.assertEqual((saved.display_name, saved.icon), ("가" * 255, "x" * 64))
        put.assert_called_once()

    @patch("apps.domains.inventory.services.compensate_unattached_storage_object")
    @patch("apps.domains.inventory.services.delete_object_r2_storage")
    @patch("apps.domains.inventory.services.copy_object_r2_storage", side_effect=RuntimeError("unexpected copy"))
    def test_move_checks_all_destination_keys_before_first_copy(self, copy, delete, cleanup):
        # Dragging the folder would fit the first file but overflow its nested child's key.
        nested = InventoryFolder.objects.create(
            tenant=self.tenant, scope="admin", parent=self.folder, name="Nested",
        )
        InventoryFile.objects.create(
            tenant=self.tenant, scope="admin", folder=nested, original_name="nested.pdf",
            display_name="y" * 200, r2_key=f"tenants/{self.tenant.pk}/nested.pdf",
        )
        self.file.folder = self.folder
        self.file.save(update_fields=["folder"])
        for kind, source, deep in [
            ("file", self.file, self._deep_target()), ("folder", self.folder, self._deep_target(3)),
        ]:
            with self.subTest(kind=kind):
                response = self.call("move/", {
                    "type": kind, "source_id": source.pk, "target_folder_id": deep.pk,
                })
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.json()["code"], "inventory_metadata_too_long")
        copy.assert_not_called()
        delete.assert_not_called()
        cleanup.assert_not_called()
        self.file.refresh_from_db()
        self.folder.refresh_from_db()
        self.assertEqual(self.file.folder_id, self.folder.pk)
        self.assertEqual(self.file.r2_key, f"tenants/{self.tenant.pk}/qa.pdf")
        self.assertIsNone(self.folder.parent_id)

    @patch("apps.domains.inventory.services.delete_object_r2_storage")
    @patch("apps.domains.inventory.services.copy_object_r2_storage")
    @patch("apps.domains.inventory.services.compensate_unattached_storage_object")
    def test_duplicate_folder_rename_keeps_nested_keys_without_per_file_ancestry_queries(self, cleanup, copy, delete):
        target = InventoryFolder.objects.create(tenant=self.tenant, scope="admin", name="Target")
        InventoryFolder.objects.create(tenant=self.tenant, scope="admin", parent=target, name=self.folder.name)
        nested = InventoryFolder.objects.create(
            tenant=self.tenant, scope="admin", parent=self.folder, name="Nested",
        )
        for i in range(10):
            InventoryFile.objects.create(
                tenant=self.tenant, scope="admin", folder=nested, original_name=f"{i}.pdf",
                display_name=f"{i}.pdf", r2_key=f"tenants/{self.tenant.pk}/admin/inventory/Original/Nested/{i}.pdf",
            )
        with CaptureQueriesContext(connection) as captured:
            response = self.call("move/", {"type": "folder", "source_id": self.folder.pk,
                                           "target_folder_id": target.pk, "on_duplicate": "rename"})
        self.assertEqual(response.status_code, 200, response.content)
        self.folder.refresh_from_db()
        self.assertEqual((self.folder.parent_id, self.folder.name), (target.pk, "Original_복사본"))
        paths = list(InventoryFile.objects.filter(folder=nested).values_list("r2_key", flat=True))
        self.assertEqual(len(paths), 10)
        self.assertEqual(copy.call_count, 10)
        self.assertEqual(cleanup.call_count, 10)
        folder_reads = [q for q in captured if "SELECT" in q["sql"] and
                        InventoryFolder._meta.db_table in q["sql"]]
        self.assertTrue(all("/Target/Original_복사본/Nested/" in key for key in paths))
        self.assertLess(len(folder_reads), 18)

    @patch("apps.domains.inventory.services.delete_object_r2_storage")
    @patch("apps.domains.inventory.services.copy_object_r2_storage")
    def test_duplicate_rename_overflow_even_without_nested_files(self, copy, delete):
        target = InventoryFolder.objects.create(tenant=self.tenant, scope="admin", name="Target")
        # A legacy long name fits the column until the duplicate suffix is added.
        name = "x" * 255
        source = InventoryFolder.objects.create(tenant=self.tenant, scope="admin", name=name)
        InventoryFolder.objects.create(tenant=self.tenant, scope="admin", name=name, parent=target)
        response = self.call("move/", {"type": "folder", "source_id": source.pk,
                                       "target_folder_id": target.pk, "on_duplicate": "rename"})
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["code"], "inventory_metadata_too_long")
        source.refresh_from_db()
        self.assertEqual((source.name, source.parent_id), (name, None))
        copy.assert_not_called()
        delete.assert_not_called()

    def test_storage_key_byte_limit_includes_the_multibyte_boundary(self):
        from apps.domains.inventory.services import file_metadata_length_error
        self.assertIsNone(file_metadata_length_error(r2_key="가" * 341 + "a"))
        self.assertIsNotNone(file_metadata_length_error(r2_key="가" * 341 + "aa"))

    def test_folder_name_length_matches_rename_contract(self):
        self.assertEqual(self.call("folders/", {"name": "x" * 101}).status_code, 400)
        self.assertEqual(self.call("folders/", {"name": "x" * 100}).status_code, 200)
