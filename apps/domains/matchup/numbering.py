"""Printed workbook numbers are independent of the unique document counter."""


def matches_printed_workbook_number(meta: object, ocr: object) -> bool:
    if not isinstance(meta, dict) or meta.get("number_source_reason") != "per_page_restart":
        return False
    cleanup = meta.get("public_cleanup")
    raw = meta.get("segment_number_raw")
    return (
        meta.get("number_source") == "counter_fallback"
        and type(raw) is int and raw > 0
        and type(ocr) is int and ocr == raw
        and not meta.get("manual")
        and not meta.get("manual_owner_pinned")
        and meta.get("confirmation_status") != "confirmed"
        and not (isinstance(cleanup, dict) and cleanup.get("status") == "approved")
    )
