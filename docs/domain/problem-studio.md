# Problem Studio Domain Note

Last verified: 2026-08-02

## Product Philosophy

Problem Studio is currently a teacher assistive transcription and review tool, not an autonomous LLM problem writer.

The primary user promise is:

1. Teacher uploads a problem source file or image.
2. The system moves the source into an editable Hangul-compatible review document.
3. The teacher edits, verifies, and finalizes the document manually.

This matters because the early teacher need is not "make perfect new questions". It is "do not make me retype EBS/private workbook/scanned material by hand". A rough editable Hangul file is already useful if the teacher can open it and fix it.

Do not describe the current product as "rewriting other textbooks" or "automatically making derivative questions". Safer product language is "source transfer", "teacher review draft", "academy template", and, for future stages, "teacher-approved similar-type candidates from permitted source/context".

## Current conversion workspace

The primary `/workspace/tools/problem-studio` route now follows the persistent
conversion/review flow in [problem-conversion.md](problem-conversion.md).
The implementations below remain available through
`/workspace/tools/problem-studio/legacy`; existing jobs, personal styles/fonts and
browser drafts are preserved. This replaces the old primary screen hierarchy at
the user's request, without changing its standalone APIs or Beta run allowance.

## Legacy user-facing shape

- Route: frontend `/admin/tools/problem-studio`
- Tool tab label: `AI 시험지 타이핑`
- Main screen is intentionally simple:
  - upload source (`원본 업로드`)
  - run faithful AI transcription (`AI 타이핑`)
  - explicitly download or open the Hangul review result (`한글 검수`)
- Secondary functions are collapsed as options:
  - beta rewrite candidates for teacher review
  - text correction and question editor
  - PDF/print preview
- Full-workbook answer and explanation generation is visibly marked `Beta`.
  Each tenant receives three shared free completed runs. Running reservations
  also occupy the allowance so concurrent requests cannot exceed three; a
  system-failed job releases its reservation, while a completed ZIP consumes
  one run. There is no paid continuation in this Beta contract yet.
- `내 문서 스타일` keeps each teacher's title/body font, point size, line spacing, and question spacing. Teachers can upload private TTF/OTF files after confirming their usage rights.

This hierarchy applies to the preserved legacy screen only. The conversion
workspace has its own current-state owner above.

## Current Implementation Truth

Frontend:

- Main page: `frontend/src/app_admin/domains/tools/problem-studio/pages/ProblemStudioPage.tsx`
- API client: `frontend/src/app_admin/domains/tools/problem-studio/api/problemStudio.api.ts`
- Hangul-compatible document writer: `frontend/src/app_admin/domains/tools/problem-studio/utils/worksheetDocument.ts`
- PDF/preview writer: `frontend/src/app_admin/domains/tools/problem-studio/utils/worksheetPdf.ts`
- Accepted source extensions in UI: `.pdf`, `.hwp`, `.hwpx`, `.doc`, `.docx`, `.zip`, `.png`, `.jpg`, `.jpeg`, `.webp`, `.bmp`
- Current primary action sends:
  - `variant_mode: "copy"`
  - `variant_count: 1`
  - `use_ai: true`
  - `transfer_only: true`
  - `ai_transcription: true`
- Beta rewrite action is intentionally secondary/collapsed and sends:
  - `variant_mode: "same-type" | "trap" | "concept"`
  - `variant_count: 1..10`
  - `use_ai: true`
  - `transfer_only: false`
- The primary result is not auto-downloaded. A completed job exposes an explicit ZIP download button and a Windows Hangul-companion handoff. The page also exposes the sealed companion installer ZIP before a job is created. The ZIP includes `.doc` visual/reference documents and a text-focused editable `.hwpx` review workbook. Binary native `.hwp` writing is still not promised.
- Browser preview, PDF, Office-compatible `.doc`, and HWPX use the same resolved document-style request. Unicode sub/superscript text is emitted as semantic HTML in browser/`.doc` output.
- HWPX page orientation uses the Hancom `WIDELY`/`NARROWLY` contract for portrait/landscape layouts. Multi-section documents reconcile every embedded BinData item into `Contents/content.hpf` before serialization, so Hancom does not fall back to the wrong orientation or drop the second and later images.
- Answers and explanations are placed in an endnote-like section using Office/Hangul-compatible HTML markers.

