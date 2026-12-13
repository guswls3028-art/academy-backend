# PATH: apps/domains/inventory/services.py
# 이동 로직: R2 Copy → DB 업데이트 → R2 Delete (실패 시 원본 삭제 안 함)

from __future__ import annotations

import json
from django.db import transaction

from ..models import InventoryFolder, InventoryFile
from ..r2_path import build_r2_key, folder_path_string, safe_filename
from apps.core.models import Tenant
from academy.adapters.db.django import repositories_inventory as inv_repo
from apps.support.inventory.matchup_dependencies import (
    lock_matchup_delete_protection_result,
    matchup_delete_protection_result,
)
from apps.support.inventory.storage_cleanup_dependencies import (
    compensate_unattached_storage_object,
    ensure_storage_inventory_key_attachable,
)
from apps.support.inventory.student_dependencies import active_student_id_for_storage
from apps.support.results.student_reported_scores import inventory_files_have_any_reported_score
from apps.support.surveys import survey_attachment_protection
from apps.support.students.namespace_lock import (
    lock_student_creation_tenant_reference,
    lock_student_ps_namespaces,
)

try:
    from apps.infrastructure.storage.r2 import (
        copy_object_r2_storage,
        delete_object_r2_storage,
    )
except ImportError:
    copy_object_r2_storage = None
    delete_object_r2_storage = None


def file_metadata_length_error(
    *, r2_key: str, display_name: str = "", icon: str = "", content_type: str = "",
    original_name: str = "", student_ps: str = "",
) -> str | None:
    """Check the final DB values before uploading or copying an object."""
    # R2 limits the UTF-8 key to 1024 bytes. The DB limits characters.
    if len(r2_key) > InventoryFile._meta.get_field("r2_key").max_length or len(r2_key.encode("utf-8")) > 1024:
        return "파일 저장 경로가 너무 깁니다. 상위 폴더를 선택하거나 파일명과 폴더명을 줄여 주세요."
    for field, value, label in (
        ("display_name", display_name, "표시 이름"),
        ("original_name", original_name, "원본 파일명"),
        ("icon", icon, "아이콘"),
        ("content_type", content_type, "파일 형식"),
        ("student_ps", student_ps, "학생 번호"),
    ):
        limit = InventoryFile._meta.get_field(field).max_length
        if len(value) > limit:
            return f"{label} 항목은 {limit}자 이하로 입력해 주세요."
    return None


def _folder_path_parts(folder: InventoryFolder | None, tenant: Tenant, scope: str, student_ps: str) -> list[str]:
    """폴더부터 루트까지 이름 리스트 (루트가 마지막)."""
    parts = []
    f = folder
    while f:
        parts.append(f.name)
        f = f.parent
    return list(reversed(parts))


def _get_folder_path_str(folder: InventoryFolder | None, tenant: Tenant, scope: str, student_ps: str) -> str:
    return folder_path_string(_folder_path_parts(folder, tenant, scope, student_ps))


def _filename_from_r2_key(r2_key: str) -> str:
    """R2 key에서 마지막 파일명만 추출."""
    return r2_key.split("/")[-1] if r2_key else ""


def _cleanup_uncommitted_copies(
    *,
    tenant: Tenant,
    copied_keys: list[str],
    uncertain_keys: set[str] | None = None,
) -> bool:
    cleanup_safe = True
    uncertain = uncertain_keys or set()
    for copied_key in copied_keys:
        try:
            compensate_unattached_storage_object(
                tenant_id=tenant.id,
                key=copied_key,
                uncertain_write=copied_key in uncertain,
            )
        except Exception:
            cleanup_safe = False
    return cleanup_safe


def inventory_move_lock_token(*, scope: str, student_ps: str) -> str:
    return student_ps if scope == "student" else "__admin_inventory_move__"


