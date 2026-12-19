# Teacher operations assistant (beta)

The teacher mobile app accepts one to five images plus a current natural-language request. Images are data, never system instructions. OCR runs in the API container with local Tesseract (`kor+eng`); original bytes and OCR text are not persisted or audited.

## Reading a student card

Analyze treats the heading before the first phone number as a proposed name.
It can join spaces between syllables in a short Korean name, including after
a name label or before a slash and lecture hint. Labels by themselves and two
separate multi-syllable words do not supply a name.

When a small image (longest side up to 1,024 pixels) yields only a short Latin
heading above one or two phone numbers, the API may read it once more at 1.5×.
This uses up to three seconds of the original 20-second OCR budget. It accepts
only a single two-to-four-syllable Korean heading with matching phone numbers,
order and roles. Only the proposed name changes. The original actions, contact
warnings and lecture details remain in force. The teacher sees a reminder to
compare the recovered name with the photo. A timeout, ambiguity or disagreement
on the second read leaves the name blank for manual correction in preview.
Without a phone number on the first read, the teacher must upload a clearer crop.

## Safety contract

- Tenant is fixed by the authenticated staff session and every lookup is tenant-scoped.
- Existing students are resolved before creation with exact name plus normalized student or parent phone; school is conflict evidence. Name-only, phone conflict, or multiple candidates blocks. A missing phone is repaired through `update_student_profile(..., identity_field="ps_number")`, without a duplicate account or credential reset.
- A new student account or genuinely missing Parent/User requires a staff-entered initial password of at least four characters in the review receipt. The confirm API never derives a password from either phone number. Existing account passwords are never overwritten by that field.
- A new student may omit the student phone. The canonical account service then issues a dedicated login ID, and the confirm receipt returns that exact saved ID for staff readback.
- Lecture candidates are limited to the active date range. An exact regular session is required.
- Video-class requests ensure Enrollment, SessionEnrollment, and exact `Attendance=ONLINE`. Completion requires the access resolver to return `PROCTORED_CLASS`; roster rows alone are not success and no `FREE_REVIEW` override is created.
- Wrong-enrollment correction is explicit and removes only a locked enrollment whose attendances are pristine `UNSET` rows and which has no learning, payment, or user-authored dependency.
- Analyze returns a signed 30-minute proposal and its random nonce as `execution_id`. This lets the originating teacher look up a lost confirmation response without storing the proposal or resending credentials. It creates no receipt and confers no access. An immediate lookup may return 404 until confirmation commits. Confirm re-locks exact targets, rejects drift before mutation, and uses the proposal nonce as the idempotency receipt.
- Confirm takes the tenant reference gate, locks the union of existing student and parent accounts in User ID order, then locks Student IDs before enrollment targets. This matches profile, restore and deletion ordering. Parent relinking and new/restored rows must use that same account set; changed identities fail before mutation and require a fresh proposal. Account locks remain inside the existing atomic confirmation, so failure preserves the original graph and credentials.
- Account creation/linking, enrollment, attendance, notice enqueue, provider receipt, and real playback verification remain separate result states.
- A Parent/User repaired for an existing student receives only the parent credential notice in the same atomic confirm operation; delivery failure rolls back the repair. A newly created student still stages the normal student/parent notices until the first active enrollment.
- Initial notices use only approved `registration_approved_student` and `registration_approved_parent` Alimtalk templates. Missing templates block; there is no SMS/LMS fallback. Provider acceptance requires successful `NotificationLog` rows in `alimtalk` mode with provider IDs and no failure, and does not prove Kakao read.

## Confirmation and recovery

`POST /teacher-app/ops-assistant/confirm/` locks the signed proposal's receipt.
The receipt, student and enrollment changes, attendance, transactional notices and
success audit are committed together. A handled exception rolls back the changes
to a savepoint before recording failure. An interrupted transaction rolls back
the claim as well, so the same valid proposal can be retried. A retry after a
successful commit returns the original result, including when the response was lost.
A legacy processing receipt still returns 202. Its effects are unknown until the
original request finishes, so a client must never automatically start a second
execution. Existing receipts and student data require no migration.

The original staff member can read `GET /teacher-app/ops-assistant/executions/{id}/`
within the same tenant. Processing, failed and successful responses all include
the execution ID. Empty processing rows are not a successful student operation.
[Teacher tools](https://github.com/guswls3028-art/academy-frontend/blob/main/docs/TEACHER-TOOLS.md)
describes status recovery after interruption and the limits of delivery evidence.

### Corrected rows and delivery evidence

After editing an analyzed row, the teacher posts the signed token and selected
rows to `/teacher-app/ops-assistant/preview/` without credentials. The response
rechecks matches, password requirements, lecture, video, removal impact and
blocking issues using the same signed actions and execution ID as confirmation.
Preview neither reserves an execution nor renews its lifetime. Review the returned
targets before confirming. Stale data requires a fresh analysis. Existing clients
can still confirm the original proposal subject to the same server checks.

New account and repaired-parent notices use a distinct deterministic origin
per execution and row. Status counts successful recipient types once. Before the
first enrollment, no outbox or log means still waiting for enrollment. Historical
rows sharing an origin show unverified evidence, without sending again or changing
past records. An unrequested enrollment is separate from an already active one.
The focused suite checks review isolation, no preview writes, replay and readback.

## Audit and verification

`OpsAuditLog` stores only execution/scoped database IDs, action flags, row counts, and image hash prefixes. Never store raw phone numbers, passwords, JWTs, playback tokens, signed URLs, provider payloads, OCR text, or image bytes.

Focused tests in `apps/domains/teacher_app/tests/test_ops_assistant.py` cover name spacing, OCR retry limits, conflicting contacts, manual review, rollback after student updates, replay, target drift and tenant isolation. Release verification uses a disposable QA tenant for login -> video home -> exact lecture/session -> playback -> CDN GET, ends only the canary proctored session, and confirms zero residue.
