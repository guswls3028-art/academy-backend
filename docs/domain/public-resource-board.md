# Public reports, press articles and inline reader

Godmin and the shared homepage menu link to `/landing/resources`. Each resolved
tenant has an isolated, public-facing publication board for matchup and analysis
reports. Anonymous students, parents and outsiders open an article and read its
body immediately. Original downloads remain a secondary, collapsed option. This
replaces the download-first board because its purpose is also public explanation
and promotion. It does not replace landing configuration, publish a homepage draft
or change the older family community and generated-report boards.

## Godmin press articles

Visitors to godmin.kr can browse press coverage of the teacher and open the
original article on the publisher's website. The same two designated board
publishers can create, edit and remove articles. This category is available
only on active godmin (ID 11, code `godmin`) and isolated development tenants
whose code starts with `qa-` and whose runtime has
`ACADEMY_RUNTIME_ENV=development`. The same boundary applies to detail,
download and reader access. No homepage configuration or other tenant changes.

- `GET /landing-public/resources/?category=press` lists articles. The default
  list and report filters continue to list reports only. Detail uses the same
  resource ID route. Other tenants reject the press filter and cannot read
  press details or publish press posts.
- For `category=press`, send a title and `article_url` (up to 2048 characters).
  Only an absolute HTTPS website URL is accepted. Credentials, IP literals,
  whitespace, control characters, backslashes and invalid ports are rejected.
  The API stores the link verbatim without requesting it or copying the story.
  The optional summary and attachments use the existing content and reader
  limits. An invalid link returns 400 and the publisher can correct and retry.
- The link participates in POST replay and PATCH revision checks. The original
  author's 409 on a changed create retry includes `published_article_url`.
  Press edits require `expected_updated_at`. A stale or missing revision returns
  409 unless the stale edit replays an identical save. Omitted content and
  file IDs keep their current values on edit. Moving a report to press or an
  article to reports is rejected, protecting links from older clients.
- Migration `0015_publicresourcepost_press` adds a nullable URL column and
  category choice. Existing rows remain unchanged and reports do not expose
  the URL field. Publish after all API replicas support this category.

For the requested Sports Donga article, run
`seed_godmin_press_article --actor-id <designated-publisher-id>` to inspect the
exact target, title and URL. Add `--apply` only for the missing item after
reviewing the plan. This command checks both publishers and targets only
active godmin ID 11. It labels the initial post 신과함께. An existing request
UUID, matching title or matching URL preserves the row, including edited and
soft-deleted posts. Rerun the plan and check the anonymous list and detail
for the saved article. A deliberate removal stays removed.

Verify with `apps/domains/landing_public/tests/test_press.py` plus the existing
resource and reader suites. In isolated development publish a synthetic article,
reload as a visitor, edit as the other publisher, check the original link,
exercise invalid input and delete. Verify the article disappears from list
and detail and the report tabs remain unchanged.

## Publishing and isolation

Public article sharing uses the exact hostname's active TenantDomain/tenant code
from `/core/og-meta/`. The Pages function reads the existing anonymous detail API
with that code, without a user's credentials, to render the article title and
plain-text summary in the initial HTML. A missing/deleted/foreign article has no
article metadata; 404 remains 404 and failed lookups are not indexed. Article HTML
is not cached, so a deleted article's title is not reused from an edge metadata
cache. Tenant and article strings are HTML-escaped, including quotes, tags and
replacement-pattern characters; the underlying authored text is unchanged.

`PublicResourceBoardAccess` names two distinct exact user IDs for one tenant.
Missing/incomplete configuration denies publishing. Each publisher must remain
an active user with an active owner/admin/teacher membership in that exact tenant;
global staff/superuser flags and preferred tenant pointers grant no extra access.
Configuration is an operator-only management command, with a read-only default:
`configure_public_resource_publishers --tenant-code godmin --publisher-ids 6249 3935`
and explicit `--apply` for the validated production configuration. These are the
confirmed godmin owner/admin accounts; similarly named student accounts are not
publishers. Read back configuration after applying. Other tenants require their
own exact publisher configuration; there is no godmin fallback.

For reports the writer supplies a title, category, optional authored body and 0–5 originals.
A text-only article requires a nonempty body. An article with only auxiliary
formats also requires a body; a ZIP or unknown file must not masquerade as a
readable report. Every supported report attachment must finish preparation before
publication. The writer sees the same reader privately before publishing and can
reorder reports. File order persists through save, reload and either publisher's
subsequent edit.

API boundary: `/landing-public/resources/` list/create, `/:id/` detail/patch/delete,
`/capabilities/` writer capability; `/uploads/resource/` authenticated multipart
upload; `/resource-files/:uuid/` public short download link or uploader cleanup;
`/resource-files/:uuid/reader/` GET reader data and POST prepare/retry. Resolved
tenant is required everywhere. Public metadata excludes storage keys, login
identifiers, drafts and deleted posts. Reader GET never mutates or starts work.
Published readers are public; a pending original's preview is visible only to
its active designated uploader. POST rechecks publisher authorization under the
same user → membership → board locks used by publication/revocation.