def _inventory_namespace_snapshot(
    *,
    tenant: Tenant,
    scope: str,
    student_ps: str,
) -> tuple[tuple, tuple]:
    metadata_filters = {"tenant": tenant, "scope": scope}
    if scope == "student":
        metadata_filters["student_ps"] = student_ps
    folders = tuple(
        InventoryFolder.objects.filter(**metadata_filters)
        .order_by("id")
        .values_list("id", "parent_id", "name", "updated_at")
    )
    files = tuple(
        InventoryFile.objects.filter(**metadata_filters)
        .order_by("id")
        .values_list("id", "folder_id", "r2_key", "display_name", "updated_at")
    )
    return folders, files


def _folder_target_is_descendant(
    *,
    tenant: Tenant,
    scope: str,
    student_ps: str,
    source_folder_id: int,
    target_folder_id: int | None,
) -> bool:
    current_id = target_folder_id
    seen: set[int] = set()
    while current_id is not None:
        if current_id == source_folder_id or current_id in seen:
            return True
        seen.add(current_id)
        filters = {"tenant": tenant, "scope": scope, "id": current_id}
        if scope == "student":
            filters["student_ps"] = student_ps
        row = InventoryFolder.objects.filter(**filters).values_list(
            "parent_id",
            flat=True,
        ).first()
        if row is None:
            return False
        current_id = row
    return False


def _check_duplicate_file(target_folder_id: int | None, tenant: Tenant, scope: str, student_ps: str, display_name: str):
    qs = inv_repo.inventory_file_filter_folder(tenant, scope, target_folder_id)
    if scope == "student":
        qs = qs.filter(student_ps=student_ps)
    return qs.filter(display_name=display_name).order_by("id").first()


def _matchup_delete_protection_result(files: list[InventoryFile]) -> dict | None:
    return matchup_delete_protection_result(files)


class _InventoryMoveRejected(Exception):
    def __init__(self, result: dict):
        super().__init__(result.get("code") or result.get("detail") or "move rejected")
        self.result = result


def _reported_score_move_rejection(*, overwrite: bool, folder: bool) -> dict:
    if folder:
        action = "덮어쓸" if overwrite else "이동할"
        detail = f"검수 기록과 연결된 성적표 원본이 포함되어 폴더를 {action} 수 없습니다."
    else:
        action = "덮어쓸" if overwrite else "이동할"
        detail = f"검수 기록과 연결된 성적표 원본은 {action} 수 없습니다."
    return {
        "ok": False,
        "detail": detail,
        "code": "reported_score_evidence_protected",
        "status": 409,
    }


def _raise_if_locked_files_are_protected(
    *,
    tenant: Tenant,
    file_ids: list[int],
    overwrite: bool,
    folder: bool,
    matchup: bool,
) -> None:
    protection = survey_attachment_protection(tenant=tenant, file_ids=file_ids)
    if protection:
        raise _InventoryMoveRejected(protection)
    if matchup:
        protection_result = lock_matchup_delete_protection_result(
            tenant=tenant,
            inventory_file_ids=file_ids,
        )
        if protection_result:
            raise _InventoryMoveRejected(protection_result)
    if inventory_files_have_any_reported_score(
        tenant=tenant,
        file_ids=file_ids,
    ):
        raise _InventoryMoveRejected(
            _reported_score_move_rejection(overwrite=overwrite, folder=folder)
        )


