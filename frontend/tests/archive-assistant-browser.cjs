// Run against an isolated loopback API with COMPANY_BID_PLATFORM_BACKEND=offline.
// BROWSER_ROOT/inputs contains the synthetic intake PNG and two-table reference DOCX.
// Seed the two active performance groups named below with independent PNG originals.
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require(process.env.BROWSER_PLAYWRIGHT || 'playwright');

const base = process.env.BROWSER_BASE;
const root = process.env.BROWSER_ROOT;
const member = process.env.BROWSER_USER;
const memberPassword = process.env.BROWSER_PASSWORD;
const admin = process.env.BROWSER_ADMIN;
const adminPassword = process.env.BROWSER_ADMIN_PASSWORD;
const company = '/company';
const assistant = company + '/assistant';
const sessions = assistant + '/intake/sessions';
const firstTitle = '北线巡检';
const secondTitle = '南线巡检';
const report = { result: 'failed', checkpoints: [], blocked_requests: [], page_errors: [], downloads: [] };

assert.match(base || '', /^http:\/\/127\.0\.0\.1:\d+$/, 'BROWSER_BASE must be an isolated loopback API');
assert.ok(root && member && memberPassword && admin && adminPassword, 'Browser fixture settings are required');

function waitResponse(page, route, method = 'POST') {
  return page.waitForResponse(response => new URL(response.url()).pathname === route && response.request().method() === method);
}

async function json(response, expected = 200) {
  assert.equal(response.status(), expected, `${response.url()} returned ${response.status()}: ${await response.text()}`);
  return response.json();
}

async function login(browser, username, password) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, extraHTTPHeaders: { Origin: base } });
  await context.route('**/*', route => {
    const origin = new URL(route.request().url()).origin;
    if (origin === base) return route.continue();
    report.blocked_requests.push(origin);
    return route.abort();
  });
  const page = await context.newPage();
  page.on('pageerror', error => report.page_errors.push(error.message));
  await page.goto(base + '/app/company');
  await page.getByLabel('用户名').fill(username);
  await page.getByLabel('密码').fill(password);
  const accepted = waitResponse(page, '/auth/login');
  await page.getByRole('button', { name: '登录工作台' }).click();
  await json(await accepted);
  await page.waitForURL(base + '/app/company');
  await page.getByRole('heading', { name: '公司档案中心', exact: true }).waitFor();
  return page;
}

async function intake(page) {
  const analyzeRequests = [];
  page.on('request', request => {
    if (new URL(request.url()).pathname.endsWith('/analyze')) analyzeRequests.push(request.postDataJSON());
  });
  const panel = page.getByRole('tabpanel', { name: '成套资料辅助录入' });
  await panel.getByLabel('成套资料文件').setInputFiles(path.join(root, 'inputs', '张测试-社会保险缴费证明.png'));
  await panel.getByLabel('录入备注（选填）').fill('请归入人员资料');
  const preflight = waitResponse(page, sessions);
  await panel.getByRole('button', { name: '拆包并检查扫描页' }).click();
  const session = await json(await preflight, 201);
  const quote = panel.getByTestId('archive-ocr-quote');
  await quote.waitFor();
  assert.match(await quote.innerText(), /发现 1 页扫描页，预计 OCR 费用约 ¥0\.0015/);
  assert.equal(session.pending_ocr_pages, 1);
  assert.equal(session.requires_ocr_confirmation, true);
  assert.equal(analyzeRequests.length, 0);
  await page.screenshot({ path: path.join(root, 'intake-ocr-consent.png'), fullPage: true });
  report.checkpoints.push('ocr_quote_without_automatic_analysis');

  const analyze = waitResponse(page, `${sessions}/${session.session_id}/analyze`);
  await panel.getByRole('button', { name: '确认开始识别', exact: true }).click();
  const draft = await json(await analyze);
  assert.deepEqual(analyzeRequests, [{ confirm_ocr: true, instruction: '请归入人员资料' }]);
  assert.equal(draft.groups.length, 1);
  assert.equal(draft.ocr_summary.ocr_calls, 0);
  assert.equal(draft.groups[0].items[0].ocr_status, 'simulated');
  report.intake_ocr = { calls: draft.ocr_summary.ocr_calls, page_status: draft.groups[0].items[0].ocr_status };
  const group = panel.getByTestId('archive-intake-group');
  await group.waitFor();
  assert.equal(await group.getByLabel('入库方式').inputValue(), 'create_new');
  assert.equal(await group.getByLabel('套包分类').inputValue(), 'personnel_social_security');
  const item = group.getByTestId('archive-intake-item');
  const image = item.getByRole('img', { name: /原件预览/ });
  await image.waitFor();
  await page.waitForFunction(img => img.complete && img.naturalWidth > 0, await image.elementHandle());
  const imageUrl = await image.getAttribute('src');
  const imageResponse = await page.request.get(base + imageUrl);
  assert.equal(imageResponse.status(), 200);
  assert.equal(imageResponse.headers()['x-content-type-options'], 'nosniff');
  await group.getByLabel('套包名称').fill('Edge 测试人员套包');
  await item.getByLabel('资料名称').fill('人工核对社保证明');
  await item.getByLabel('页面角色').selectOption('社保证明');
  await item.getByLabel('人员姓名').fill('张测试');
  await item.getByLabel('生效日期').fill('2026-11-01');
  await item.getByLabel('收录本页').uncheck();
  assert.equal(await panel.getByRole('button', { name: '确认写入档案库' }).isDisabled(), true);
  await item.getByLabel('收录本页').check();
  assert.equal(await panel.getByLabel('我已对照原件核验所填事实').isChecked(), false);
  await page.screenshot({ path: path.join(root, 'intake-draft.png'), fullPage: true });
  report.checkpoints.push('offline_draft_preview_and_member_review');

  const committed = waitResponse(page, `${sessions}/${session.session_id}/commit`);
  const refreshed = waitResponse(page, company + '/materials', 'GET');
  await panel.getByRole('button', { name: '确认写入档案库' }).click();
  const commit = await committed;
  const receipt = await json(commit);
  const payload = commit.request().postDataJSON();
  assert.equal(payload.mark_human_verified, false);
  assert.deepEqual(payload.groups[0].deactivate_material_ids, []);
  assert.equal(payload.groups[0].group_title, 'Edge 测试人员套包');
  assert.equal(payload.groups[0].items[0].structured_facts.person_name, '张测试');
  assert.equal(payload.groups[0].items[0].page_role, '社保证明');
  assert.equal(payload.groups[0].items[0].valid_from, '2026-11-01');
  assert.equal(receipt.created_count, 1);
  const materials = await json(await refreshed);
  assert.ok(materials.some(material => material.name === '人工核对社保证明'));
  await panel.getByTestId('archive-intake-receipt').getByText(/新增 1 份/).waitFor();
  report.checkpoints.push('member_commits_edited_draft_and_archive_refreshes');
}

