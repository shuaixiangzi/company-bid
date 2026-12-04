// Run against a dedicated loopback API/Worker in offline mode with a test superadmin.
// Set BROWSER_BASE, BROWSER_ROOT, BROWSER_USER, BROWSER_PASSWORD, and BROWSER_CANARY.
// BROWSER_ROOT/inputs holds the synthetic PDFs, DOCX, and PNG named below.
// Set BROWSER_PLAYWRIGHT for a separate Playwright install or BROWSER_SUITE=review for the review-only check.
// Set BROWSER_SUITE=tender-attachments for the multi-tender selection and N2 check.
// Set BROWSER_PERSONNEL_SCHEMA_CHECK=1 to add a mocked personnel questionnaire UI check.
const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require(process.env.BROWSER_PLAYWRIGHT || 'playwright');

const base = process.env.BROWSER_BASE;
const root = process.env.BROWSER_ROOT;
const canary = process.env.BROWSER_CANARY;
const reviewOnly = process.env.BROWSER_SUITE === 'review';
const projectPattern = /\/app\/projects\/[a-f0-9]{32}$/;
const runPattern = /\/app\/projects\/[a-f0-9]{32}\/runs\/[a-f0-9]{32}$/;
const nodeNames = ['N0', 'N1', 'N2', 'N3', 'N4', 'N5', 'N6'];
const result = { result: 'failed', checkpoints: [], page_errors: [], console_errors: [], blocked_browser_requests: [] };

assert.match(base || '', /^http:\/\/127\.0\.0\.1:\d+$/, 'BROWSER_BASE must identify the isolated loopback API');
assert.ok(root && canary && process.env.BROWSER_USER && process.env.BROWSER_PASSWORD, 'Browser fixture settings are required');

function file(name) {
  return path.join(root, 'inputs', name);
}

async function responseJSON(response, expected = 200) {
  const status = response.status();
  assert.equal(status, expected, `${status} ${new URL(response.url()).pathname}: ${await response.text()}`);
  return response.json();
}

async function get(page, route) {
  return responseJSON(await page.request.get(base + route));
}

async function watchPost(page, route, act, expected = 201) {
  const waiting = page.waitForResponse(response => response.request().method() === 'POST' &&
    new URL(response.url()).pathname === route);
  await act();
  const response = await waiting;
  return { payload: response.request().postDataJSON(), result: await responseJSON(response, expected) };
}

async function openAdvancedOptions(page) {
  const toggle = page.getByTestId('toggle-advanced-options');
  await toggle.waitFor();
  if ((await toggle.getAttribute('aria-expanded')) !== 'true') {
    await toggle.click();
  }
}

async function project(page, name) {
  await page.goto(base + '/app/projects');
  await page.getByRole('button', { name: '新建标书项目', exact: true }).click();
  await page.getByLabel('项目名称 *').fill(name);
  const { result: created } = await watchPost(page, '/projects', () => page.getByRole('button', { name: '创建并进入工作区' }).click());
  await page.waitForURL(projectPattern);
  assert.equal(new URL(page.url()).pathname, '/app/projects/' + created.project_id);
  await openAdvancedOptions(page);
  const backend = page.getByLabel('执行方式');
  await backend.waitFor();
  assert.equal(await backend.inputValue(), 'deepseek');
  await backend.selectOption('offline');
  assert.equal(await backend.inputValue(), 'offline');
  await page.locator('input[name="pipeline"][value="automatic"]').check();
  return '/projects/' + created.project_id;
}

async function upload(page, route, filename, supplement = false) {
  const selector = supplement ? 'input[name="supplement-files"]' : 'input[name="tender-files"]';
  const waiting = page.waitForResponse(response => response.request().method() === 'POST' &&
    new URL(response.url()).pathname === route + '/inputs');
  const input = page.locator(selector + ':enabled');
  await input.waitFor({ state: 'attached' });
  await input.setInputFiles(file(filename));
  const uploaded = await responseJSON(await waiting, 201);
  await page.getByText(filename, { exact: true }).waitFor();
  assert.equal(uploaded.purpose, supplement ? 'supplement' : 'tender');
  return uploaded.input_id;
}

