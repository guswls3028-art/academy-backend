from pathlib import Path
from io import BytesIO
import re
import zipfile

import pytest
from openpyxl import Workbook

from academy.application.services.excel_parsing_service import (
    ExcelValidationError,
    parse_student_excel_file,
)


def _write_student_excel(path: Path, *, name: str, parent_phone: str = "01031217466") -> None:
    wb = Workbook()
    ws = wb.active
    ws.append(["이름", "학부모전화번호", "학생전화번호", "학교", "학년", "성별", "메모"])
    ws.append([name, parent_phone, "", "테스트고", 1, "M", "parser-regression"])
    wb.save(path)


def _replace_default_style(path, replacement):
    output = BytesIO()
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(output, "w") as target:
        for member in source.infolist():
            data = source.read(member)
            if member.filename == "xl/styles.xml":
                data, changes = re.subn(rb'<cellStyle [^>]*/>', replacement, data)
                assert changes == 1
            target.writestr(member, data)
    path.write_bytes(output.getvalue())


@pytest.mark.parametrize("style", [
    b'<cellStyle xfId="0" builtinId="0"/>',
    b'<x:cellStyle xmlns:x="http://schemas.openxmlformats.org/spreadsheetml/2006/main" builtinId="0" xfId="0"/>',
    b'<cellStyle name="Style 1" xfId="0"/><cellStyle xfId="0"/>',
])
def test_unnamed_styles_keep_selected_roster_values_and_original_upload(tmp_path, style):
    path = tmp_path / "roster.xlsx"
    wb = Workbook()
    wb.active.append(["이름", "학부모전화번호"])
    wb.active.append(["보관학생", "01022223333"])
    ws = wb.create_sheet("현재")
    ws.merge_cells("A1:D1")
    ws.append(["이름", "학부모전화번호", "학생전화번호", "학교"])
    ws.append(["신규학생", "010-1234-5678", "010-1234-5678", "테스트고(1)"])
    ws.append(["오류학생", "번호오류", "010-1234-9999", "테스트고(2)"])
    wb.save(path)

    def selected():
        errors = []
        rows, title = parse_student_excel_file(str(path), worksheet_name="현재", validation_errors_out=errors)
        assert [(r["_excel_row"], r["grade"], r["uses_identifier"]) for r in rows] == [(3, "1", True)]
        assert [e["row"] for e in errors] == [4]
        return rows, title, errors

    expected = selected()
    _replace_default_style(path, style)
    original = path.read_bytes()
    assert selected() == expected
    with pytest.raises(ExcelValidationError, match="시트가 여러 개"):
        parse_student_excel_file(str(path))
    assert path.read_bytes() == original


def test_style_recovery_still_rejects_merged_contacts_and_invalid_style_references(tmp_path):
    path = tmp_path / "invalid.xlsx"
    wb = Workbook()
    wb.active.append(["이름", "학부모전화번호"])
    wb.active.append(["학생", "01012345678"])
    wb.active.merge_cells("B2:B3")
    wb.save(path)
    _replace_default_style(path, b'<cellStyle xfId="0" builtinId="0"/>')
    with pytest.raises(ExcelValidationError, match="병합"):
        parse_student_excel_file(str(path))
    _replace_default_style(path, b'<cellStyle xfId="999" builtinId="0"/>')
    with pytest.raises(ExcelValidationError, match="열 수 없습니다"):
        parse_student_excel_file(str(path))


def test_school_level_follows_suffix_before_internal_characters(tmp_path):
    path = tmp_path / "school.xlsx"
    wb = Workbook()
    wb.active.append(["이름", "학부모전화번호", "학교"])
    for school in ("고양중학교", "중앙고등학교", "고산초", "고려중", "중앙고"):
        wb.active.append(["학생", "01099998888", school])
    wb.save(path)
    rows, _ = parse_student_excel_file(str(path))
    assert [row["school_type"] for row in rows] == ["MIDDLE", "HIGH", "ELEMENTARY", "MIDDLE", "HIGH"]