Only ready, nonremoved files attach. New attachments must belong to the current
uploader; either publisher can edit a post retaining the other's attachments.
Files cannot move to another post. Duplicate creates reuse a request UUID only
when author, category, title, body and **ordered** file IDs match. PATCH uses
`expected_updated_at` under publisher/post locks. A changed revision returns 409
without changing the post or restoring files removed by another publisher. An
identical successful replay returns the current post without touching its
revision. For reports the revision field remains optional for already-open older clients
during rolling release; those retain last-write behavior until refreshed.
Each successful edit advances the locked post's revision, including when the wall
clock has not advanced or moves backward. Equal-clock edits therefore still reject
stale content and preserve an identical replay's revision. The existing timestamp
contract and stored content remain compatible; no migration is required.

If a create response is lost and the same request UUID is retried with changed
input, 409 identifies only that author's already-published post, revision and
attached IDs. The editor retains input, stops treating published originals as
pending cleanup, and continues as a versioned edit. The response also supplies
the published title, body and filenames for comparison. A subsequent concurrent
edit still receives the ordinary revision conflict.

## Originals and readable reports

Each nonempty original is limited to 30 MiB, without an extension allowlist.
PDF/HWP/HWPX retain bounded integrity checks; resource PDFs must be unencrypted
and at most 100 pages. HWP uses the HWP5 FileHeader/DocInfo/body container; HWPX
requires safe bounded ZIP entries, the Hancom mimetype and header/section members.
Original Unicode names are bounded; path/control characters are rejected.
Download disposition uses RFC 5987 and a safe ASCII fallback. All originals use
attachment disposition, including HTML/SVG and unknown formats. Other originals
use `application/octet-stream`, independent of client MIME. Storage keys contain
only the tenant and UUID; original names remain metadata and bytes never change.

Reader formats and results:

- PDF opens immediately through the established PDFJS canvas reader, with
  accessible extracted text, lazy visible-page rendering and zoom.
