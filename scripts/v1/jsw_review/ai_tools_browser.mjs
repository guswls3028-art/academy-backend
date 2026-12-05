// Run against the publicly deployed JSW development site. Use one synthetic text PDF.
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { readFile, writeFile } from "node:fs/promises";
import path from "node:path";

const [frontend, receiptPath, expectedVersion] = process.argv.slice(2);
assert.ok(frontend && receiptPath && /^[0-9a-f]{7,40}$/.test(expectedVersion));
const require = createRequire(path.resolve(frontend, "package.json"));
const { chromium, expect } = require("@playwright/test");
const { PDFDocument, StandardFonts } = require("pdf-lib");
const JSZip = require("jszip");
const origin = "https://dev.xn--oj4bo6fugp3an0c.com";
const teacherPassword = process.env.JSW_BROWSER_PASSWORD;
const studentPassword = process.env.JSW_STUDENT_PASSWORD;
delete process.env.JSW_BROWSER_PASSWORD;
delete process.env.JSW_STUDENT_PASSWORD;
assert.ok(teacherPassword && studentPassword);
const marker = "qa-jsw-ai-tools-" + Date.now();
const evidence = { marker, version: expectedVersion, conversionId: null, pptJob: null, tokens: [], studentTokens: [], checks: [] };
const save = () => writeFile(receiptPath, JSON.stringify(evidence, null, 2), { mode: 0o600 });
await writeFile(receiptPath, JSON.stringify(evidence), { flag: "wx", mode: 0o600 });
const browser = await chromium.launch({ channel: "chrome", headless: true });
const context = await browser.newContext({ viewport: { width: 1366, height: 900 }, serviceWorkers: "block" });
const page = await context.newPage();
const api = "/api/v1/";
const convPath = api + "tools/problem-studio/conversions/";
const pptPath = api + "tools/ppt/generate/";
const responseFor = (method, pathname) => page.waitForResponse(
  r => r.request().method() === method && new URL(r.url()).origin === origin && new URL(r.url()).pathname === pathname,
  { timeout: 90000 },
);
const button = name => page.getByRole("button", { name, exact: true });
async function archiveFrom(name) {
  const [download] = await Promise.all([
    page.waitForEvent("download", { timeout: 240000 }), button(name).click(),
  ]);
  assert.equal(await download.failure(), null);
  return JSZip.loadAsync(await readFile(await download.path()));
}
async function passed(label) {
  evidence.checks.push(label);
  await save();
  console.log(label);
}
page.on("response", async response => {
  if (response.status() !== 200 || response.request().method() !== "POST") return;
  const url = new URL(response.url());
  if (url.origin !== origin || !/^\/api\/v1\/token\/(refresh\/)?$/.test(url.pathname)) return;
  const body = await response.json();
  if (body.refresh) {
    const claims = JSON.parse(Buffer.from(body.refresh.split(".")[1], "base64url").toString());
    if (/^[a-f0-9-]{32,36}$/i.test(claims.jti) && !evidence.tokens.includes(claims.jti)) evidence.tokens.push(claims.jti);
  }
});
try {
  const version = await context.request.get(origin + "/version.json");
  assert.equal(version.status(), 200);
  assert.equal((await version.json()).version, expectedVersion);
  await page.goto(origin + "/login/jeongseongwon-lab");
  const pwd = page.locator('input[type="password"]').first();
  const form = page.locator("form").filter({ has: pwd }).first();
  await form.locator('input:not([type="password"]):not([type="checkbox"]):not([type="hidden"])').first().fill("review-teacher");
  await pwd.fill(teacherPassword);
  const login = responseFor("POST", api + "token/");
  await form.locator('button[type="submit"]').click();
  assert.equal((await login).status(), 200);
  const clockChoice = page.getByRole("button", { name: /출근하지 않고 로그인/ });
  if (await clockChoice.waitFor({ timeout: 4000 }).then(() => true, () => false)) await clockChoice.click();
  await page.waitForURL(u => u.origin === origin && u.pathname.startsWith("/workspace"));
  const guide = button("계정 안내 닫기");
  if (await guide.waitFor({ timeout: 3000 }).then(() => true, () => false)) await guide.click();
  const doc = await PDFDocument.create();
  const font = await doc.embedFont(StandardFonts.Helvetica);
  doc.addPage([595, 842]).drawText("1. Find the sum of 2 and 3.\n(1) 4\n(2) 5", {
    x: 50, y: 760, font, size: 14, lineHeight: 22,
  });
  const file = { name: marker + ".pdf", mimeType: "application/pdf", buffer: Buffer.from(await doc.save()) };
  await page.goto(origin + "/workspace/tools/problem-studio");
  await page.getByLabel("시험지 파일 선택").setInputFiles(file);
  await page.getByLabel("변환 이름").fill(marker);
  await page.getByRole("radio", { name: /문제지만/ }).check();
  await page.getByLabel("원본을 외부 AI로 처리하는 데 동의합니다.").check();
  const created = responseFor("POST", convPath);
  await button("변환 시작").click();
  const createdResponse = await created;
  assert.equal(createdResponse.status(), 202);
  evidence.conversionId = (await createdResponse.json()).id;
  assert.match(evidence.conversionId, /^[a-f0-9-]{36}$/i);
  await passed("teacher-submitted-synthetic-source");
  await expect(button("원고본")).toBeEnabled({ timeout: 240000 });
  await page.getByRole("button", { name: /1번.*Find the sum/ }).click();
  const prompt = page.getByRole("textbox", { name: "문항", exact: true });
  const original = await prompt.inputValue();
  await page.getByLabel("이렇게 고쳐 주세요").fill("원문과 보기를 유지하고 2 더하기 3의 정답과 짧은 해설을 작성해 주세요.");
  const started = responseFor("POST", convPath + evidence.conversionId + "/actions/");
  await button("AI로 고치기").click();
  assert.ok((await started).ok());
  const proposal = page.getByRole("region", { name: "AI 수정 제안" });
  await expect(proposal).toBeVisible({ timeout: 240000 });
  assert.match(await proposal.innerText(), /5|다섯|five/iu);
  assert.equal(await prompt.inputValue(), original);
  await page.reload();
  await page.getByRole("button", { name: /1번.*Find the sum/ }).click();
  await expect(proposal).toBeVisible();
  assert.equal(await prompt.inputValue(), original);
  await passed("model-proposal-persisted-separately");
  const applyResponse = responseFor("PATCH", convPath + evidence.conversionId + "/");
  await button("제안 적용").click();
  assert.ok((await applyResponse).ok());
  const revised = "Find the sum of 2 and 3. Synthetic teacher revision";
  await prompt.fill(revised);
  const saved = responseFor("PATCH", convPath + evidence.conversionId + "/");
  await button("저장").click();
  assert.ok((await saved).ok());
  await expect(page.getByRole("status").filter({ hasText: /^저장됨$/ })).toBeVisible();
  await button("목록으로").click();
  const rebuild = responseFor("POST", convPath + evidence.conversionId + "/actions/");
  await button("한글 문서 다시작성").click();
  assert.ok((await rebuild).ok());
  await expect(button("원고본")).toBeEnabled({ timeout: 180000 });
  const verifiedRow = responseFor("GET", convPath + evidence.conversionId + "/");
  const hwpx = await archiveFrom("원고본");
  evidence.conversionVersion = (await (await verifiedRow).json()).version;
  assert.equal(await hwpx.file("mimetype").async("string"), "application/hwp+zip");
  assert.match(await hwpx.file("Contents/section0.xml").async("string"), /Synthetic teacher revision/);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.reload();
  await page.getByRole("button", { name: /1번.*Synthetic teacher revision/ }).click();
  await expect(prompt).toHaveValue(revised);
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
  await passed("teacher-revision-in-downloaded-hwpx-and-mobile-reload");
  await page.setViewportSize({ width: 1366, height: 900 });
  await page.goto(origin + "/workspace/tools/ppt");
  await button("PDF").click();
  const input = page.locator('input[type="file"][accept="application/pdf"]');
  await input.setInputFiles({ ...file, buffer: Buffer.from("not a PDF") });
  const invalid = responseFor("POST", pptPath);
  await button("PPT 생성 및 다운로드").click();
  assert.equal((await invalid).status(), 400);
  await expect(page.getByText("유효한 PDF 파일이 아닙니다.")).toBeVisible();
  await button("선택한 PDF 제거").click();
  await input.setInputFiles(file);
  const pptCreated = responseFor("POST", pptPath);
  const pptDownload = archiveFrom("PPT 생성 및 다운로드");
  void pptDownload.catch(() => {});
  const pptResponse = await pptCreated;
  assert.ok(pptResponse.ok());
  evidence.pptJob = (await pptResponse.json()).job_id;
  assert.match(evidence.pptJob, /^[a-f0-9-]{32,36}$/i);
  await save();
  const pptx = await pptDownload;
  assert.equal((await pptx.file("ppt/presentation.xml").async("string")).match(/<p:sldId\b/g)?.length, 1);
  await page.reload();
  const recovery = page.getByRole("region", { name: "이전 PPT 작업" });
  const redownload = recovery.getByRole("button", { name: /완료된 PPT 다운로드 \(1장\)/ }).first();
  const [again] = await Promise.all([page.waitForEvent("download"), redownload.click()]);
  const checked = await JSZip.loadAsync(await readFile(await again.path()));
  assert.equal(await checked.file("ppt/slides/slide1.xml").async("string"), await pptx.file("ppt/slides/slide1.xml").async("string"));
  const other = await browser.newContext();
  try {
    const tenantHeaders = { Origin: origin, Referer: origin + "/login/jeongseongwon-lab", "X-Tenant-Code": "jeongseongwon-lab" };
    const login = await other.request.post(origin + api + "token/", {
      headers: tenantHeaders,
      data: { username: "review-student", password: studentPassword, tenant_code: "jeongseongwon-lab" },
    });
    assert.equal(login.status(), 200);
    const tokens = await login.json();
    const jti = JSON.parse(Buffer.from(tokens.refresh.split(".")[1], "base64url").toString()).jti;
    assert.match(jti, /^[0-9a-f]{32}$/);
    evidence.studentTokens.push(jti);
    await save();
    for (const target of [convPath + evidence.conversionId + "/", api + "jobs/" + evidence.pptJob + "/progress/"]) {
      const denied = await other.request.get(origin + target, { headers: { ...tenantHeaders, Authorization: "Bearer " + tokens.access } });
      assert.ok([403, 404].includes(denied.status()), "student must be denied this teacher's result");
    }
    await passed("student-denied-teacher-conversion-and-ppt-result");
  } finally {
    await other.close();
  }
  await passed("invalid-input-recovered-and-real-pptx-downloaded-after-reload");
} catch (error) {
  console.error(String(error.message).replace(/https?:\/\/[^\s'"]+/g, "[URL]").slice(0, 1400));
  process.exitCode = 1;
} finally {
  await save();
  await browser.close();
}