def test_parse_student_excel_allows_long_name_when_valid_phone_exists(tmp_path):
    path = tmp_path / "students.xlsx"
    name = "E2E-ALIM-0523115013학생"
    assert len(name) > 20
    _write_student_excel(path, name=name)

    rows, _lecture_title = parse_student_excel_file(str(path))

    assert len(rows) == 1
    assert rows[0]["name"] == name
    assert rows[0]["parent_phone"] == "01031217466"


@pytest.mark.parametrize("grade,gender,expected_grade,expected_gender", [
    ("1학년", "남자", "1", "M"), ("３ 학년", "여자", "3", "F"),
    (2, "female", "2", "F"), ("", "", "", None),
])
def test_exported_profile_values_can_be_imported(tmp_path, grade, gender, expected_grade, expected_gender):
    path = tmp_path / "exported.xlsx"
    wb = Workbook()
    wb.active.append(["이름", "학부모 전화", "학교", "학년", "성별"])
    wb.active.append(["재등록학생", "01070000001", "테스트중", grade, gender])
    wb.save(path)
    rows, _ = parse_student_excel_file(str(path))
    assert rows[0]["grade"] == expected_grade
    assert rows[0]["gender"] == expected_gender


@pytest.mark.parametrize("grade,gender", [
    ("1.5", "M"), ("4", "F"), ("0", "M"), ("학년", "M"), ("2", "Mystery"),
    pytest.param("9" * 5000, "M", id="oversized-grade-remains-row-error"),
])
def test_profile_errors_keep_excel_row_and_allow_corrected_retry(tmp_path, grade, gender):
    path = tmp_path / "profiles.xlsx"
    wb = Workbook()
    wb.active.append(["이름", "학부모전화번호", "학교", "학년", "성별"])
    wb.active.append(["정상학생", "01070000001", "테스트중", "2학년", "여자"])
    wb.active.append(["수정학생", "01070000002", "테스트중", grade, gender])
    wb.save(path)
    errors = []
    rows, _ = parse_student_excel_file(str(path), validation_errors_out=errors)
    assert [row["name"] for row in rows] == ["정상학생"]
    assert [error["row"] for error in errors] == [3]
    matching_rows, _ = parse_student_excel_file(str(path), validate_profile=False)
    assert [row["name"] for row in matching_rows] == ["정상학생", "수정학생"]
    wb.active.cell(3, 4, "3학년")
    wb.active.cell(3, 5, "남자")
    wb.save(path)
    rows, _ = parse_student_excel_file(str(path))
    assert len(rows) == 2
    assert (rows[1]["grade"], rows[1]["gender"]) == ("3", "M")


def test_parse_student_excel_remains_strict_without_partial_error_collector(tmp_path):
    path = tmp_path / "invalid-students.xlsx"
    _write_student_excel(path, name="오류학생", parent_phone="번호오류")

    with pytest.raises(ExcelValidationError) as exc_info:
        parse_student_excel_file(str(path))

    assert exc_info.value.errors[0]["row"] == 2


def test_parse_student_excel_keeps_student_and_guardian_contacts_separate(tmp_path):
    path = tmp_path / "contact-columns.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["학생 성명", "학생 연락처", "보호자 휴대전화"])
    ws.append(["연락처학생", "01012345678", "01087654321"])
    wb.save(path)

    rows, _lecture_title = parse_student_excel_file(str(path))

    assert len(rows) == 1
    assert rows[0]["phone"] == "01012345678"
    assert rows[0]["parent_phone"] == "01087654321"


def test_parse_student_excel_treats_matching_contacts_as_parent_only(tmp_path):
    path = tmp_path / "shared-contact.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["학생 성명", "학생 연락처", "보호자 휴대전화"])
    ws.append(["무휴대폰학생", "010-8765-4321", "010-8765-4321"])
    wb.save(path)

    rows, _lecture_title = parse_student_excel_file(str(path))

    assert len(rows) == 1
    assert rows[0]["phone"] is None
    assert rows[0]["studentPhone"] is None
    assert rows[0]["parent_phone"] == "01087654321"
    assert rows[0]["uses_identifier"] is True