Backend:

- Routes: `backend/apps/domains/tools/urls.py`
  - `POST /api/v1/tools/problem-studio/jobs/`
  - `GET /api/v1/tools/problem-studio/jobs/<job_id>/`
  - `POST /api/v1/tools/problem-studio/transfer-document/`
  - `POST /api/v1/tools/problem-studio/transfer-jobs/`
  - `GET /api/v1/tools/problem-studio/transfer-jobs/<job_id>/`
  - `POST /api/v1/tools/problem-studio/explanation-runs/`
  - `GET /api/v1/tools/problem-studio/explanation-runs/<run_id>/`
  - `POST /api/v1/tools/problem-studio/explanation-runs/<run_id>/resume/`
  - `POST /api/v1/tools/problem-studio/transfer-jobs/<job_id>/hangul-handoff/`
  - `GET /api/v1/tools/problem-studio/hangul-handoffs/<token>/`
  - `GET /api/v1/tools/problem-studio/hangul-companion/`
  - `GET|POST /api/v1/tools/problem-studio/fonts/`
  - `DELETE /api/v1/tools/problem-studio/fonts/<font_id>/`
  - `GET|PUT /api/v1/tools/problem-studio/document-style/`
- Views: `backend/apps/domains/tools/problem_studio/views.py`
- Service: `backend/apps/domains/tools/problem_studio/services.py`
- Transfer package builder: `backend/apps/domains/tools/problem_studio/transfer_documents.py`
- Source text extraction SSOT: `backend/apps/domains/tools/problem_studio/extractors.py`
- Source/question structure analyzer: `backend/apps/domains/tools/problem_studio/structure.py`
- Worker entry: `backend/apps/domains/tools/problem_studio/worker.py`
- AI job types:
  - `problem_studio_package`: collapsed Beta rewrite/package path
  - `problem_studio_transfer`: deterministic source transfer fallback
  - `problem_studio_transcription`: AI-worker source transcription path
- Worker payload stores extracted source text and source metadata, so the async worker does not depend on request file lifetime.
- Transfer-only output uses `generation_engine: "source_transfer"` when extracted text exists.
- `03_자체양식_문제검수본.hwpx` is generated from the `python-hwpx==6.0.2` editor-compatible package skeleton, explicitly references the standard root `version.xml` from `Contents/content.hpf`, and synchronizes `Preview/PrvText.txt` with the section text. Unicode formula text such as `H₂O`/`SO₄²⁻` and explicit `[[수식:...]]`, `$...$`, or `\(...\)` formula markers are converted to editable native `hp:equation` objects. The API, AI CPU worker, and deterministic tools worker all pin the same writer dependency.
- Personal fonts are validated with `fonttools==4.63.0`: only bounded TTF/OTF files with a real cmap/glyph table are accepted; TTC, WOFF/WOFF2, variable, malformed, extension-mismatched, and over-32MB files are rejected. Internal family names, SHA-256, coverage, and OS/2 embedding flags are recorded.
- Font assets and saved styles are scoped to the exact tenant and uploading teacher. The API resolves a private internal snapshot, and the worker revalidates tenant, user, asset status, SHA-256, and R2 key before creating a package. Public/status responses never expose font R2 keys.
- Font bytes are intentionally not embedded in HWPX or the result ZIP. A five-minute one-time Hangul handoff issues fresh font URLs only to the teacher who owns the selected assets. The companion verifies size/SHA-256/file magic and asks before current-user installation.
- Beta rewrite uses the async job path only. If the AI adapter or quota fails, the service returns a rule-based teacher-review candidate and warning instead of blocking the base transfer feature.
- The primary large source path uploads a tenant-prefixed temporary archive and dispatches `problem_studio_transcription` to the AI CPU worker. When `OPENAI_API_KEY` is configured the worker uses `PROBLEM_TRANSCRIPTION_MODEL`; otherwise it uses AWS Bedrock `PROBLEM_TRANSCRIPTION_BEDROCK_MODEL` (default `global.amazon.nova-2-lite-v1:0`) through the instance role, so production does not depend on a static provider secret. Up to `PROBLEM_STUDIO_AI_MAX_UNITS` image-only units are processed (default 240, hard bounded to 250). Provider failure falls back per unit to local OCR and reports the fallback count. The synchronous transfer endpoint remains a non-AI fallback. Both produce a ZIP containing Hangul/Word-compatible `.doc` HTML drafts plus:
  - `00_먼저열기_검수체크리스트.doc`
  - `00_변환리포트.html`
  - `00_manifest.json`
  - `00_파일목록.csv`
  - `01_자체양식_문제검수본.doc`
  - `02_OCR_연결후보.csv`
  - `03_자체양식_문제검수본.hwpx`