async function saveWord(page, panel, filename, expected) {
  const response = waitResponse(page, assistant + '/export/docx');
  const waiting = page.waitForEvent('download');
  await panel.getByRole('button', { name: '生成并下载 Word' }).click();
  const rpc = await response;
  assert.equal(rpc.status(), 200, rpc.ok() ? undefined : await rpc.text());
  assert.match(rpc.headers()['content-type'], /application\/vnd\.openxmlformats-officedocument\.wordprocessingml\.document/);
  assert.match(rpc.headers()['content-disposition'], /filename\*=UTF-8''/i);
  const payload = rpc.request().postDataJSON();
  for (const [key, value] of Object.entries(expected)) assert.deepEqual(payload[key], value, key);
  const downloaded = await waiting;
  assert.equal(downloaded.suggestedFilename(), filename);
  const filePath = path.join(root, filename);
  await downloaded.saveAs(filePath);
  const data = await fs.readFile(filePath);
  assert.equal(data.subarray(0, 4).toString('hex'), '504b0304');
  report.downloads.push({ filename, bytes: data.length, mode: payload.mode });
  await panel.getByRole('status').filter({ hasText: `已生成 ${filename}` }).waitFor();
  return payload;
}

async function searchAndExport(page) {
  await page.getByRole('tab', { name: '查资料与导 Word' }).click();
  const panel = page.getByRole('tabpanel', { name: '查资料与导 Word' });
  await panel.getByRole('button', { name: '近五年巡检业绩', exact: true }).click();
  assert.equal(await panel.getByRole('searchbox').inputValue(), '近五年巡检业绩');
  await panel.getByRole('searchbox').fill('巡检业绩');
  const found = waitResponse(page, assistant + '/search');
  await panel.getByRole('button', { name: '搜索档案' }).click();
  const result = await json(await found);
  assert.equal(result.total_matched, 2);
  await panel.getByTestId('archive-interpreted-plan').getByText(/巡检/).first().waitFor();
  const first = panel.getByTestId('archive-search-match').filter({ hasText: firstTitle });
  const second = panel.getByTestId('archive-search-match').filter({ hasText: secondTitle });
  assert.match(await first.innerText(), /缺件.*签章/s);
  assert.match(await second.innerText(), /合同金额（万元）\s*55/);
  report.checkpoints.push('search_with_interpreted_plan_and_honest_gaps');

  const firstGroup = result.matches.find(group => group.title === firstTitle);
  const secondGroup = result.matches.find(group => group.title === secondTitle);
  const original = firstGroup.materials[0];
  const detail = waitResponse(page, `${company}/materials/${original.material_id}`, 'GET');
  await first.getByRole('button', { name: firstTitle, exact: true }).click();
  await json(await detail);
  const dialog = page.locator('.modal-panel').filter({ hasText: `${original.name}（v1）` });
  const preview = dialog.getByRole('img', { name: original.name });
  await preview.waitFor();
  assert.equal(await preview.getAttribute('src'), original.file_url);
  assert.equal((await page.request.get(base + original.file_url)).status(), 200);
  await dialog.getByRole('button', { name: '关闭', exact: true }).click();
  await first.getByRole('button', { name: original.name, exact: true }).click();
  const imageDialog = page.locator('.modal-panel').filter({
    has: page.getByRole('heading', { name: original.name, exact: true }),
  });
  const originalImage = imageDialog.getByRole('img', { name: original.name });
  await originalImage.waitFor();
  assert.equal(await originalImage.getAttribute('src'), original.file_url);
  await imageDialog.getByRole('button', { name: '关闭', exact: true }).click();
  report.checkpoints.push('bundle_and_file_open_existing_original_preview');

  await first.getByRole('checkbox', { name: `选用 ${firstTitle}` }).check();
  await second.getByRole('checkbox', { name: `选用 ${secondTitle}` }).check();
  await panel.getByRole('button', { name: `上移 ${secondTitle}` }).click();
  const sequence = panel.getByRole('list', { name: '导出套包顺序' }).getByRole('listitem');
  assert.match(await sequence.first().innerText(), new RegExp(secondTitle));
  const groupKeys = [secondGroup.group_key, firstGroup.group_key];
  await panel.getByLabel('Word 文件名').fill('巡检资料默认');
  await panel.getByLabel('附图方式').selectOption('key_pages');
  await saveWord(page, panel, '巡检资料默认.docx', { mode: 'default', group_keys: groupKeys, attachment_mode: 'key_pages' });
  report.checkpoints.push('reordered_default_word_download');

  await panel.getByRole('radio', { name: '参考格式 .docx' }).check();
  assert.equal(await panel.getByRole('button', { name: '生成并下载 Word' }).isDisabled(), true);
  await panel.getByLabel('参考格式文件').setInputFiles(path.join(root, 'inputs', 'reference.docx'));
  const inspect = waitResponse(page, assistant + '/export/inspect-template');
  await panel.getByRole('button', { name: '解析参考表格' }).click();
  const inspected = await json(await inspect);
  assert.equal(inspected.tables.length, 2);
  await panel.getByLabel('目标表格').selectOption('1');
  const map = panel.getByTestId('archive-column-mappings');
  assert.equal(await map.getByLabel('项目名称，第 2 列映射').inputValue(), 'title');
  await map.getByLabel('自定义，第 3 列映射').selectOption('blank_pending');
  await panel.getByLabel('Word 文件名').fill('巡检资料参考');
  await panel.getByLabel('附图方式').selectOption('none');
  await page.screenshot({ path: path.join(root, 'search-and-template.png'), fullPage: true });
  const payload = await saveWord(page, panel, '巡检资料参考.docx', {
    mode: 'template', template_id: inspected.template_id, table_index: 1, group_keys: groupKeys,
  });
  assert.deepEqual(payload.column_mappings, ['seq', 'title', 'blank_pending']);
  report.checkpoints.push('reference_table_selection_mapping_and_word_download');
}