def test_parse_student_excel_selects_data_sheet_behind_cover_sheet(tmp_path):
    path = tmp_path / "cover-and-roster.xlsx"
    wb = Workbook()
    cover = wb.active
    cover.title = "안내"
    cover.append(["학생 등록 안내"])
    cover.append(["작성 후 명단 시트를 업로드하세요."])
    roster = wb.create_sheet("학생 명단")
    roster.append(["Student Name", "Guardian Phone", "School / Grade"])
    roster.append(["멀티시트학생", "010-7777-8888", "테스트고(2)"])
    wb.save(path)

    rows, _lecture_title = parse_student_excel_file(str(path))

    assert len(rows) == 1
    assert rows[0]["name"] == "멀티시트학생"
    assert rows[0]["parent_phone"] == "01077778888"
    assert rows[0]["school"] == "테스트고"
    assert rows[0]["grade"] == "2"


def test_parse_student_excel_accepts_one_row_with_unambiguous_phone_data(tmp_path):
    path = tmp_path / "single-row-custom-headers.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["수강생", "비상번호"])
    ws.append(["단일학생", "010-9999-0000"])
    wb.save(path)

    rows, _lecture_title = parse_student_excel_file(str(path))

    assert len(rows) == 1
    assert rows[0]["name"] == "단일학생"
    assert rows[0]["parent_phone"] == "01099990000"


def test_parse_student_excel_fails_closed_for_student_only_contact(tmp_path):
    path = tmp_path / "student-contact-only.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["이름", "학생 연락처"])
    ws.append(["보호자없음", "01011112222"])
    wb.save(path)

    with pytest.raises(ExcelValidationError, match="학부모 전화번호"):
        parse_student_excel_file(str(path))


def test_parse_student_excel_fails_closed_for_ambiguous_roster_sheets(tmp_path):
    path = tmp_path / "ambiguous-rosters.xlsx"
    wb = Workbook()
    cover = wb.active
    cover.title = "안내"
    cover.append(["학생 등록 안내"])
    for title, phone in (("중2 명단", "010-1111-2222"), ("중3 명단", "010-3333-4444")):
        roster = wb.create_sheet(title)
        roster.append(["학생명", "보호자 연락처"])
        roster.append([f"{title}학생", phone])
    wb.save(path)

    with pytest.raises(ExcelValidationError, match="시트가 여러 개"):
        parse_student_excel_file(str(path))


def test_numeric_contacts_and_explicit_school_type_survive_real_workbook(tmp_path):
    path = tmp_path / "numeric-contacts.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["이름", "학부모전화번호", "학생전화번호", "학교유형", "학교", "학년"])
    ws.append(["초등학생", 1077778888, 1099990000, "ELEMENTARY", "", 6])
    wb.save(path)

    rows, _ = parse_student_excel_file(str(path))

    assert rows[0]["parent_phone"] == "01077778888"
    assert rows[0]["phone"] == "01099990000"
    assert rows[0]["school_type"] == "ELEMENTARY"
    assert rows[0]["school"] == ""
    assert rows[0]["grade"] == "6"


@pytest.mark.parametrize("bad_phone", [0, False, "0101234567", "오타", "abc01012345678", "010123456789", "0101234567.8"])
def test_malformed_student_contact_is_reported_without_creating_phone_less_row(tmp_path, bad_phone):
    path = tmp_path / "mixed-contacts.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["이름", "학부모전화번호", "학생전화번호"])
    ws.append(["오류학생", "01077778888", bad_phone])
    ws.append(["정상학생", "01077778888", ""])
    wb.save(path)
    errors = []

    rows, _ = parse_student_excel_file(str(path), validation_errors_out=errors)

    assert [(row["name"], row["_excel_row"]) for row in rows] == [("정상학생", 3)]
    assert rows[0]["phone"] is None
    assert len(errors) == 1
    assert errors[0]["row"] == 2
    assert "학생 전화번호" in errors[0]["reason"]
    with pytest.raises(ExcelValidationError):
        parse_student_excel_file(str(path))


