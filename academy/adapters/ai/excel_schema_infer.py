# PATH: apps/worker/ai_worker/ai/excel_schema_infer.py
# AI 2차 판정: parent_phone 컬럼 식별 (rule conf 0.6~0.9 시 호출)

from __future__ import annotations

from academy.adapters.ai.provider_timing import timed_call
from academy.adapters.ai.openai_output import completed_chat_text, reasoning_options
from academy.adapters.ai.openai_credentials import resolve_openai_api_key

import json
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)


def infer_parent_phone_column(
    candidates: list[dict[str, Any]],
) -> tuple[int | None, float]:
    """
    AI로 parent_phone 컬럼 판정.
    candidates: [{"col_index": int, "header": str, "samples": list[str], "rule_score": float}]
    Returns: (parent_phone_col_index | None, confidence)
    """
    try:
        from openai import OpenAI
    except ImportError:
        raise RuntimeError("openai not installed")

    api_key = resolve_openai_api_key()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY not set")

    # Quota 가드: 엑셀 컬럼 추론도 OpenAI 호출이므로 카운트.
    from apps.domains.ai.services.quota import consume_ai_quota
    consume_ai_quota(kind="schema_infer")

    from apps.shared.utils.pii import mask_sample_for_llm

    masked = []
    for c in candidates:
        # 전화번호/이름 등 PII가 raw로 OpenAI에 전송되지 않도록 마스킹.
        # AI는 형태(010-****-XXXX 같은 패턴)만으로도 컬럼 분류 가능.
        samples = [mask_sample_for_llm(s) for s in c.get("samples", [])[:5]]
        masked.append({
            "col_index": c["col_index"],
            "header": c["header"],
            "samples": samples,
        })

    prompt = f"""You are classifying which column is the PARENT phone number in a Korean academy spreadsheet.

Rules:
- Parent phone is mandatory for student registration.
- Header with parent/guardian/학부모/부모/보호자 → strong signal for parent_phone.
- Header with student/학생 → usually student_phone, not parent.
- Korean mobile numbers start with 010 (10-11 digits).
- You MUST return exactly ONE parent_phone_col_index from the given columns. Null is not allowed when candidates exist.
- Pick the column most likely to be parent/guardian contact.

Columns (samples are masked for privacy):
{json.dumps(masked, ensure_ascii=False)}

Return ONLY valid JSON:
{{"parent_phone_col_index": <int>, "confidence": <0.0 to 1.0>}}
(parent_phone_col_index must be one of the col_index values above)"""

    client = OpenAI(api_key=api_key, timeout=60.0, max_retries=2)
    model = os.getenv("EXCEL_SCHEMA_INFER_MODEL") or "gpt-6-luna"
    response = timed_call(
        "openai.excel", client.chat.completions.create,
        model=model,
        messages=[{"role": "user", "content": prompt}],
        max_completion_tokens=2048, store=False,
        response_format={"type": "json_object"},
        **reasoning_options(model, chat=True),
    )
    content = completed_chat_text(response)
    try:
        data = json.loads(content)
    except json.JSONDecodeError as e:
        logger.warning("excel_schema_infer: invalid JSON %s", e)
        return None, 0.0

    col = data.get("parent_phone_col_index")
    conf = float(data.get("confidence", 0))
    if col is not None and isinstance(col, int):
        return col, conf
    return None, conf