- HWP/HWPX are converted by the checksum-pinned official rhwp 0.8.7 executable.
  Pins select the official 2026-10-11 Native Skia repack from the same v0.8.7
  source tag, checked against the publisher's SHA256SUMS and GitHub asset digests
  ([release provenance](https://github.com/edwardkim/rhwp/releases/tag/v0.8.7)).
  The whole document becomes an inline PDF preserving its pages, tables, images
  and formulas. Teachers upload the original file without splitting or retyping it.
- DOCX/XLSX/PPTX use the pinned official LibreOffice 26.8.1 Writer/Calc/Impress
  components to preserve report pages. Macro providers, desktop integration and
  updater packages are not installed. The vendor packages preserve the existing
  final-runtime Perl removal boundary; Debian's ucf-dependent variant is not used.
- PNG/JPEG/WebP/GIF are shown inline. Still images apply EXIF orientation, retain
  transparency and are bounded/reencoded; bounded raster animations retain frames.
  UTF-8 TXT/Markdown are readable plain text. Document HTML is never executed.
- Other formats remain auxiliary originals alongside an authored readable body.

## Conversion, failure and recovery

Conversion belongs to the deterministic Tools worker and its existing queue,
using job type `public_resource_reader`. No AI generation or external document
service is involved. Upload stores the private original first, then enqueues work
after commit. A queue failure marks the reader and pending job failed. API work
does not run native conversion or hold an upload request open for it.

Migration `0010_publicresourcefile_position_and_more` adds ordering and reader
state/token/timestamp/data/object-key fields; it does not rewrite original bytes
or delete existing posts. Old clients ignore the additive metadata. Existing
PDFs remain immediately readable; old convertible originals without preparation
show an explicit preparation state and can be prepared by their publisher. Before
rollout completion, inspect existing published originals and prepare any affected
documents through their authorized publisher flow; do not claim an empty board
as evidence that existing documents converted.

The worker claims pending work once and validates tenant, source UUID, job ID,
generation token and canonical original key. Retry tokens fence stale deliveries;
duplicates cannot overwrite or delete a successful sibling's output. The child
receives a private temporary HOME and no application/cloud credentials. Linux
resource limits bound memory/CPU/output; the parent kills the whole process group
after 150 seconds. Seccomp blocks IPv4/IPv6 sockets and io_uring in native children.
Office packages reject macros, active objects, linked external inputs, file fields,
unsafe ZIP/XML and excessive expansion before rendering. No document text/native
stderr enters logs.

Preparation permits at most 100 pages, 10,000 blocks, 2 MiB reader JSON and 60 MiB
derived output. Images and nested structures have separate bounds. Failure keeps
the original and supplies a visible retry/PDF-export recovery message. Pending
work older than 10 minutes becomes retryable; publishing never silently drops
an unreadable supported report.

PDF uploads now use the same Tools preparation as converted HWP/Office reports.
Each PDF page becomes an RGB PNG plus plain extracted accessibility text, bounded
to a 1920-pixel width, 3840-pixel height and approximately six million pixels.
This removes the visitor's PDF worker/font/new-browser-API requirements while
preserving whole-page tables, formulas and original source bytes. PNG is chosen
for older iOS/Android native decoding. Encrypted, invalid, excessive-page/output
documents fail preparation; original downloads and publisher retry remain intact.

Existing unprepared PDFs retain the old read-only PDF payload during rollout;
prepared responses add native image blocks without removing `pdf_url`, preserving
old clients. GET still never enqueues work. An authorized publisher can reprepare
an older PDF/converted report via POST. For existing published posts, run
`manage.py prepare_public_resource_pages --tenant-code EXACT --post-ids EXACT_IDS`
to inspect the exact scope, then repeat with `--apply` to enqueue bounded derived
preparation after Tools/API rollout. This command rejects foreign/deleted/missing
posts, never rewrites titles/body/order/originals, and is idempotent while pending
or native-ready. Verify every selected file is native-ready and original size/key
unchanged before releasing the new frontend. No anonymous lazy conversion or
automatic customer-document sweep is permitted.

Derived objects use the exact prefix
`landing-public/resources/{tenant_id}/{file_uuid}/reader/{generation_uuid}/`.
Record cleanup targets before writing; row locks serialize bounded writes with
retry/deletion. Reader responses contain plain structured data and freshly signed
five-minute image/PDF URLs, never document HTML, scripts or remote assets. Reader
and download links use `Cache-Control: no-store`. Deleted posts/removed files issue
no new links; an issued URL remains usable until its five-minute expiry. Public
lists defer heavy reader JSON and never embed signed URLs.

Pending-file cleanup commits an unready tombstone before deleting the exact
recorded derivatives and original. Failure remains retryable and cannot attach
a missing object. Detached manual files and deleted posts remain private and are
not swept automatically. There is no background deletion of customer documents.
QA explicitly purges only its disposable rows and complete generation prefixes.

## Browser storage boundary

Inline PDFs use short-lived signed GET URLs from `R2_ADMIN_BUCKET` (normally
`academy-admin`). Every homepage origin, including its `www` form, must therefore
have GET/HEAD CORS access to that bucket in addition to API CORS. Range loading
requires the `Range` request header and exposed `Accept-Ranges`, `Content-Length`,
`Content-Range`, `Content-Type` and `Content-Encoding` response headers. Preserve
existing bucket rules and exact tenant origins; a video-bucket policy alone does
not establish report readability. Missing CORS can leave publication successful
while a visitor's reader fails. Inspect the bucket policy and browser response
headers through the [custom-domain onboarding procedure](../operations/tenants/custom-domain.md)
when adding a homepage domain or diagnosing that failure. Do not persist signed
URLs or credentials in verification evidence.

## Verification and operational ownership

Focused tests cover publishers, anonymous reading, private previews, revocation,
tenant separation, text-only publication, unsupported-only body requirements,
pending/failed preparation, ordered replay, token fencing, duplicate delivery,
cleanup, malformed packages, network denial and image fidelity. Native smoke uses
synthetic Korean HWP/HWPX/DOCX/XLSX/PPTX with paragraphs, tables, image and formula;
no customer documents enter fixtures. Browser evidence covers write → private
preview → publish → anonymous reload/read → second-publisher edit → delete and
cleanup at desktop and 390px, plus visible failure/retry and original-byte download.

The isolated non-login-UAT scenario uses its own admin and dedicated
`ymath-qa-resource-publisher` teacher. Its accounts/allowlist never touch godmin or
customer tenants. Cleanup includes original and derivative objects under the
exact QA tenant prefix and proves tenant/user/storage zero. Production inspection
is observational. Existing backend immutable-image/development/preproduction/
rolling-release gates and frontend same-artifact canary remain mandatory.

Runtime owners: [deployment modes](../operations/deployment-modes.md),
[persistent development](../operations/persistent-development-runtime.md),
[container security](../operations/container-image-security.md).
Frontend interactions: academy-frontend `docs/PUBLIC-RESOURCE-BOARD.md`.

The release installs and verifies the Tools consumer before refreshing API producers; API and Tools must not roll out this new queue job type in parallel. The additive reader fields retain database defaults for old API instances during migration. See [deployment order](../operations/deployment-modes.md).

## Whole-file publishing scope

Teachers upload complete locally authored reports as ordinary board attachments;
there is no requirement to split documents, retype content or supply viewer links.
The optional post body supplements the attachment. HWP/HWPX use only the pinned
page renderer, preserving the whole document in PDF form. The earlier unreleased
DocLang paragraph/table/formula reconstruction has been removed because the board
is a cafe replacement, not a report-authoring system. Existing originals and the
reader status/generation/cleanup contracts remain unchanged; no production reader
data existed at this simplification and no customer documents were migrated.