function checkbox(page, inputId) {
  return page.locator(`input[name="selected-supplements"][value="${inputId}"]`);
}

async function start(page, route, main) {
  const created = await watchPost(page, route + '/runs', () => page.getByTestId('start-run-btn').click());
  await page.waitForURL(runPattern);
  assert.equal(created.payload.tender_input_id, main);
  assert.equal(new URL(page.url()).pathname, '/app' + route + '/runs/' + created.result.run_id);
  return { ...created, runRoute: route + '/runs/' + created.result.run_id };
}

async function status(page, route, expected, minimumRevision = -1) {
  let detail;
  for (let i = 0; i < 125; i += 1) {
    detail = await get(page, route);
    if (detail.status === expected && detail.revision >= minimumRevision) return detail;
    if (expected !== 'failed' && detail.status === 'failed') {
      throw new Error(`Unexpected ${detail.status} at ${detail.current_node}: ${detail.error_code}`);
    }
    await new Promise(resolve => setTimeout(resolve, 300));
  }
  throw new Error(`Expected ${expected}, observed ${detail.status} at ${detail.current_node} (${detail.error_code})`);
}

async function screenshot(page, screenshotName) {
  await page.screenshot({ path: path.join(root, screenshotName + '.png'), fullPage: true });
}

async function verifyPersonnelDraft(page, parentRunRoute, parentRunId, form) {
  const qualification = 'personnel_qualification_manager';
  const scoring = 'personnel_scoring_site_staff';
  const fields = { name: '姓名', employer: '用工主体', paid_month: '凭证载明的缴费月份（YYYY-MM）',
    payment_source_ref: '社保缴费证明来源编号' };
  const proof = { kind: 'attachment', source_ref: 'proof-a', title: '已冻结凭证', locator: '第 1 页' };
  const registration = { ...proof, kind: 'reviewed_registration', source_ref: 'registration', title: '参保登记页' };
  const questions = [
    { key: qualification, label: '资格项目经理', status: 'unresolved', conditions: { required_people: 1 },
      evidence_refs: [proof, registration], answer_fields: { people: [{ ...fields, employment_status: ['employee', 'retired_rehire'] }] },
      conditional_answer_fields: [{ depends_on: { field: 'employment_status', value: 'retired_rehire' },
        fields: { retirement_proof_source_ref: '退休证明来源编号' } }] },
    { key: scoring, label: '评分现场工作人员', status: 'unresolved', answer_fields: { people: [fields] } },
    { key: 'personnel_scoring_technical_lead', label: '评分技术负责人', status: 'unresolved',
      conditions: { source_item_status: 'pending_review' } },
  ];
  const questionsURL = base + parentRunRoute + '/pre-writing-questions';
  const submissionURL = base + parentRunRoute + '/pre-writing-answers';
  const getQuestions = route => route.fulfill({ json: { ...form, questions } });
  const catchSubmission = route => route.fulfill({ status: 201, json: { run_id: parentRunId } });
  await page.route(questionsURL, getQuestions);
  await page.route(submissionURL, catchSubmission);
  try {
    await page.reload();
    const manager = page.locator(`[data-personnel-role="${qualification}"]`);
    await manager.getByLabel('姓名').fill('试验经办甲');
    assert.equal(await manager.getByRole('button', { name: '添加人员' }).count(), 0);
    await manager.getByLabel('用工情形').selectOption('retired_rehire');
    const retiredProof = manager.getByLabel('退休证明来源编号');
    assert.equal(await retiredProof.locator('option[value="registration"]').count(), 0);
    await retiredProof.selectOption('proof-a');
    await manager.getByLabel('用工情形').selectOption('employee');
    assert.equal(await retiredProof.count(), 0);

    const team = page.locator(`[data-personnel-role="${scoring}"]`);
    await team.getByRole('button', { name: '添加人员' }).click();
    await team.getByLabel('姓名').nth(0).fill('试验经办乙');
    await team.getByLabel('凭证载明的缴费月份（YYYY-MM）').nth(0).fill('2026-11');
    await team.getByLabel('用工主体').nth(1).fill('测试用工单位');
    const pending = page.locator('.question-box').filter({ hasText: '评分技术负责人' });
    await pending.getByText('招标原件中的岗位条件待核，请在待补清单中处理。').waitFor();
    assert.equal(await pending.locator('input, select').count(), 0);

    const submitted = await watchPost(page, parentRunRoute + '/pre-writing-answers',
      () => page.getByTestId('prewrite-submit-btn').click());
    assert.deepEqual(submitted.payload.answers, {
      [qualification]: { people: [{ name: '试验经办甲', employment_status: 'employee' }] },
      [scoring]: { people: [{ name: '试验经办乙', paid_month: '2026-11' }, { employer: '测试用工单位' }] },
    });
  } finally {
    await page.unroute(questionsURL, getQuestions);
    await page.unroute(submissionURL, catchSubmission);
  }
  await page.reload();
  await page.getByTestId('prewrite-submit-btn').waitFor();
}

