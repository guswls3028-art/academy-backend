"""Check the real API, AI consumer, owner readback, committed results and queue acknowledgments."""
import io

from PIL import Image, ImageDraw

from apps.core.services.development_qa_queue_ack import require_acks
from apps.domains.ai.models import AIJobModel


def verify_teacher_drafts(http, tenant, seal, lesson):
    from apps.core.services.wrong_note_development_scenario import api, poll, require

    require(tenant.code.startswith("qa-ymath-realuse-wn-") and seal.target_tenant_id == tenant.pk,
            "Expected a sealed disposable teacher scenario")
    path = "tools/teacher-drafts/jobs/"
    ids = []
    for task, inputs in (
        ("assistant", {"instruction": "내일 클리닉 예약자를 표로 정리해 줘"}),
        ("feedback", {"assessment": "1번 어법 오답, 2번 독해 정답"}),
        ("reply", {"question": "What is the past tense of go?"}),
        ("clinic", {"instruction": "내일 16:00 201호 60분 정원 8명"}),
        ("grading", {"rubric": "Deduct 0.5 for spelling", "answer_key": "I went home.", "max_score": 2}),
    ):
        if task == "feedback":
            inputs.update(problem_number="1", problem_photo_confirmed="true",
                          reference="1번은 yesterday를 확인합니다.", reference_confirmed="true")
        files = None
        if task in ("grading", "feedback"):
            image = Image.new("RGB", (500, 160), "white")
            sample = "I goed home." if task == "grading" else "Yesterday I ___ home."
            ImageDraw.Draw(image).text((30, 50), sample, fill="black")
            buf = io.BytesIO()
            image.save(buf, "PNG")
            files = {"image": ("sample.png", buf.getvalue(), "image/png")}
        ticket = api(http, "POST", path, expected=202, files=files,
                     data={**inputs, "privacy_confirmed": "true", "task": task})
        job_id = ticket["job_id"]
        status = f"{path}{job_id}/"
        result = poll(lambda url=status: api(http, "GET", url), lambda r: r["status"] == "DONE",
                      lambda r: r["status"] == "FAILED", f"Teacher draft {task}", 120)["result"]
        require(result["task"] == task and result["text"] and result["review_status"] == "teacher_review_required"
                and result == api(http, "GET", status)["result"], "Teacher draft did not persist")
        if task == "grading":
            require(result["score"] == 1.5 and result["transcript"] == "I goed home.", "Blind transcription mismatch")
        if task == "feedback":
            require(result.get("transcript") == "Yesterday I ___ home.", "Reviewed problem is missing")
        if task == "assistant":
            require(result["intent"] == "clinic_roster" and result["date"], "Assistant route mismatch")
        if task == "clinic":
            require(result["location"] == "201호" and result["capacity"] == 8, "Clinic plan mismatch")
        ids.append(job_id)
    rows = list(AIJobModel.objects.filter(job_id__in=ids, job_type="teacher_draft", tenant_id=str(tenant.pk)))
    require(len(rows) == 5 and all(row.status == "DONE" and "draft_input_key" not in row.payload for row in rows),
            "Teacher draft inputs not scrubbed")
    require_acks(seal, rows)
    # Only the consenting staff session can confirm, and retrying the same token
    # must keep a single lesson-scoped, reloadable post.
    root = "teacher-app/assistant/notices/"
    data = {"lecture_id": lesson.lecture_id, "session_id": lesson.pk,
            "title": "합성 차시 준비물", "content": "필기도구와 복습 노트를 준비하세요."}
    preview = api(http, "POST", root + "preview/", json=data)
    require(all(preview[key] == value for key, value in data.items()), "Notice preview changed")
    token = {"token": preview["token"]}
    first = api(http, "POST", root + "confirm/", json=token)
    repeated = api(http, "POST", root + "confirm/", json=token)
    require(first["replayed"] is False and repeated == {**first, "replayed": True}, "Notice replay mismatch")
    saved = api(http, "GET", f"community/posts/{first['post_id']}/")
    require(saved["title"] == data["title"] and saved["post_type"] == "notice", "Notice not readable")
    return ids