- `00_manifest.json` uses `problem-studio-transfer-manifest/v2` and records:
  - `structured_item_count`
  - `structured_problem_count`
  - `ocr_candidate_count`
  - `quality_level`
  - `structure.review_actions`
  - `template_outputs`
  - safe `document_style` metadata without R2 storage keys
- The response also exposes these headers:
  - `X-Problem-Studio-Structured-Item-Count`
  - `X-Problem-Studio-OCR-Candidate-Count`
  - `X-Problem-Studio-Quality-Level`

Source extraction and structure support:

- PDF: server attempts text extraction with PyMuPDF and records per-part text-layer results for structure analysis.
- Large commercial workbooks that print a source index as `N)` immediately
  before the visible `N.` question stem are normalized as one question. Pages
  with five or more `N)` answer entries but without matching `N.` stems are
  treated as answer appendices, not as another copy of the workbook. Non-empty
  appendix answers are attached to the same numbered question; blank appendix
  entries remain unsolved review items. Page-leading continuation text is
  appended to the preceding written answer.
- Transfer package PDF: server renders every source page to embedded page images, split into 60-page `.doc` parts. If the PDF has no text layer, the part is marked as an OCR candidate rather than treated as editable text.
- Bounded OCR: scanned image/PDF pages without a text layer are attempted through local Tesseract OCR up to `PROBLEM_STUDIO_OCR_MAX_UNITS` per transfer package (default 8). Successful OCR text feeds the same structure analyzer; failed, skipped, or over-limit units remain in `02_OCR_연결후보.csv`.
- Primary AI transcription: image-only units are sent without a persisted external URL and are instructed to transcribe visible text only, never solve/correct/infer. It preserves visible Unicode sub/superscripts and uses `[[수식:LaTeX]]` for structured formulas that cannot be faithfully represented as linear Unicode. Page text feeds the same structure analyzer. Formulas, tables, figures, and `[판독불가]` remain mandatory teacher-review points.
- Privacy contract: before the user starts, source files remain local to the browser. Starting the job uploads a tenant-scoped temporary archive; image-only units within the bounded AI budget are sent to the configured external AI provider. Production currently uses the Nova 2 Lite `global.amazon.nova-2-lite-v1:0` profile because Nova 2 Lite has no Seoul in-region or APAC/JP geo profile available from `ap-northeast-2`. AWS can therefore route an inference request to any destination in that global profile. The UI identifies Amazon Bedrock, the global routing boundary, masking guidance, and the privacy policy before the CTA, and requires an explicit confirmation for both transcription and Beta rewrite. The worker deletes the temporary archive in its terminal cleanup path. Amazon Bedrock documents zero data retention for Nova inputs/outputs by default and does not use them to train Nova; narrowly scoped abuse-detection/legal exceptions remain governed by AWS policy.
- HWPX: server reads `Preview/PrvText.txt` first, then XML content files.
- DOCX: server reads `word/document.xml`.
- HWP binary: transfer package extracts BodyText paragraph text and every image-like `BinData` stream into a Hangul/Word-compatible `.doc`; compressed BinData image bytes are inflated and normalized to browser/Office-safe PNG/JPEG data URLs. The editable text and image gallery are preserved, but exact original HWP layout is not yet guaranteed.
- HWP binary beta rewrite also reuses the BodyText paragraph extractor for source text, but image/table layout still belongs to the base transfer package.
- DOC binary: metadata/warning only.
- ZIP: transfer package expands supported nested sources (`.pdf`, `.hwp`, `.hwpx`, `.docx`, `.doc`, image files) within safety limits and writes one or more `.doc` drafts per nested file. Beta rewrite also reads supported nested text documents within the same safety posture.
- Image files: embedded as visual pages in the transfer package, then passed through bounded local OCR. Remaining unreadable/over-limit images are marked as OCR candidates for later text editability.
- Structure analyzer: extracted PDF/HWP/HWPX/DOCX/AI-transcribed text is split into teacher-review problem/concept candidates. Beta recognizes question numbers through 1,000 and caps one workbook at 1,000 structured items; `structure_limit_reached` and the review action explicitly direct the teacher to continue in the visual source documents when the cap is reached.
- Automatic explanations are generated in batches of ten. Direct OpenAI routing uses the economy `PROBLEM_STUDIO_EXPLANATION_MODEL` (default `gpt-5.6-luna`); the Bedrock path keeps Nova 2 Lite and enables its low extended-thinking mode only for transcribed explanation calls. A detected visual fragment for the same question number is sent with the transcribed text so tables, graphs, circuits, and diagrams are not silently discarded. For multiple-choice source answers, the prompt also includes the exact choice text selected by the source answer symbol and requires the explanation's truth-value claims to stay consistent with it. Existing source answers remain authoritative inputs, while generated answers and every explanation retain the teacher-review contract.
- Technical-prototype runner:
  `backend/scripts/problem_studio_pdf_prototype.py`. It extracts one large PDF
  into a SHA-256-bound manifest, requires continuous unique question numbers
  and one crop per question, fingerprints each question input so parser fixes
  invalidate only stale explanations, stores each explanation batch atomically
  for resume, can record independent verification results, and appends a Korean
  answer/explanation section to the untouched source pages. The runner is a
  local benchmark tool: it does not write tenant data or consume a tenant Beta
  run. When the source appendix has no answer, the benchmark defaults to the
  mid-tier Nova Pro model while source-answer explanations keep Nova 2 Lite;
  non-Korean output and objective answers whose true-statement combination does
  not match the selected choice are retried instead of being silently accepted.
  After retry exhaustion, that question is isolated as a low-confidence
  `검수 필요` entry so one ambiguous diagram does not discard the whole book.
  Independent verification can be limited to AI-generated answers so the
  benchmark spends the second pass on blank source entries rather than
  re-litigating authoritative appendix answers.
