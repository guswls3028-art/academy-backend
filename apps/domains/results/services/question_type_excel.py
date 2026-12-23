"""Small, single-sheet text imports. No student data, formula evaluation or persistent uploads."""

import hashlib
import re
from io import BytesIO
from xml.etree import ElementTree
from zipfile import ZipFile

from django.db import transaction
from rest_framework.exceptions import ValidationError

from apps.domains.results.models import QuestionTypeDefinition
from apps.domains.results.services.question_types import (
    catalog, check_version, lock_catalog, normalize_type, version_for,
)
from apps.shared.utils.excel_workbook import validate_xlsx_archive


HEADERS = ("과목", "단원", "유형")
LIMIT = 500


def template():
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = "문항 유형"
    sheet.append(HEADERS)
    sheet.freeze_panes = "A2"
    for column in "ABC":
        sheet.column_dimensions[column].width = 28
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def _check_package(stream):
    # Check actual cell references, including sparse cells outside a forged sheet dimension.
    validate_xlsx_archive(stream, max_uncompressed_bytes=8 * 1024 * 1024)
    with ZipFile(stream) as archive:
        sheets = []
        for filename in archive.namelist():
            lower = filename.lower()
            if lower.endswith(".bin") or lower.startswith(("xl/externallinks/", "xl/embeddings/")):
                raise ValueError
            if lower.endswith(".rels"):
                for link in ElementTree.fromstring(archive.read(filename)):
                    if link.get("TargetMode", "").lower() == "external":
                        raise ValueError
            if re.fullmatch(r"xl/worksheets/[^/]+\.xml", lower):
                sheets.append(filename)
        if len(sheets) != 1 or b"macroenabled" in archive.read("[Content_Types].xml").lower():
            raise ValueError
        seen = set()
        last_row = 0
        with archive.open(sheets[0]) as xml:
            for event, node in ElementTree.iterparse(xml, events=("start", "end")):
                if event == "end":
                    node.clear()
                    continue
                kind = node.tag.rsplit("}", 1)[-1]
                if kind == "row":
                    index = int(node.get("r", "0"))
                    if not last_row < index <= LIMIT + 1 or node.get("hidden") in ("1", "true"):
                        raise ValueError
                    last_row = index
                if kind == "c":
                    address = node.get("r", "")
                    if address in seen or not re.fullmatch(rf"[ABC]{last_row}", address):
                        raise ValueError
                    seen.add(address)
                if kind in {"f", "mergeCell"}:
                    raise ValueError


def _read_rows(stream):
    from openpyxl import load_workbook

    _check_package(stream)
    stream.seek(0)
    book = load_workbook(stream, read_only=True, data_only=False, keep_links=False)
    try:
        if len(book.sheetnames) != 1 or len(book.worksheets) != 1 or book.active.sheet_state != "visible":
            raise ValueError
        sheet = book.active
        sheet.reset_dimensions()
        rows = sheet.iter_rows(max_col=3, max_row=LIMIT + 1)
        header = tuple(str(cell.value or "").strip() for cell in next(rows))
        if header not in (HEADERS, (*HEADERS[1:], "")):
            raise ValidationError("첫 행에 과목·단원·유형 또는 단원·유형을 순서대로 입력해 주세요.")
        result = []
        for number, cells in enumerate(rows, 2):
            if all(cell.value is None for cell in cells):
                continue
            if any(cell.data_type == "f" for cell in cells):
                raise ValueError
            values = [cell.value if cell.value is not None else "" for cell in cells]
            if header != HEADERS:
                if values[-1] != "":
                    raise ValueError
                values = ["", *values[:2]]
            result.append((number, values))
        return result
    finally:
        book.close()


def read_upload(upload):
    if not upload.name.lower().endswith(".xlsx") or not 0 < upload.size <= 2 * 1024 * 1024:
        raise ValidationError("2MB 이하의 .xlsx 파일을 선택해 주세요.")
    content = upload.read()
    try:
        rows = _read_rows(BytesIO(content))
    except ValidationError:
        raise
    except Exception as exc:
        # Parser-specific errors may contain cell contents or internal filenames.
        raise ValidationError("양식과 동일한 시트 하나에 수식 없이 500행 이내로 입력해 주세요.") from exc
    if not rows:
        raise ValidationError("등록할 문항 유형을 입력해 주세요.")
    return hashlib.sha256(content).hexdigest(), rows


def preview(tenant, upload):
    digest, rows = upload
    definitions = list(QuestionTypeDefinition.objects.filter(tenant=tenant).order_by("id").values_list(
        "id", "identity_key", "updated_at",
    ))
    existing = {key for _, key, _ in definitions}
    seen = set()
    report, additions = [], []
    for number, values in rows:
        try:
            fields = normalize_type(*values)
        except ValueError as exc:
            row = {key: str(value)[:100] for key, value in zip(("subject", "unit", "name"), values)}
            status, reason = "invalid", str(exc)
        else:
            row = {key: fields[key] for key in ("subject", "unit", "name")}
            key = fields["identity_key"]
            if key in seen:
                status, reason = "duplicate", "파일 내 중복"
            elif key in existing:
                status, reason = "existing", "이미 등록됨"
            else:
                status, reason = "new", ""
                additions.append(QuestionTypeDefinition(tenant=tenant, **fields))
            seen.add(key)
        report.append({**row, "row": number, "status": status, "reason": reason})
    return {
        "version": version_for("preview", tenant.pk, digest, definitions),
        "rows": report,
        "can_apply": bool(additions) and all(row["status"] != "invalid" for row in report),
    }, additions


@transaction.atomic
def apply_upload(tenant, upload, expected_version):
    lock_catalog(tenant)
    plan, additions = preview(tenant, upload)
    check_version(plan["version"], expected_version)
    if not plan["can_apply"]:
        raise ValidationError("입력 오류와 새 유형이 있는지 확인해 주세요.")
    QuestionTypeDefinition.objects.bulk_create(additions)
    return catalog(tenant)