function finishBrowserCheck() {
  assert.deepEqual(result.page_errors, []);
  assert.deepEqual(result.blocked_browser_requests, []);
  assert.deepEqual(result.console_errors.filter(error => !error.url.endsWith('/auth/me')), []);
  result.result = 'passed';
}

async function delivered(page, route, group, detail) {
  assert.equal(detail.status, 'succeeded');
  assert.equal(detail.generation_mode, 'offline_deterministic');
  assert.deepEqual(detail.node_timeline.map(node => [node.node_key, node.status]),
    nodeNames.map(key => [key, 'succeeded']));
  await page.getByRole('heading', { name: 'L1 经办人必办总览预览' }).waitFor();
  const stepper = page.locator('.step-card');
  assert.equal(await page.locator('.step-card.succeeded').count(), 7);
  assert.deepEqual((await stepper.locator('.step-key > .mono').allTextContents()).map(value => value.trim()), nodeNames);
  const classes = await page.locator('.step-card.succeeded').evaluateAll(nodes => nodes.map(node => getComputedStyle(node).borderTopColor));
  assert.equal(new Set(classes).size, 1);
  assert.equal(classes.length, 7);
  assert.equal(classes[0], 'rgb(183, 223, 201)');
  assert.ok(detail.l1_summary.sections.length);
  assert.equal(await page.getByTestId('download-artifact-link').count(), 3);
  const directory = path.join(root, 'downloads', group);
  await fs.mkdir(directory, { recursive: true });
  const downloaded = [];
  for (const summary of detail.l1_summary.files) {
    const waiting = page.waitForEvent('download');
    await page.getByRole('link', { name: `下载 ${summary.filename}`, exact: true }).click();
    const download = await waiting;
    assert.equal(download.suggestedFilename(), summary.filename);
    const local = path.join(directory, summary.filename);
    await download.saveAs(local);
    const bytes = await fs.readFile(local);
    assert.equal(bytes.length, summary.size_bytes);
    assert.ok(bytes.length > 0);
    assert.equal(createHash('sha256').update(bytes).digest('hex'), summary.sha256);
    downloaded.push({ name: summary.filename, bytes: bytes.length, sha256: summary.sha256 });
  }
  await screenshot(page, group + '-published-l1');
  return { run: route, nodes: detail.node_timeline.map(node => ({ key: node.node_key, status: node.status, reused: node.reused })),
    l1_sections: detail.l1_summary.sections.length, green_status_cards: 7, status_border: classes[0], downloaded };
}