- The tenant worker now uses the same manifest/solution contract through
  `ProblemStudioBetaRun`. One uploaded PDF advances through `extract`, `solve`,
  `verify`, and `build`. Extraction writes an immutable checkpoint ZIP; solve
  and verification run as separate ten-question AI jobs and replace only the
  tenant-prefixed `tmp/explanation-runs/` solution JSON. Each child job stays below the common
  60-minute worker boundary. The final stage appends a Korean explanation
  section to the untouched source PDF and stores one tenant-scoped result.
- The production Beta keeps the economy route for both passes: OpenAI uses
  `PROBLEM_STUDIO_EXPLANATION_MODEL`, while Bedrock uses Nova 2 Lite even for
  source entries without an answer. Only AI-generated answers receive the
  second independent pass. A disagreement, Korean/choice validation failure,
  or provider verification failure remains an explicit red `검수 필요` item;
  it does not silently become an authoritative answer.
- The browser can close while a run continues. It stores only `run_id`, and
  reopening the page re-reads DB progress. A worker terminal failure releases
  the Beta reservation but preserves the tenant checkpoint and failed stage;
  `POST .../resume/` creates a forced idempotent rerun from that stage. A
  completed run deletes the temporary source/checkpoint/solution objects after
  the final PDF is durable. Failed-run artifacts remain only for explicit
  resume and require the existing Problem Studio temporary-object operational
  cleanup boundary.