def test_explicit_invalid_school_type_is_not_silently_changed_to_high(tmp_path):
    path = tmp_path / "invalid-school-type.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["이름", "학부모전화번호", "학교유형", "학교"])
    ws.append(["오류학생", "01077778888", "MIDDLE-TYPO", ""])
    wb.save(path)
    errors = []

    rows, _ = parse_student_excel_file(str(path), validation_errors_out=errors)

    assert rows == []
    assert errors[0]["row"] == 2
    assert "학교유형" in errors[0]["reason"]


@pytest.mark.parametrize("headers", [
    ["Guardian Name", "Student Name", "Student Mobile", "Guardian Phone"],
    ["학부모성명", "학생명", "학생 연락처", "보호자 연락처"],
])
def test_guardian_name_header_does_not_replace_student_name(tmp_path, headers):
    path = tmp_path / "guardian-and-student.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(headers)
    ws.append(["보호자이름", "학생이름", "01011112222", "01033334444"])
    wb.save(path)

    rows, _ = parse_student_excel_file(str(path))

    assert rows[0]["name"] == "학생이름"
    assert rows[0]["phone"] == "01011112222"
    assert rows[0]["parent_phone"] == "01033334444"


def test_guardian_name_is_not_inferred_as_missing_student_name(tmp_path):
    path = tmp_path / "missing-student-name.xlsx"
    wb = Workbook()
    wb.active.append(["Guardian Name", "Guardian Phone"])
    wb.active.append(["보호자", "01033334444"])
    wb.save(path)

    with pytest.raises(ExcelValidationError, match="학생 이름"):
        parse_student_excel_file(str(path))


def test_selected_roster_overrides_active_tab_and_preserves_worksheet_row_numbers(tmp_path):
    path = tmp_path / "selected-roster.xlsx"
    wb = Workbook()
    wb.active.title = "안내"
    wb.active.append(["표지"])
    for title in ("이전 명단", "등록할 명단"):
        ws = wb.create_sheet(title)
        ws.append([])
        ws.append(["성명", "보호자 연락처", "학생 연락처"])
        ws.append([title, "01033334444", "01011112222"])
    wb.active = 1
    wb.save(path)

    with pytest.raises(ExcelValidationError, match="시트가 여러 개"):
        parse_student_excel_file(str(path))
    rows, _ = parse_student_excel_file(str(path), worksheet_name="등록할 명단")

    assert [(row["name"], row["_excel_row"]) for row in rows] == [("등록할 명단", 3)]


@pytest.mark.parametrize("state", ["hidden", "veryHidden", "visible"])
def test_student_first_never_prefers_old_roster_with_more_columns(tmp_path, state):
    path = tmp_path / "old-sheet.xlsx"
    wb = Workbook()
    wb.active.title = "현재"
    wb.active.append(["이름", "학생전화번호"])
    wb.active.append(["현재학생", "01011112222"])
    old = wb.create_sheet("과거")
    old.sheet_state = state
    old.append(["이름", "학생전화번호", "학부모전화번호"])
    old.append(["과거학생", "01033334444", "01055556666"])
    wb.save(path)
    if state == "visible":
        with pytest.raises(ExcelValidationError, match="시트가 여러 개"):
            parse_student_excel_file(str(path), student_first=True)
    else:
        rows, _ = parse_student_excel_file(str(path), student_first=True)
        assert [row["name"] for row in rows] == ["현재학생"]
        with pytest.raises(ExcelValidationError, match="숨김"):
            parse_student_excel_file(str(path), student_first=True, worksheet_name="과거")
    with pytest.raises(ExcelValidationError, match="선택한"):
        parse_student_excel_file(str(path), student_first=True, worksheet_name="없는 명단")
    rows, _ = parse_student_excel_file(str(path), student_first=True, worksheet_name="현재")
    assert [row["name"] for row in rows] == ["현재학생"]


