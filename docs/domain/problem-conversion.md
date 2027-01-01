# Persistent exam conversion

## Scope and ownership

The staff-only conversion workspace replaces the primary Problem Studio screen.
Old APIs/jobs, personal fonts/styles and browser drafts remain on the legacy route.
Frontend owner: [PROBLEM-CONVERSION.md](https://github.com/guswls3028-art/academy-frontend/blob/main/docs/PROBLEM-CONVERSION.md).
Legacy owner: [problem-studio.md](problem-studio.md).

`ProblemStudioConversion` stores tenant, teacher, source archive, options, page
transcription checkpoints, questions, review decisions, AI proposals and versioned
HWPX artifacts. Missing tenant, foreign teacher and foreign tenant fail closed.
The additive migration does not modify existing user data.

## API and processing

- `GET|POST /api/v1/tools/problem-studio/conversions/`: history/upload.
- `GET|PATCH .../conversions/<uuid>/`: snapshot, version-checked edits, review,
  proposal application/discard.
- `POST .../conversions/<uuid>/actions/`: resume, rebuild, correct, reanalyze, redraw.

Creation requires explicit external-AI consent and bounded PDF/PNG/JPEG/WebP
uploads. Sources remain under the exact tenant/conversion R2 prefix for resume.
They are persistent user documents, unlike legacy temporary archives. No automatic
error-report uploads to external support are added.
The source archive participates in the shared storage-reference registry, so an
unrelated cleanup cannot remove a still-referenced original. Disposable development
tenant cleanup removes the exact conversion prefix after worker writes have ended.

The existing AI CPU `problem_studio_transcription` job carries scoped conversion
identity and a committed operation nonce. Version/nonce checks fence superseded
workers. Dispatch occurs after commit; rejection leaves a retryable failed row.
A pending row with no job ID remains active for five minutes so live dispatch is
not reclaimed. After that bounded interval, reads expose retryable failure without
writing, and explicit resume rotates the nonce and dispatches from the saved source.
A late worker from the abandoned nonce is fenced. Terminal job failure is reflected
on read without a database write; an explicit resume/edit persists recovery from
worker crashes.

Extraction reuses the source renderer/structural analyzer. Successful image
transcriptions are checkpointed by SHA-256. After question extraction, retry reuses
saved questions and completed per-question analysis. Missing OCR coverage or
structural truncation fails rather than presenting partial output as complete.

Initial OpenAI answer and explanation review without redraw runs up to two
independent requests at a time. Each keeps its original page resolution, prompt,
model, reasoning settings, token limit and quota charge. Only the most recent
verified page is reused within the same job. The worker owns quota checks and
version-fenced saves. A successful sibling is checkpointed even if the other
request fails. Further pairs wait for both outcomes and resume skips completed
or manually corrected questions. Redraw and single-question actions remain serial.

Unreadable/no-question sources retain the original and show safe guidance to start
a new conversion with a clearer/smaller source. Provider/internal failures expose
only the generic resume guidance, never raw provider diagnostics.
Questions-only transcribes without solving; explanations adds review-draft solutions;
thorough requests deeper reasoning. Same-exam copies select the highest structural
confidence by question number and keep source pages for comparison. Different PDF
exams become separate frontend-created conversions.

Configured OpenAI/Bedrock routes and AI quotas remain. Existing full-book Beta
reservations/completed/free-run accounting remains on its legacy endpoint.
OpenAI question proposals and figure redraws explicitly request a JSON object in
the Responses input message as well as the instructions, satisfying the
[JSON mode contract](https://developers.openai.com/api/docs/guides/structured-outputs#json-mode).
Teacher instructions and source content remain intact. Existing completion,
question and geometry validation still rejects incomplete/refused/invalid output;
provider errors retain the saved source and explicit resume flow.
Nova 2 high reasoning (thorough review and figure redraw) omits token-limit and
sampling options, as required by the [provider request contract](https://docs.aws.amazon.com/nova/latest/nova2-userguide/extended-thinking.html).
Low/medium and ordinary generation retain their existing inference settings.
Teacher-requested AI changes are validated proposals and reopen question review.
Question validation is shared as a framework-independent function: the API maps
invalid input to HTTP 400, while the AI worker needs no REST framework package.
Applying a proposal preserves both existing and newly reported review flags.
Accepting current content (one/all) explicitly discards the corresponding proposals
without applying them. Figure redraw returns bounded
line/rectangle/ellipse/text primitives, rendered locally with Korean fonts; arbitrary
code, SVG or external URLs are not executed. Text labels use an `[x, y]` anchor;
existing four-coordinate labels remain compatible and use their first two values.
Line/rectangle/ellipse primitives require four coordinates. Every supplied coordinate
must remain finite and within 0..1000, including unused legacy text values; shape
and text length limits remain enforced. Figure requests keep high reasoning but
do not receive question-solving instructions. Invalid JSON or geometry triggers
one bounded format-correction request, with the same quota accounting per request;
only a fully validated PNG becomes a proposal. Provider errors are not retried by
this repair. Repeated invalid output fails with the saved original and edits
available for retry. Original images remain available.
Reconstructed diagrams require teacher comparison; scientific equivalence is not promised.

## Editing and output

PATCH requires the current version; 409 does not write. Teacher changes reset review
and invalidate old artifacts. Edited questions are marked handled so resume cannot
overwrite them with initial AI analysis. Crop coordinates must be finite and inside
the selected page. Asset reads validate tenant/conversion prefix, byte count and
SHA-256. Responses omit storage keys and issue short-lived URLs only for current,
review-eligible artifacts. The original source ZIP has an owner-scoped fresh download
URL. Reanalysis reads the full source page when known; figure redraw uses the selected
crop/figure. Export preserves the actual image aspect ratio.
Preserved pages and figures keep their actual PNG/JPEG bytes and MIME; newly saved
JPEG assets use `.jpg` filenames. Existing JPEG assets with `.png` names remain
readable by their recorded MIME and signed key; no saved sources are rewritten.

The existing HWPX writer produces manuscript, four-question groups and portrait A3
two-column documents. Requested solutions begin on a new page. Long questions flow
without clipping; arbitrary content is not guaranteed to fit four questions on one
page. Native equations/image manifests remain, and teacher fonts/styles are reused.
All three artifacts are uploaded before publishing their shared source version.
Optional second review requires every question to be accepted before generation.
Otherwise output is explicitly a review draft. No destructive history/source API is
introduced; retention must be included in future user/tenant deletion procedures.

## Verification

`test_conversions` covers synthetic PDF→conversion→teacher edit→HWPX rebuild→reload,
tenant/owner isolation, stale versions, proposal-only AI, failed export resume,
required review and storage-key isolation. It also drops the post-commit dispatch,
checks the exact five-minute boundary and read-only list/detail failure, resumes
once with a new nonce, rejects an outdated version and a delayed old worker, then
checks persisted questions/artifacts and fresh download links. Already linked or
running jobs are not reclaimed by the undispatched timeout. No migration or source
rewrite is needed: existing stuck rows gain the same explicit recovery on read.
The PostgreSQL Quality Gate includes `test_conversions.py` explicitly because its
location does not match the repository's default pytest discovery pattern.
Existing Problem Studio tests cover the
underlying source/HWPX engine. Run model/migration checks, lint and owning CI gates.
`tests/test_worker_entrypoint_imports.py` also imports conversion processing and AI
proposal modules with REST framework imports blocked, matching the worker image.
`tests/test_problem_bedrock_reasoning.py` checks high-reasoning request compatibility,
unchanged lower-effort requests, image forwarding and final-text extraction.
`tests/test_problem_conversion_figures.py` verifies two/four-coordinate label
compatibility, PNG rendering, finite bounded geometry, and a single format repair
without retrying provider failures or accepting repeated invalid output.
`tests/test_problem_conversion_openai.py` exercises the real proposal/redraw
callers through a mocked Responses boundary that enforces the input-message JSON
requirement. It covers ordinary/thorough proposals, image/text inputs, the first
redraw, unchanged model/quota/storage settings, and failed/incomplete/refused
responses without provider calls or automatic application of a proposal.
These checks do not establish actual AI fidelity, licensed Hancom layout, or deployed
runtime identity. Preserve existing production continuity and paired release gates.
The isolated real-use gate follows the configured OpenAI route when its approved
key is present. The no-key Nova 2 Lite route retains the development host's sealed
transcription grant; see [development runtime](../operations/persistent-development-runtime.md).

The backend wrong-note smoke also uploads one synthetic two-question PDF through
the teacher API with explanations enabled. It verifies both source items, their
separate unapproved answers and explanations, a readable HWPX draft, and the
exact AI CPU queue acknowledgement in the sealed development release. A teacher
edit must survive reload, invalidate stale downloads and reject a stale update
without changing the other answer. The smoke reuses the disposable tenant and
its job, cache and storage cleanup. The additional acknowledgement applies only
to backend smoke tenants, preserving cleanup of existing frontend sessions.