- Beta allowance state is exposed by `GET /api/v1/tools/problem-studio/beta-access/`.
  `ProblemStudioBetaRun` reservations are tenant scoped. `DONE` consumes a
  run; system terminal failures release it, and a resume occupies an available
  tenant slot again without creating a second completed charge. The legacy
  terminal callback still settles transfer jobs dispatched before this split.
  The UI must not imply that the three runs belong to an individual teacher.
- Fixture verification script: `backend/scripts/problem_studio_transfer_fixtures.py`
  initializes the isolated Django test settings and converts
  `C:\academy\materials\shared\문제생성기자료` by default into the same transfer ZIP
  and JSON summary for regression checks. Pass `--input-dir` for another
  explicitly approved local source and `--output-dir` below `_artifacts/`.
- UAT runbook: `backend/docs/operations/runbooks/problem-studio-source-transfer-uat.md`

## Product Review

- Commercial default: sell this as "source transfer to editable teacher-review drafts", not as fully autonomous problem generation.
- Value moment: teacher uploads the files they already receive and gets a Hangul/Word-compatible package without retyping. The first visible CTA is `AI 타이핑 시작`; saving remains a separate user click after completion.
- The downloaded ZIP is itself part of the product. The teacher should open `00_먼저열기_검수체크리스트.doc` first, then use `01_자체양식_문제검수본.doc`, `03_자체양식_문제검수본.hwpx`, `02_OCR_연결후보.csv`, `00_변환리포트.html`, and `00_파일목록.csv` to inspect structure candidates, OCR work queue, warnings, missing files, and source-to-output mapping.
- Beta positioning: rewrite candidates are optional, visibly marked Beta, and output to a review draft. A teacher should never need to touch beta controls to complete the base workflow.
- Business risk: OCR now improves editable text for bounded scanned/image-only units, but teacher review is still required for Korean, formulas, tables, and dense diagrams. The product should preserve source images and avoid promising exact native HWP layout.
- Next conversion lever: template fidelity and OCR coverage improve willingness to pay more than more generation modes.

## Known Limitations

- AI transcription is bounded and best-effort. Large scanned PDFs can still leave pages in `02_OCR_연결후보.csv` after `PROBLEM_STUDIO_AI_MAX_UNITS`, when Bedrock/OpenAI and local OCR are unavailable, or when no text is returned. The EC2 worker role is limited to `bedrock:InvokeModel` on the sealed Nova 2 Lite inference profile and foundation model. The current Nova 2 Lite profile is global rather than Korea- or APAC-resident; do not use this path for material that cannot lawfully leave Korea, and mask unnecessary personal data before submission.
- One Beta worker execution still has the AI worker's 60-minute terminal boundary. Very dense scanned books can fail before completion; that system failure returns the tenant trial reservation, but the teacher must retry after reducing the source or improving its text layer.
- Economy multimodal models can agree with each other and still misread a
  dense Korean science diagram. Source answer symbols stay authoritative; an
  AI answer for a blank source entry is never promoted merely because two
  models agree. The prototype PDF distinguishes source answers, independent
  matches, mismatches, and written-answer references so a teacher can target
  review instead of receiving a false all-clear.