@pytest.mark.parametrize("student_first", [True, False])
@pytest.mark.parametrize("address", ["B3:B4", "C3:C4", "B3:C3"])
def test_merged_contact_stops_before_partial_import_until_corrected(tmp_path, student_first, address):
    path = tmp_path / "merged-phones.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["작성 안내"])
    ws.merge_cells("A1:C1")
    ws.append(["이름", "학생전화번호", "학부모전화번호"])
    ws.append(["첫째", "01011112222", "01055556666"])
    ws.append(["둘째", "01033334444", "01055556666"])
    wb.save(path)
    rows, _ = parse_student_excel_file(str(path), student_first=student_first)
    assert [row["parent_phone"] for row in rows] == ["01055556666"] * 2
    ws.merge_cells(address)
    wb.save(path)
    errors = []
    with pytest.raises(ExcelValidationError, match=f"{address}.*병합"):
        parse_student_excel_file(str(path), student_first=student_first, validation_errors_out=errors)
    assert not errors


@pytest.mark.parametrize("dimension", [b'<dimension ref="A1:A1"/>', b'<dimension ref="A1:XFD1048576"/>', b''])
def test_stale_or_missing_dimensions_do_not_hide_students_or_allocate_empty_grid(tmp_path, dimension):
    path = tmp_path / "dimensions.xlsx"
    _write_student_excel(path, name="관계학생", parent_phone="010-0000-0000(부)")
    buffer = BytesIO()
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(buffer, "w") as target:
        for member in source.infolist():
            data = source.read(member)
            if member.filename == "xl/worksheets/sheet1.xml":
                data = re.sub(rb'<dimension[^>]*/>', dimension, data)
            target.writestr(member, data)
    path.write_bytes(buffer.getvalue())
    rows, _ = parse_student_excel_file(str(path))
    assert [(row["_excel_row"], row["parent_phone"]) for row in rows] == [(2, "01000000000")]


@pytest.mark.parametrize("row,column", [(10_001, 1), (20_000, 1), (2, 257)])
def test_actual_rows_and_columns_over_limit_fail_without_partial_import(tmp_path, row, column):
    path = tmp_path / "too-large.xlsx"
    wb = Workbook()
    wb.active.append(["이름", "학부모전화번호"])
    wb.active.append(["정상학생", "01077778888"])
    wb.active.cell(row, column, "범위초과")
    wb.save(path)
    errors = []
    with pytest.raises(ExcelValidationError, match="이하"):
        parse_student_excel_file(str(path), validation_errors_out=errors)
    assert errors == []


def test_nonselected_sheets_are_only_sampled(tmp_path, monkeypatch):
    from academy.application.services import excel_parsing_service as parser

    path = tmp_path / "many-sheets.xlsx"
    wb = Workbook()
    for index in range(4):
        sheet = wb.active if index == 0 else wb.create_sheet()
        sheet.append(["이름", "학부모전화번호"])
        for number in range(200):
            sheet.append([f"학생{index}-{number}", "01077778888"])
    wb.save(path)
    visits = []
    original = parser._read_worksheet_rows

    def observe(sheet, *, sample=False):
        rows = original(sheet, sample=sample)
        visits.append((sample, len(rows)))
        return rows

    monkeypatch.setattr(parser, "_read_worksheet_rows", observe)
    with pytest.raises(ExcelValidationError, match="시트가 여러 개"):
        parse_student_excel_file(str(path))
    assert visits == [(True, 100)] * 4
    visits.clear()
    rows, _ = parse_student_excel_file(str(path), worksheet_name=wb.active.title)
    assert len(rows) == 200
    assert visits == [(False, 201)]


def test_international_student_with_invalid_contact_is_reported_not_dropped(tmp_path):
    path = tmp_path / "international.xlsx"
    _write_student_excel(path, name="Alex Kim", parent_phone="01012345678 or 01087654321")
    errors = []
    assert parse_student_excel_file(str(path), validation_errors_out=errors)[0] == []
    assert [(error["row"], error["name"]) for error in errors] == [(2, "Alex Kim")]