async function main() {
  const browser = await chromium.launch({ headless: true });
  try {
    const context = await browser.newContext({ acceptDownloads: true, viewport: { width: 1280, height: 880 },
      extraHTTPHeaders: { Origin: base } });
    await context.route('**/*', route => {
      if (new URL(route.request().url()).origin === base) return route.continue();
      result.blocked_browser_requests.push(new URL(route.request().url()).origin);
      return route.abort();
    });
    const page = await context.newPage();
    page.setDefaultTimeout(12000);
    page.on('pageerror', error => result.page_errors.push(error.message));
    page.on('console', message => {
      if (message.type() === 'error') result.console_errors.push({ text: message.text(), url: message.location().url });
    });
    try {
      await page.goto(base + '/app/login');
      await page.getByLabel('用户名').fill(process.env.BROWSER_USER);
      await page.getByLabel('密码').fill(process.env.BROWSER_PASSWORD);
      await watchPost(page, '/auth/login', () => page.getByRole('button', { name: '登录工作台' }).click(), 200);
      await page.waitForURL('**/app/projects');
      result.checkpoints.push('admin_browser_login');

      if (process.env.BROWSER_SUITE === 'tender-attachments') {
        const workspace = await project(page, '离线验收·招标附件');
        const main = await upload(page, workspace, 'tender.pdf');
        const first = await upload(page, workspace, 'review.pdf');
        const second = await upload(page, workspace, 'supplement-unselected.docx');
        const selectedMain = id => page.locator(`input[name="selected-tender"][value="${id}"]`);
        const selectedAnnex = id => page.locator(`input[name="selected-tender-attachments"][value="${id}"]`);
        assert.equal(await selectedMain(main).isChecked(), true);
        assert.equal(await selectedAnnex(main).isDisabled(), true);
        assert.equal(await selectedAnnex(first).isChecked(), false);
        assert.equal(await selectedAnnex(second).isChecked(), false);
        await page.reload();
        await selectedMain(main).waitFor();
        await openAdvancedOptions(page);
        await page.locator('input[name="pipeline"][value="automatic"]').check();
        assert.equal(await page.locator('input[name="selected-tender"]:checked').count(), 0);
        assert.equal(await page.getByTestId('start-run-btn').isDisabled(), true);
        await selectedMain(main).check();
        await selectedAnnex(first).check();
        await selectedMain(first).check();
        assert.equal(await selectedAnnex(first).isChecked(), false);
        await selectedMain(main).check();
        await selectedAnnex(second).check();
        await selectedAnnex(first).check();
        await page.getByTestId('stop-after-node').selectOption('N2');
        await screenshot(page, 'tender-attachments-selected');
        const tender = await start(page, workspace, main);
        assert.deepEqual(tender.payload.tender_attachment_input_ids, [first, second]);
        assert.deepEqual(tender.payload.supplement_input_ids, []);
        const paused = await status(page, tender.runRoute, 'paused_debug');
        assert.equal(paused.current_node, 'N3');
        result.tender_attachments = { run: tender.runRoute, main, attachments: [first, second] };
        result.checkpoints.push('tender_attachments_read_in_selected_order');
        finishBrowserCheck();
        return;
      }

      if (!reviewOnly) {
        const auto = await project(page, '离线验收·全自动制作');
        const autoMain = await upload(page, auto, 'tender.pdf');
        const selected = await upload(page, auto, 'supplement-a.pdf', true);
        const ignored = await upload(page, auto, 'supplement-unselected.docx', true);
        assert.equal(await checkbox(page, selected).isChecked(), false);
        assert.equal(await checkbox(page, ignored).isChecked(), false);
        await checkbox(page, selected).check();
        await screenshot(page, 'automatic-supplement-selection');
        const autoRun = await start(page, auto, autoMain);
        assert.deepEqual(autoRun.payload.supplement_input_ids, [selected]);
        assert.equal(autoRun.payload.pause_before_writing, false);
        const autoStatus = await status(page, autoRun.runRoute, 'succeeded');
        result.automatic = await delivered(page, autoRun.runRoute, 'automatic', autoStatus);
        result.automatic.main_input = autoMain;
        result.automatic.supplement_selection = { default_unchecked: 2, included: selected, excluded: ignored };
        result.checkpoints.push('full_automatic_generation');
        await page.goto(base + '/app/projects');
        const projectRow = page.getByRole('row').filter({ hasText: '离线验收·全自动制作' });
        await projectRow.getByText('已有出稿版本', { exact: true }).waitFor();
        assert.doesNotMatch(await projectRow.innerText(), /with_runs|without_runs/);
        const latest = projectRow.getByRole('link', { name: '最新交付', exact: true });
        assert.equal(await latest.getAttribute('href'), '/app' + autoRun.runRoute);
        await latest.click();
        await page.waitForURL(base + '/app' + autoRun.runRoute);
        await page.getByRole('heading', { name: 'L1 经办人必办总览预览' }).waitFor();
        result.checkpoints.push('latest_release_from_workspace_list');
      }

      const review = await project(page, '离线验收·写标前核对');
      const reviewMain = await upload(page, review, 'review.pdf');
      const reviewIgnored = await upload(page, review, 'supplement-unselected.docx', true);
      assert.equal(await checkbox(page, reviewIgnored).isChecked(), false);
      await page.getByLabel(/写标前核对项目信息/).check();
      const reviewed = await start(page, review, reviewMain);
      assert.deepEqual(reviewed.payload.supplement_input_ids, []);
      assert.equal(reviewed.payload.pause_before_writing, true);
      const pause = await status(page, reviewed.runRoute, 'paused_debug');
      assert.equal(pause.current_node, 'N4');
      assert.equal(pause.pause_reason, 'pre_writing_review');
      assert.equal(pause.cursor, 4);
      assert.deepEqual(await get(page, reviewed.runRoute + '/artifacts'), []);
      const questions = await get(page, reviewed.runRoute + '/pre-writing-questions');
      result.review_questions = questions.questions.map(question => question.key);
      assert.ok(result.review_questions.includes('payment_evidence'), JSON.stringify(result.review_questions));
      await page.getByRole('heading', { name: /写标前项目信息核对/ }).waitFor();
      await page.getByRole('link', { name: '超管调试台', exact: true }).last().click();
      const openReview = page.getByRole('link', { name: '前往写标前核对' });
      await openReview.waitFor();
      assert.equal(await page.getByRole('button', { name: '断点续跑', exact: true }).isEnabled(), false);
      assert.equal(await page.getByRole('button', { name: /单步运行至/ }).isEnabled(), false);
      await screenshot(page, 'review-debug-commands');
      await openReview.click();
      await page.getByTestId('prewrite-submit-btn').waitFor();
      if (process.env.BROWSER_PERSONNEL_SCHEMA_CHECK === '1') {
        await verifyPersonnelDraft(page, reviewed.runRoute, reviewed.result.run_id, questions);
        result.checkpoints.push('mocked_personnel_questionnaire_fields_and_payload');
      }
      const deadline = page.locator('.question-box').filter({ hasText: '响应文件正式递交截止时间' });
      await deadline.getByText('2026-12-20 09:30:00（北京时间）', { exact: true }).waitFor();
      assert.equal(await deadline.locator('input').count(), 0);
      result.checkpoints.push('frozen_deadline_displayed_readonly');

      const manager = page.getByPlaceholder(/请输入.*负责.*（留空则保留待补）/);
      if (await manager.count()) await manager.fill('测试经办人');
      const employer = page.getByPlaceholder(/请输入.*用工.*（留空则保留待补）/);
      if (await employer.count()) await employer.fill('测试用工单位');
      const signer = page.getByRole('radio', { name: '法定代表人签署', exact: true });
      if (await signer.count()) await signer.check();
      const proofUpload = page.waitForResponse(response => response.request().method() === 'POST' &&
        new URL(response.url()).pathname === review + '/inputs');
      await page.locator('.prewrite-card input[type=file]').setInputFiles(file('private-proof.png'));
      const proof = await responseJSON(await proofUpload, 201);
      assert.equal(proof.purpose, 'supplement');
      await page.getByLabel('凭证缴费人').waitFor();
      await page.getByTestId('prewrite-submit-btn').click();
      await page.getByRole('alert').filter({ hasText: '请填写凭证上的缴费人、缴费单位和实际缴费日期。' }).waitFor();
      assert.equal((await get(page, review + '/runs')).length, 1);
      await page.getByLabel('凭证缴费人').fill('测试经办人');
      await page.getByLabel('凭证缴费单位').fill('测试用工单位');
      await page.getByLabel('凭证实际缴费日期').fill('2026-11-21');
      await screenshot(page, 'review-private-proof-form');
      const child = await watchPost(page, reviewed.runRoute + '/pre-writing-answers',
        () => page.getByTestId('prewrite-submit-btn').click());
      assert.deepEqual(child.payload.answers.payment_evidence, { person_name: '测试经办人', employer: '测试用工单位',
        paid_on: '2026-11-21', source_ref: 'supplied_payment_proof' });
      assert.equal(child.payload.answers.deadline, undefined);
      assert.equal(child.payload.payment_proof_input_id, proof.input_id);
      assert.equal(child.result.parent_run_id, reviewed.result.run_id);
      assert.equal(child.result.fork_from_node, 'N4');
      const childRoute = review + '/runs/' + child.result.run_id;
      await page.waitForURL(base + '/app' + childRoute);
      const childStatus = await status(page, childRoute, 'succeeded');
      assert.deepEqual(childStatus.node_timeline.map(node => node.reused), [true, true, true, true, false, false, false]);
      assert.equal((await get(page, reviewed.runRoute)).status, 'paused_debug');
      result.review = await delivered(page, childRoute, 'review', childStatus);
      result.review.parent_run = reviewed.runRoute;
      result.review.main_input = reviewMain;
      result.review.private_proof = proof.input_id;
      result.review.supplements_sent = [];
      result.checkpoints.push('review_n3_pause_and_confirmed_child');
      if (reviewOnly) {
        finishBrowserCheck();
        return;
      }

      const failedProject = await project(page, '离线验收·失败断点');
      const badMain = await upload(page, failedProject, 'failing-scan.pdf');
      const failedRun = await start(page, failedProject, badMain);
      const failed = await status(page, failedRun.runRoute, 'failed');
      assert.equal(failed.current_node, 'N1');
      assert.match(failed.error_code, /OCR/);
      const failedButton = page.getByTestId('resume-run-btn');
      await failedButton.waitFor();
      await screenshot(page, 'failed-resume-before');
      const retried = await watchPost(page, failedRun.runRoute + '/resume', () => failedButton.click(), 200);
      assert.equal(retried.result.run_id, failed.run_id);
      const refused = await status(page, failedRun.runRoute, 'failed', retried.result.revision + 1);
      assert.equal(refused.error_code, 'OCR_PURCHASE_ALREADY_RESERVED');
      assert.deepEqual(await get(page, failedRun.runRoute + '/artifacts'), []);
      await page.goto(base + '/app/debug/' + failedProject.slice('/projects/'.length) + '/' + failed.run_id);
      await page.getByRole('heading', { name: /节点与 Unit 尝试明细/ }).waitFor();
      const diag = await get(page, failedRun.runRoute + '/diagnostics');
      assert.equal(diag.node_checkpoints.length, 1);
      assert.equal(diag.node_checkpoints[0].node_key, 'N0');
      assert.equal(diag.job_attempts.length, 2);
      assert.ok(diag.job_attempts.every(attempt => attempt.trace_id));
      assert.ok(diag.node_attempts.some(attempt => attempt.error_code === failed.error_code));
      const diagnosticJson = JSON.stringify(diag);
      for (const marker of [canary, 'offline-only-local-token', process.env.BROWSER_PASSWORD, 'supplied_payment_proof']) {
        assert.ok(!diagnosticJson.includes(marker));
        assert.ok(!(await page.locator('body').innerText()).includes(marker));
      }
      await screenshot(page, 'failed-debug-redacted-timeline');
      await page.getByRole('button', { name: /外部调用与费用账本/ }).click();
      assert.equal(diag.provider_call_attempts.filter(call => call.call_kind === 'ocr').length, 1);
      assert.ok(diag.provider_call_attempts.every(call => call.simulated));
      await screenshot(page, 'failed-debug-offline-call-ledger');
      result.failed_resume = { run: failedRun.runRoute, error: failed.error_code, resume_error: refused.error_code,
        worker_attempts: diag.job_attempts.length, ocr_attempts: 1, checkpoints: diag.node_checkpoints.map(node => node.node_key),
        redacted: true, renewed_state: refused.status };
      result.checkpoints.push('failed_run_same_id_resume_and_redacted_timeline');

      const pauseProject = await project(page, '离线验收·调试暂停续跑');
      const pauseMain = await upload(page, pauseProject, 'tender.pdf');
      await page.getByTestId('stop-after-node').selectOption('N1');
      const debugRun = await start(page, pauseProject, pauseMain);
      assert.equal(debugRun.payload.stop_after_node, 'N1');
      const debugRoute = debugRun.runRoute;
      const pausedDebug = await status(page, debugRoute, 'paused_debug');
      assert.equal(pausedDebug.current_node, 'N2');
      assert.deepEqual(await get(page, debugRoute + '/artifacts'), []);
      await page.goto(base + '/app/debug/' + pauseProject.slice('/projects/'.length) + '/' + debugRun.result.run_id);
      const continueDebug = page.getByRole('button', { name: '断点续跑', exact: true });
      await continueDebug.waitFor();
      assert.equal(await continueDebug.isEnabled(), true);
      await screenshot(page, 'debug-paused-resume');
      const continued = await watchPost(page, debugRoute + '/resume', () => continueDebug.click(), 200);
      assert.equal(continued.result.run_id, debugRun.result.run_id);
      const finalDebug = await status(page, debugRoute, 'succeeded');
      assert.equal(finalDebug.cursor, 7);
      const debugDiag = await get(page, debugRoute + '/diagnostics');
      assert.equal(debugDiag.job_attempts.length, 2);
      assert.deepEqual(debugDiag.node_checkpoints.map(node => node.node_key), nodeNames);
      const nodeAttempt = key => debugDiag.node_attempts.find(attempt => attempt.node_key === key && !attempt.unit_id);
      assert.equal(nodeAttempt('N1').fencing_token, debugDiag.job_attempts[0].fencing_token);
      assert.equal(nodeAttempt('N2').fencing_token, debugDiag.job_attempts[1].fencing_token);
      await page.reload();
      await page.getByRole('heading', { name: /节点与 Unit 尝试明细/ }).waitFor();
      await screenshot(page, 'debug-after-same-run-success');
      result.paused_resume = { run: debugRoute, paused_cursor: 2, finished_cursor: 7, same_run: true,
        worker_attempts: debugDiag.job_attempts.length, final_status: finalDebug.status };
      result.checkpoints.push('paused_debug_same_id_resume_success');
      finishBrowserCheck();
    } catch (error) {
      result.error = error.stack;
      await screenshot(page, 'failure').catch(() => {});
      throw error;
    }
  } finally {
    await browser.close();
    await fs.writeFile(path.join(root, 'acceptance.json'), JSON.stringify(result, null, 2) + '\n');
  }
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