def move_file(
    *,
    tenant: Tenant,
    scope: str,
    student_ps: str,
    source_file_id: int,
    target_folder_id: int | None,
    on_duplicate: str | None = None,
) -> dict:
    """
    파일 이동: R2 Copy → DB 업데이트 → R2 Delete.
    실패 시 원본 R2 객체는 삭제하지 않음.
    """
    if not copy_object_r2_storage or not delete_object_r2_storage:
        return {"ok": False, "detail": "R2 storage not configured"}

    source = inv_repo.inventory_file_get_by_id(tenant, source_file_id)
    if not source or source.scope != scope or (scope == "student" and source.student_ps != student_ps):
        return {"ok": False, "detail": "Source file not found", "status": 404}
    if inventory_files_have_any_reported_score(tenant=tenant, file_ids=[source.id]):
        return {
            "ok": False,
            "detail": "검수 기록과 연결된 성적표 원본은 이동할 수 없습니다.",
            "code": "reported_score_evidence_protected",
            "status": 409,
        }

    target_folder = None
    if target_folder_id:
        target_folder = inv_repo.inventory_folder_get_by_id(tenant, target_folder_id)
        if not target_folder or target_folder.scope != scope or (scope == "student" and target_folder.student_ps != student_ps):
            return {"ok": False, "detail": "Target folder not found", "status": 404}

    if source.folder_id == target_folder_id:
        return {"ok": True, "detail": "Already in target"}

    target_path = _get_folder_path_str(target_folder, tenant, scope, student_ps)
    display_name = source.display_name

    existing = _check_duplicate_file(target_folder_id, tenant, scope, student_ps, display_name)
    overwrite_existing = None
    if existing and existing.id != source_file_id:
        if on_duplicate == "overwrite":
            overwrite_existing = existing
        elif on_duplicate == "rename":
            base, ext = "", ""
            if "." in display_name:
                idx = display_name.rfind(".")
                base, ext = display_name[:idx], display_name[idx:]
            else:
                base = display_name
            display_name = f"{base}_복사본{ext}" if ext else f"{base}_복사본"
        else:
            return {"ok": False, "status": 409, "code": "duplicate", "existing_name": display_name, "detail": "File with same name exists"}

    if overwrite_existing:
        protection_result = _matchup_delete_protection_result([overwrite_existing])
        if protection_result:
            return protection_result
        if inventory_files_have_any_reported_score(
            tenant=tenant,
            file_ids=[overwrite_existing.id],
        ):
            return {
                "ok": False,
                "detail": "검수 기록과 연결된 성적표 원본은 덮어쓸 수 없습니다.",
                "code": "reported_score_evidence_protected",
                "status": 409,
            }

    new_key = build_r2_key(
        tenant_id=tenant.id,
        scope=scope,
        student_ps=student_ps,
        folder_path=target_path,
        # A move always writes to a fresh object key. In particular, overwrite
        # must never CopyObject directly onto the destination's canonical key:
        # an ambiguous provider timeout could corrupt bytes still owned by the
        # destination row before the DB ownership change commits.
        file_name=safe_filename(display_name),
    )

    error = file_metadata_length_error(r2_key=new_key, display_name=display_name)
    if error:
        return {"ok": False, "status": 400, "code": "inventory_metadata_too_long", "detail": error}

    old_key = source.r2_key
    namespace_snapshot = _inventory_namespace_snapshot(
        tenant=tenant,
        scope=scope,
        student_ps=student_ps,
    )
    try:
        copy_object_r2_storage(source_key=old_key, dest_key=new_key)
    except Exception:
        cleanup_safe = _cleanup_uncommitted_copies(
            tenant=tenant,
            copied_keys=[new_key],
            uncertain_keys={new_key},
        )
        detail = "파일 이동용 저장소 복사에 실패했습니다. 다시 시도해 주세요."
        if not cleanup_safe:
            detail = "파일 이동에 실패했고 임시 저장자료 정리 확인이 필요합니다."
        return {
            "ok": False,
            "code": "inventory_storage_copy_failed",
            "detail": detail,
            "status": 502,
        }

    try:
        with transaction.atomic():
            lock_student_creation_tenant_reference(tenant_id=tenant.id)
            lock_student_ps_namespaces(
                tenant_id=tenant.id,
                ps_numbers=(
                    inventory_move_lock_token(
                        scope=scope,
                        student_ps=student_ps,
                    ),
                ),
            )
            if scope == "student":
                if active_student_id_for_storage(
                    tenant_id=tenant.id,
                    ps_number=student_ps,
                ) is None:
                    raise ValueError("student storage owner changed during move")
            if _inventory_namespace_snapshot(
                tenant=tenant,
                scope=scope,
                student_ps=student_ps,
            ) != namespace_snapshot:
                raise ValueError("inventory namespace changed during move")
            object_filters = {"tenant": tenant, "scope": scope}
            if scope == "student":
                object_filters["student_ps"] = student_ps
            if InventoryFile.objects.select_for_update().filter(
                **object_filters,
                id=source.id,
                r2_key=old_key,
            ).first() is None:
                raise ValueError("inventory file changed during move")
            if target_folder_id and not InventoryFolder.objects.select_for_update().filter(
                **object_filters,
                id=target_folder_id,
            ).exists():
                raise ValueError("inventory folder changed during move")
            if overwrite_existing and InventoryFile.objects.select_for_update().filter(
                **object_filters,
                id=overwrite_existing.id,
                r2_key=overwrite_existing.r2_key,
            ).first() is None:
                raise ValueError("inventory overwrite target changed during move")
            _raise_if_locked_files_are_protected(
                tenant=tenant,
                file_ids=[source.id],
                overwrite=False,
                folder=False,
                matchup=False,
            )
            if overwrite_existing:
                _raise_if_locked_files_are_protected(
                    tenant=tenant,
                    file_ids=[overwrite_existing.id],
                    overwrite=True,
                    folder=False,
                    matchup=True,
                )
            ensure_storage_inventory_key_attachable(
                tenant_id=tenant.id,
                key=new_key,
            )
            if overwrite_existing:
                overwrite_existing.delete()
            source.folder_id = target_folder_id
            source.r2_key = new_key
            source.display_name = display_name
            source.save(update_fields=["folder_id", "r2_key", "display_name", "updated_at"])
    except _InventoryMoveRejected as exc:
        _cleanup_uncommitted_copies(
            tenant=tenant,
            copied_keys=[new_key],
        )
        return exc.result
    except Exception as exc:
        cleanup_safe = _cleanup_uncommitted_copies(
            tenant=tenant,
            copied_keys=[new_key],
        )
        is_conflict = isinstance(exc, ValueError)
        detail = (
            "파일 이동 중 저장정보가 변경되었습니다. 새로고침 후 다시 시도해 주세요."
            if is_conflict
            else "파일 이동 정보를 저장하지 못했습니다. 다시 시도해 주세요."
        )
        if not cleanup_safe:
            detail = "파일 이동에 실패했고 임시 저장자료 정리 확인이 필요합니다."
        return {
            "ok": False,
            "code": (
                "inventory_move_conflict"
                if is_conflict
                else "inventory_move_commit_failed"
            ),
            "detail": detail,
            "status": 409 if is_conflict else 500,
        }

    cleanup_keys = [old_key]
    if overwrite_existing:
        cleanup_keys.append(overwrite_existing.r2_key)
    _cleanup_uncommitted_copies(
        tenant=tenant,
        copied_keys=list(dict.fromkeys(cleanup_keys)),
    )
    return {"ok": True}