async function main() {
  const browser = await chromium.launch({ headless: true });
  let memberPage;
  try {
    memberPage = await login(browser, member, memberPassword);
    const entry = memberPage.getByRole('button', { name: '档案智能助手', exact: true });
    assert.equal(await memberPage.getByTestId('upload-material-btn').count(), 0);
    await entry.click();
    assert.equal(await entry.getAttribute('aria-expanded'), 'true');
    await intake(memberPage);
    await searchAndExport(memberPage);
    const adminPage = await login(browser, admin, adminPassword);
    await adminPage.getByRole('button', { name: '档案智能助手', exact: true }).click();
    await adminPage.getByRole('tab', { name: '成套资料辅助录入' }).waitFor();
    await adminPage.getByTestId('upload-material-btn').waitFor();
    report.checkpoints.push('assistant_entry_available_to_member_and_superadmin');
    assert.deepEqual(report.page_errors, []);
    assert.deepEqual(report.blocked_requests, []);
    report.result = 'passed';
  } catch (error) {
    report.error = error.stack;
    await memberPage?.screenshot({ path: path.join(root, 'archive-assistant-failure.png'), fullPage: true }).catch(() => {});
    throw error;
  } finally {
    await browser.close();
    await fs.writeFile(path.join(root, 'archive-assistant-acceptance.json'), JSON.stringify(report, null, 2) + '\n');
  }
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