- No binary native `.hwp` writer yet. The current `.doc` is intentionally a compatibility draft, and `03_자체양식_문제검수본.hwpx` is a text-focused companion workbook rather than exact source layout reconstruction.
- HWP transfer preserves extracted text and embedded images, not exact object ordering or native HWP layout. It is a teacher review draft, not a final typeset workbook.
- Problem/concept structure is heuristic. The system now produces a `01_자체양식_문제검수본.doc`, but teachers must still verify split boundaries, choices, answers, and explanations.
- Automatic rewrite is available only as a collapsed Beta workflow. It is not the primary CTA and every result remains a teacher-review draft.
- Template understanding is shallow. "매치업 기존 양식" and uploaded template names are recorded, but the system does not yet learn precise spacing/style rules from a template file.
- The Windows companion source lives at `frontend/desktop/hangul-companion`. Its self-contained single-file build copies itself to `%LOCALAPPDATA%/Academy/HangulCompanion` and registers `academy-hangul://` for the current user without administrator permission. The staff-only download endpoint reads the sealed version/key/size/SHA-256 manifest and only issues an R2 URL when the uploaded object's HEAD size and SHA-256 metadata both match. The companion consumes a five-minute, one-time opaque handoff from `https://api.hakwonplus.com` only, bounds download size, verifies result/font size and SHA-256, and requires exactly one bounded review HWPX. Missing private fonts require explicit installation approval and are copied to the current user's Windows Fonts directory; a refusal continues with possible fallback fonts. `InsertFile` preserves section, character, paragraph, and style data and only targets a visible normal-edit-mode HWP document. Otherwise it opens the HWPX as a new document. `--diagnose-handoff` exercises the production handoff/download/integrity/extraction chain without launching Hangul. External commercial distribution still requires Hancom Automation approval/security-module registration and trusted code signing; direct insert can fall back until those are complete.
- The generated answer/explanation fields are review aids, not authoritative. Teacher verification remains required.

## Hangul Companion Verification Status

The Academy `한글에서 열기` flow is a Problem Studio tool-tab action backed by the Windows companion. It is not packaged as a native Hancom `한애드온즈` add-on.

| Status | Scope | Evidence or remaining work |
|--------|-------|----------------------------|
| `repo-confirmed` | Release build and COM insertion contract | Frontend commit `d3cb4dea` added a blocking `windows-latest` gate. It builds the Release companion and verifies visible normal-edit document selection, one `InsertFile` execution, the approved file-path security-module registration hook, rejection fallback, hidden/read-only exclusion, and zero `Save`/`Close`/`Quit` calls. |
| `repo-confirmed` | Cross-process and deployment chain | GitHub Actions run `29910478788` passed the separate-process ROT/COM test, frontend quality gate, Cloudflare deployment, production canary, tenant availability, and production round-trip E2E. |
| `repo-confirmed` | Repeated stability | On 2026-07-22 the sealed Release binary completed 100 consecutive launches and 500 contract scenarios with 0 failures, 0 residual companion processes, and 0 matching Windows Application crash events. The scenarios covered 300 successful inserts, 100 Hangul-side rejections, and 100 hidden/read-only exclusions. |
| `production-confirmed` | HWPX package compatibility | The 2026-07-27 damaged-file incident was traced to the legacy hand-built ZIP/XML package. Deployment run `30269167091` replaced it. Follow-up run `30286385427` sealed the standard `version.xml` manifest reference, and a tenant-1 non-persisting production response passed package reopen, schema validation, ZIP ordering, required header/settings/content/version references, preview/section synchronization, and package validation with zero warnings. |
| `needs-manual-validation` | Licensed Hancom Hangul editor | A Windows device with a licensed Hancom Hangul 2024 editing application and the approved Automation security module must still verify insertion at the live cursor, security prompt/module behavior, fallback opening, and visual fidelity for formulas, tables, and shapes. Viewer-only or mock-COM results do not close this item. |
| `intentionally-unchanged` | Native format fidelity | The product promise remains an editable teacher-review draft. It does not claim an exact native `.hwp` writer or lossless source layout reproduction. |

Current durable evidence:

- One-click companion implementation: frontend commit `aa9abeb5`
- Windows COM blocking gate: frontend commit `d3cb4dea`
- Passing quality/deploy/E2E run: `https://github.com/guswls3028-art/academy-frontend/actions/runs/29910478788`
- Production route: `https://hakwonplus.com/admin/tools/problem-studio`
- Dated verification report: `backend/docs/reports/hangul-companion-verification-2026-07-22.md`
- Manual licensed-device procedure: `backend/docs/operations/runbooks/problem-studio-source-transfer-uat.md`

## Future Direction

Keep future work staged in this order unless product policy changes:

1. Better source transfer
   - Async OCR worker connection for scanned images/image PDFs that exceed the bounded synchronous OCR unit budget, using the manifest OCR candidate contract and `02_OCR_연결후보.csv` queue fields.
   - More reliable HWP text/image ordering and table/choice grouping.
   - Richer HWPX output with images, tables, and real endnote objects.
2. Template fidelity
   - Read a sample academy format and map title/class/header/question spacing rules.
   - Reuse Matchup assets where possible.
3. Teacher-controlled generation
   - Similar-type candidates only after source transfer is stable.
   - Candidate selection/approval before download.
   - Short textbook-concept explanations.
   - Explicit handling of trap/false-friend explanations.
4. Operational guardrails
   - Source/rights logging.
   - Tenant isolation checks.
   - Answer/explanation validation before any AI-generated package is treated as ready.

## Handoff Checklist

Before changing this feature:

- Re-measure current code first. Do not assume this note is fresher than code.
- Preserve the current MVP promise: upload source -> editable Hangul-compatible review file.
- Preserve the source-image/reference documents and the explicit teacher-review warning for math, tables, figures, and unreadable text.
- Do not move Beta rewrite into the primary CTA without a product/policy decision.
- Keep advanced controls collapsed unless teachers ask for them in the default workflow.
- Run at least:
  - frontend `pnpm typecheck`
  - frontend changed-file ESLint
  - frontend `pnpm build`
  - backend problem studio service tests if backend extraction/worker code changes
  - real fixture transfer with `backend/scripts/problem_studio_transfer_fixtures.py` when package output changes
  - visual QA over the generated ZIP when HTML/document layout changes


### Recovering an interrupted explanation request

The Beta access response includes up to ten recent named PDF runs scoped to
the requesting staff user and tenant. It contains display metadata and run IDs
only. Reopening a run uses the existing owner-checked status endpoint and a new
short-lived download link. The balance stays tenant-wide.

With `reuse_existing: true`, the create endpoint hashes the original PDF bytes and effective subject and instructions. Under the tenant reservation lock
it returns the same user's matching pending or completed run before checking the
remaining allowance. It never re-uploads, redispatches or releases that run.
Failed runs retain their existing explicit resume path. Older clients and earlier
records without a fingerprint remain compatible. Nothing is backfilled or deleted.
The explanation workflow tests cover lost responses, changed inputs, independent
staff accounts and the three-run boundary.

PDF and rewrite status responses give recovery instructions. Internal adapter errors stay on the job record.

### Korean answer appendix in the AI worker

The final build appends explanations to the original pages using ReportLab and
the Korean TrueType fonts shipped in the application image. The appendix title
and the default explanation policy work across subjects. Existing PDFs remain
unchanged. Teachers still review every AI answer before distributing the file.
The CPU worker image runs `python -m scripts.verify_problem_studio_pdf` as its
service user and checks the original page, Korean explanation and review text
after reopening the merged PDF. A missing renderer or font blocks that build.

When a basic-tier rewrite job ends with a recorded exception and no result, the
owner's status view returns `FAILED` with retry guidance. It preserves real
results and the queue's internal status. Provider exception text stays out of
this response and the PDF batch retry logs.

A queue publish failure after commit follows the same terminal callback as a
failed worker. Only the current step releases the reservation. The teacher can
resume from the retained source and cursor. A delayed failure for a superseded
step cannot release the replacement reservation.