def _collect_folder_tree(folder: InventoryFolder, tenant: Tenant, scope: str, student_ps: str):
    """폴더와 그 하위 모든 폴더·파일 수집."""
    folders = [folder]
    files = list(inv_repo.inventory_file_filter_scope_folder(tenant, scope, folder))
    if scope == "student":
        files = [f for f in files if f.student_ps == student_ps]
    for child in inv_repo.inventory_folder_filter_parent(tenant, folder):
        if scope == "student" and child.student_ps != student_ps:
            continue
        sub_f, sub_files = _collect_folder_tree(child, tenant, scope, student_ps)
        folders.extend(sub_f)
        files.extend(sub_files)
    return folders, files


def _delete_folder_tree_r2_and_db(folder: InventoryFolder, tenant: Tenant, scope: str, student_ps: str) -> None:
    """폴더와 하위 모든 파일·폴더를 R2 및 DB에서 삭제 (이동 시 덮어쓰기용)."""
    for child in inv_repo.inventory_folder_filter_parent(tenant, folder):
        if scope == "student" and child.student_ps != student_ps:
            continue
        _delete_folder_tree_r2_and_db(child, tenant, scope, student_ps)
    files = list(inv_repo.inventory_file_filter_scope_folder(tenant, scope, folder))
    if scope == "student":
        files = [f for f in files if f.student_ps == student_ps]
    for inv_file in files:
        try:
            delete_object_r2_storage(key=inv_file.r2_key)
        except Exception:
            pass
        inv_file.delete()
    folder.delete()


