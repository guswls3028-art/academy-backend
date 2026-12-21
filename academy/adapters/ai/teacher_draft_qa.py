"""Bound the remote-model effect at the adapter in the disposable development environment."""
import json
import os
import re
from datetime import date, timedelta


def isolated_response(task, data, image):
    from apps.core.tenant.context import get_current_tenant

    tenant = get_current_tenant()
    if (os.environ.get("ACADEMY_RUNTIME_ENV") != "development"
            or os.environ.get("DB_NAME") != "academy_api_development"
            or os.environ.get("DB_USER") != "academy_api_development_app"
            or not tenant or not re.fullmatch(r"qa-ymath-realuse-(?:fe|wn)-\d+-\d+-[a-f0-9]{12}", tenant.code)):
        raise PermissionError
    source = json.loads(data)
    if task == "transcription" and image and image.startswith(b"\xff\xd8") and source == {}:
        return json.dumps({"readable": True, "transcript": "I goed home.", "confidence": "high"})
    if task == "grading" and source.get("transcript") == "I goed home." and source.get("rubric"):
        return json.dumps({"score": 1.5, "confidence": "high", "gradable": True, "text": "과거형을 다시 확인해 주세요."})
    if task == "feedback" and source.get("assessment"):
        return json.dumps({"text": "오답 문항을 다시 읽고 근거를 표시해 주세요."})
    if task == "reply" and source.get("question"):
        return json.dumps({"text": "QA 관리자 화면에서 저장한 학습 답변입니다."})
    if task == "clinic" and source.get("instruction"):
        return json.dumps({"date": (date.fromisoformat(source["today"]) + timedelta(days=1)).isoformat(),
                           "start_time": "16:00", "duration_minutes": 60, "location": "201호", "capacity": 8})
    raise ValueError