def delete_folder_recursive(
    *,
    tenant: Tenant,
    folder: InventoryFolder,
    scope: str,
    student_ps: str,
    recursive: bool = True,
) -> dict:
    """Delete metadata atomically; clean detached objects only after commit."""
    from .deletion import delete_folder_recursive as delete_tree

    return delete_tree(tenant=tenant, folder=folder, scope=scope, student_ps=student_ps, recursive=recursive)


def move_folder(
    *,
    tenant: Tenant,
    scope: str,
    student_ps: str,
    source_folder_id: int,
    target_folder_id: int | None,
    on_duplicate: str | None = None,
) -> dict:
    """
    폴더 이동: 하위 모든 파일에 대해 R2 Copy → DB 업데이트 → R2 Delete.
    폴더 자체의 parent_id 업데이트 포함. 실패 시 원본 삭제 안 함.
    """
    if not copy_object_r2_storage or not delete_object_r2_storage:
        return {"ok": False, "detail": "R2 storage not configured"}

    source_folder = inv_repo.inventory_folder_get_by_id(tenant, source_folder_id)
    if not source_folder or source_folder.scope != scope or (scope == "student" and source_folder.student_ps != student_ps):
        return {"ok": False, "detail": "Source folder not found", "status": 404}

    target_folder = None
    if target_folder_id:
        target_folder = inv_repo.inventory_folder_get_by_id(tenant, target_folder_id)
        if not target_folder or target_folder.scope != scope or (scope == "student" and target_folder.student_ps != student_ps):
            return {"ok": False, "detail": "Target folder not found", "status": 404}
        f = target_folder
        while f:
            if f.id == source_folder_id:
                return {"ok": False, "detail": "Cannot move folder into itself or descendant", "status": 400}
            f = f.parent

    folders, files = _collect_folder_tree(source_folder, tenant, scope, student_ps)
    if inventory_files_have_any_reported_score(
        tenant=tenant,
        file_ids=[inventory_file.id for inventory_file in files],
    ):
        return {
            "ok": False,
            "detail": "검수 기록과 연결된 성적표 원본이 포함되어 폴더를 이동할 수 없습니다.",
            "code": "reported_score_evidence_protected",
            "status": 409,
        }

    if source_folder.parent_id == target_folder_id:
        return {"ok": True, "detail": "Already in target"}

    overwrite_folders: list[InventoryFolder] = []
    overwrite_files: list[InventoryFile] = []
    q = inv_repo.inventory_folder_filter_parent_id_name(tenant, target_folder_id, source_folder.name).filter(scope=scope)
    if scope == "student":
        q = q.filter(student_ps=student_ps)
    existing_sibling = q.order_by("id").first()
    overwrite_folder = None
    source_folder_renamed = False
    if existing_sibling and existing_sibling.id != source_folder_id:
        if on_duplicate == "overwrite":
            overwrite_folder = existing_sibling
        elif on_duplicate == "rename":
            source_folder.name = f"{source_folder.name}_복사본"
            if len(source_folder.name) > InventoryFolder._meta.get_field("name").max_length:
                return {"ok": False, "status": 400, "code": "inventory_metadata_too_long",
                        "detail": "복사본 폴더 이름이 너무 깁니다. 원래 폴더 이름을 줄여 주세요."}
            source_folder_renamed = True
        else:
            return {"ok": False, "status": 409, "code": "duplicate", "existing_name": source_folder.name, "detail": "Folder with same name exists"}

    if overwrite_folder:
        overwrite_folders, overwrite_files = _collect_folder_tree(
            overwrite_folder,
            tenant,
            scope,
            student_ps,
        )
        protection_result = _matchup_delete_protection_result(overwrite_files)
        if protection_result:
            return protection_result
        if inventory_files_have_any_reported_score(
            tenant=tenant,
            file_ids=[inventory_file.id for inventory_file in overwrite_files],
        ):
            return {
                "ok": False,
                "detail": "검수 기록과 연결된 성적표 원본이 포함되어 폴더를 덮어쓸 수 없습니다.",
                "code": "reported_score_evidence_protected",
                "status": 409,
            }

    # The tree is parent-first. Build each destination once by ID, including a
    # renamed root, instead of matching the new name against old file paths.
    target_path = _get_folder_path_str(target_folder, tenant, scope, student_ps)
    destination_paths = {}
    for folder in folders:
        if folder.scope != scope:
            return {"ok": False, "status": 400, "detail": "폴더의 저장소 범위를 확인해 주세요."}
        parent_path = target_path if folder.pk == source_folder_id else destination_paths[folder.parent_id]
        segment = folder_path_string([folder.name])
        destination_paths[folder.pk] = f"{parent_path}/{segment}" if parent_path else segment

    copy_plans = []
    for inv_file in files:
        old_key = inv_file.r2_key
        new_folder_path = destination_paths[inv_file.folder_id]
        new_key = build_r2_key(
            tenant_id=tenant.id,
            scope=scope,
            student_ps=student_ps,
            folder_path=new_folder_path,
            # Keep every pre-commit copy detached from canonical destination
            # objects. The DB commit is the sole ownership hand-off.
            file_name=safe_filename(inv_file.display_name),
        )
        error = file_metadata_length_error(r2_key=new_key)
        if error:
            return {"ok": False, "status": 400, "code": "inventory_metadata_too_long", "detail": error}
        copy_plans.append((inv_file, old_key, new_key))

    namespace_snapshot = _inventory_namespace_snapshot(
        tenant=tenant,
        scope=scope,
        student_ps=student_ps,
    )
    copied_keys: list[str] = []
    for inv_file, old_key, new_key in copy_plans:
        try:
            copy_object_r2_storage(source_key=old_key, dest_key=new_key)
            copied_keys.append(new_key)
        except Exception:
            cleanup_safe = _cleanup_uncommitted_copies(
                tenant=tenant,
                copied_keys=[*copied_keys, new_key],
                uncertain_keys={new_key},
            )
            detail = "폴더 이동용 저장소 복사에 실패했습니다. 다시 시도해 주세요."
            if not cleanup_safe:
                detail = "폴더 이동에 실패했고 임시 저장자료 정리 확인이 필요합니다."
            return {
                "ok": False,
                "code": "inventory_storage_copy_failed",
                "detail": detail,
                "status": 502,
            }

    try:
        with transaction.atomic():
            lock_student_creation_tenant_reference(tenant_id=tenant.id)
            lock_student_ps_namespaces(
                tenant_id=tenant.id,
                ps_numbers=(
                    inventory_move_lock_token(
                        scope=scope,
                        student_ps=student_ps,
                    ),
                ),
            )
            if scope == "student":
                if active_student_id_for_storage(
                    tenant_id=tenant.id,
                    ps_number=student_ps,
                ) is None:
                    raise ValueError("student storage owner changed during move")
            if _inventory_namespace_snapshot(
                tenant=tenant,
                scope=scope,
                student_ps=student_ps,
            ) != namespace_snapshot:
                raise ValueError("inventory namespace changed during move")
            object_filters = {"tenant": tenant, "scope": scope}
            if scope == "student":
                object_filters["student_ps"] = student_ps
            folder_ids = sorted(item.id for item in folders)
            file_ids = sorted(item.id for item in files)
            locked_folder_ids = tuple(
                InventoryFolder.objects.select_for_update()
                .filter(**object_filters, id__in=folder_ids)
                .order_by("id")
                .values_list("id", flat=True)
            )
            if locked_folder_ids != tuple(folder_ids):
                raise ValueError("inventory folder tree changed during move")
            locked_file_rows = tuple(
                InventoryFile.objects.select_for_update()
                .filter(**object_filters, id__in=file_ids)
                .order_by("id")
                .values_list("id", "folder_id", "r2_key")
            )
            expected_file_rows = tuple(
                sorted(
                    (inv_file.id, inv_file.folder_id, old_key)
                    for inv_file, old_key, _ in copy_plans
                )
            )
            if locked_file_rows != expected_file_rows:
                raise ValueError("inventory file tree changed during move")
            if target_folder_id and not InventoryFolder.objects.select_for_update().filter(
                **object_filters,
                id=target_folder_id,
            ).exists():
                raise ValueError("inventory target folder changed during move")
            if _folder_target_is_descendant(
                tenant=tenant,
                scope=scope,
                student_ps=student_ps,
                source_folder_id=source_folder.id,
                target_folder_id=target_folder_id,
            ):
                raise ValueError("inventory target became a descendant during move")
            if overwrite_folder:
                expected_overwrite_folder_ids = tuple(
                    sorted(folder.id for folder in overwrite_folders)
                )
                locked_overwrite_folder_ids = tuple(
                    InventoryFolder.objects.select_for_update()
                    .filter(
                        **object_filters,
                        id__in=expected_overwrite_folder_ids,
                    )
                    .order_by("id")
                    .values_list("id", flat=True)
                )
                if locked_overwrite_folder_ids != expected_overwrite_folder_ids:
                    raise ValueError("inventory overwrite folder changed during move")
                expected_overwrite_file_rows = tuple(
                    sorted(
                        (inv_file.id, inv_file.folder_id, inv_file.r2_key)
                        for inv_file in overwrite_files
                    )
                )
                locked_overwrite_file_rows = tuple(
                    InventoryFile.objects.select_for_update()
                    .filter(
                        **object_filters,
                        id__in=[row[0] for row in expected_overwrite_file_rows],
                    )
                    .order_by("id")
                    .values_list("id", "folder_id", "r2_key")
                )
                if locked_overwrite_file_rows != expected_overwrite_file_rows:
                    raise ValueError("inventory overwrite files changed during move")
            _raise_if_locked_files_are_protected(
                tenant=tenant,
                file_ids=file_ids,
                overwrite=False,
                folder=True,
                matchup=False,
            )
            if overwrite_folder:
                overwrite_file_ids = [
                    inventory_file.id for inventory_file in overwrite_files
                ]
                _raise_if_locked_files_are_protected(
                    tenant=tenant,
                    file_ids=overwrite_file_ids,
                    overwrite=True,
                    folder=True,
                    matchup=True,
                )
            for _, _, new_key in copy_plans:
                ensure_storage_inventory_key_attachable(
                    tenant_id=tenant.id,
                    key=new_key,
                )
            if overwrite_folder:
                overwrite_folder.delete()
            for inv_file, old_key, new_key in copy_plans:
                inv_file.r2_key = new_key
                inv_file.save(update_fields=["r2_key", "updated_at"])
            source_folder.parent = target_folder
            source_folder_fields = ["parent_id", "updated_at"]
            if source_folder_renamed:
                source_folder_fields.append("name")
            source_folder.save(update_fields=source_folder_fields)
    except _InventoryMoveRejected as exc:
        _cleanup_uncommitted_copies(
            tenant=tenant,
            copied_keys=copied_keys,
        )
        return exc.result
    except Exception as exc:
        cleanup_safe = _cleanup_uncommitted_copies(
            tenant=tenant,
            copied_keys=copied_keys,
        )
        is_conflict = isinstance(exc, ValueError)
        detail = (
            "폴더 이동 중 저장정보가 변경되었습니다. 새로고침 후 다시 시도해 주세요."
            if is_conflict
            else "폴더 이동 정보를 저장하지 못했습니다. 다시 시도해 주세요."
        )
        if not cleanup_safe:
            detail = "폴더 이동에 실패했고 임시 저장자료 정리 확인이 필요합니다."
        return {
            "ok": False,
            "code": (
                "inventory_move_conflict"
                if is_conflict
                else "inventory_move_commit_failed"
            ),
            "detail": detail,
            "status": 409 if is_conflict else 500,
        }

    cleanup_keys = [old_key for _, old_key, _ in copy_plans]
    cleanup_keys.extend(inv_file.r2_key for inv_file in overwrite_files)
    _cleanup_uncommitted_copies(
        tenant=tenant,
        copied_keys=list(dict.fromkeys(cleanup_keys)),
    )

    return {"ok": True}
