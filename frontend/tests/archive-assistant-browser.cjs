// Exercise the Wave H UI against an isolated loopback HTTP/PG/Worker with the offline backend.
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
const app = '/app/company/assistant';
const assistant = '/company/assistant';
const threads = assistant + '/chat/threads';
const intakeFile = '张测试-社会保险缴费证明.png';
const north = '北线巡检';
const south = '南线巡检';
const report = { result: 'failed', checkpoints: [], blocked_requests: [], page_errors: [], downloads: [], screenshots: [] };

assert.match(base || '', /^http:\/\/127\.0\.0\.1:\d+$/, 'BROWSER_BASE must be an isolated loopback API');
assert.ok(root && member && memberPassword && admin && adminPassword, 'Browser fixture settings are required');

function waitResponse(page, route, method = 'POST') {
  return page.waitForResponse(response => new URL(response.url()).pathname === route && response.request().method() === method);
}

async function json(response, expected = 200) {
  assert.equal(response.status(), expected, response.url() + ' returned ' + response.status() + ': ' + await response.text());
  return response.json();
}

function checkpoint(label) {
  report.checkpoints.push(label);
  console.log('PASS ' + label);
}

async function screenshot(page, name, location) {
  if (location) await location.scrollIntoViewIfNeeded();
  await page.screenshot({ path: path.join(root, name + '.png'), animations: 'disabled' });
  report.screenshots.push(name + '.png');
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
  page.setDefaultTimeout(12000);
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

async function entryAndWelcome(page) {
  await page.locator('main').getByRole('link', { name: '档案智能助手', exact: true }).click();
  await page.waitForURL(base + app);
  const welcome = page.getByRole('heading', { name: '公司档案智能助手' });
  await welcome.waitFor();
  assert.equal(await page.getByRole('button', { name: '历史对话', exact: true }).isVisible(), false);
  assert.equal(await page.locator('nav').getByRole('link', { name: '档案智能助手', exact: true }).getAttribute('aria-current'), 'page');
  await screenshot(page, '01-welcome');
  const toggle = page.getByTestId('rail-collapse-btn');
  await toggle.click();
  await page.getByRole('button', { name: '展开左侧导航栏' }).waitFor();
  await page.reload();
  await welcome.waitFor();
  await page.getByRole('button', { name: '展开左侧导航栏' }).waitFor();
  const nav = page.locator('nav').getByRole('link', { name: '档案智能助手', exact: true });
  assert.equal(await nav.getAttribute('title'), '档案智能助手');
  await screenshot(page, '02-rail-collapsed');
  await toggle.click();
  await page.setViewportSize({ width: 820, height: 840 });
  const drawer = page.getByRole('button', { name: '历史对话', exact: true });
  await drawer.click();
  await page.getByTestId('assistant-new-thread-btn').waitFor();
  assert.equal(await drawer.getAttribute('aria-expanded'), 'true');
  await screenshot(page, '03-history-drawer');
  await page.getByRole('button', { name: '关闭历史对话' }).last().click();
  assert.equal(await drawer.getAttribute('aria-expanded'), 'false');
  await page.setViewportSize({ width: 1280, height: 900 });
  checkpoint('workspace routes, accessible compact rail, durable preference and responsive history drawer');
}

async function newThread(page, name) {
  const created = waitResponse(page, threads);
  await page.getByTestId('assistant-new-thread-btn').click();
  const { thread } = await json(await created, 201);
  const route = threads + '/' + thread.thread_id;
  await page.waitForURL(base + app + '/' + thread.thread_id);
  const title = page.getByLabel('对话标题');
  await title.fill(name);
  const renamed = waitResponse(page, route, 'PATCH');
  await title.press('Enter');
  assert.equal((await json(await renamed)).thread.title, name);
  return route;
}

async function send(page, route, content) {
  await page.getByTestId('assistant-composer-input').fill(content);
  const response = waitResponse(page, route + '/messages');
  await page.getByTestId('assistant-send-btn').click();
  const result = await json(await response, 201);
  assert.equal(result.user_message.content, content);
  return result;
}

async function action(page, route, kind, operation) {
  const response = waitResponse(page, route + '/actions');
  await operation();
  const result = await response;
  const request = result.request().postDataJSON();
  assert.equal(request.action, kind);
  return { detail: await json(result), request };
}

function card(detail, kind) {
  const matching = detail.messages.flatMap(message => message.cards).filter(item => item.kind === kind);
  assert.ok(matching.length, 'Missing card ' + kind);
  return matching[matching.length - 1];
}

async function detail(page, route) {
  return json(await page.request.get(base + route));
}

async function ready(page) {
  await page.getByTestId('assistant-stop-btn').waitFor({ state: 'hidden' });
  await page.getByTestId('assistant-send-btn').waitFor();
}

async function exportWord(page, route, button, mode, name) {
  const downloadWaiting = page.waitForEvent('download');
  const result = await action(page, route, 'export_word', () => button.click());
  assert.equal(result.request.payload.mode, mode);
  const payload = card(result.detail, 'word_download').payload;
  assert.equal(payload.group_count, 2);
  const download = await downloadWaiting;
  assert.equal(download.suggestedFilename(), payload.filename);
  await download.saveAs(path.join(root, name));
  const contents = await fs.readFile(path.join(root, name));
  assert.equal(contents.subarray(0, 2).toString(), 'PK');
  report.downloads.push({ mode, filename: payload.filename, recorded_as: name, bytes: contents.length });
  return payload;
}

async function searchAndExport(page) {
  const name = '巡检档案与参考表';
  const route = await newThread(page, name);
  await page.reload();
  await page.getByTestId('assistant-thread-item').filter({ hasText: name }).waitFor();
  assert.equal(await page.getByLabel('对话标题').inputValue(), name);
  const input = page.getByTestId('assistant-composer-input');
  await input.fill('巡检业绩');
  await input.dispatchEvent('compositionstart');
  await input.dispatchEvent('keydown', { key: 'Enter', isComposing: true });
  await input.dispatchEvent('compositionend');
  assert.equal((await detail(page, route)).messages.length, 0);
  await input.press('Shift+Enter');
  assert.equal(await input.inputValue(), '巡检业绩\n');
  await send(page, route, '巡检业绩');
  const search = page.getByTestId('assistant-search-results-card');
  await search.waitFor();
  await ready(page);
  const southMatch = search.getByTestId('archive-search-match').filter({ hasText: south });
  const gaps = await southMatch.getByTestId('archive-match-gaps').innerText();
  assert.match(gaps, /档案未标注[^，]+、合同双方签章页、[^，]+，请核对原件/);
  assert.equal((gaps.match(/档案未标注/g) || []).length, 1);
  assert.match(await southMatch.innerText(), /55/);
  assert.equal(await search.getByTestId('archive-search-match').count(), 2);
  const savedSearch = card(await detail(page, route), 'search_results').payload;
  assert.equal(savedSearch.total, 2);
  const savedSouth = savedSearch.items.find(item => item.title === south);
  assert.equal(Number(savedSouth.facts.amount), 55);
  assert.ok(savedSouth.known_gaps.includes('档案未标注合同双方签章页，请核对原件'));
  for (const title of [north, south]) {
    await action(page, route, 'toggle_selection', () => search.getByLabel('选用 ' + title).click());
  }
  const reordered = (await action(page, route, 'reorder_selection', () => search.getByLabel('上移 ' + south).click())).detail;
  assert.deepEqual(reordered.state.selected_group_keys, [south, north].map(title => savedSearch.items.find(item => item.title === title).group_key));
  await screenshot(page, '04-search-results', search);
  checkpoint('durable renamed thread, IME and Shift+Enter, truthful evidence search and basket order');

  await search.getByRole('button', { name: south, exact: true }).click();
  const modal = page.getByTestId('company-material-detail');
  await modal.getByText(south + '合同首页', { exact: true }).waitFor();
  await modal.getByRole('button', { name: '查看详情' }).click();
  await modal.getByRole('heading', { name: /历史版本记录/ }).waitFor();
  await modal.getByRole('button', { name: '放大原件' }).click();
  const preview = page.getByTestId('company-material-preview');
  const original = preview.getByRole('img', { name: south + '合同首页' });
  await original.waitFor();
  const sourceUrl = await original.getAttribute('src');
  assert.match(sourceUrl, /^\/company\/materials\/[^/]+\/file\?version=1$/);
  assert.equal(await original.evaluate(image => image.decode().then(() => image.naturalWidth)), 380);
  await screenshot(page, '05-original-preview');
  await page.keyboard.press('Escape');
  await preview.waitFor({ state: 'hidden' });
  await modal.getByRole('button', { name: '关闭' }).click();
  await modal.waitFor({ state: 'hidden' });
  checkpoint('shared material details, version history and real original preview');

  await exportWord(page, route, search.getByRole('button', { name: '按默认格式导 Word' }), 'default', '巡检资料默认.docx');
  await page.getByTestId('assistant-composer-files').setInputFiles(path.join(root, 'inputs', 'reference.docx'));
  const reference = await send(page, route, '用参考 Word 填表');
  const question = page.getByTestId('assistant-question-card').filter({ hasText: '请选择需要填充的参考表格。' });
  await question.waitFor();
  await page.getByTestId('assistant-stop-btn').waitFor();
  assert.equal((await detail(page, route)).thread.status, 'waiting_question');
  await screenshot(page, '06-question', question);
  await page.reload();
  await question.waitFor();
  const pending = card(await detail(page, route), 'question').payload;
  await question.getByRole('radio', { name: '表格 2（3 列）' }).check();
  const answered = waitResponse(page, route + '/questions/' + pending.request_id + '/answer');
  await question.getByRole('button', { name: '提交回答' }).click();
  assert.deepEqual((await answered).request().postDataJSON(), { answers: [{ id: 'choice', selected: ['表格 2（3 列）'] }] });
  await json(await answered);
  const mapping = page.getByTestId('assistant-template-mapping-card');
  await mapping.getByLabel('自定义，第 3 列映射').waitFor();
  await ready(page);
  assert.equal(await mapping.getByLabel('目标表格').inputValue(), '1');
  const column = mapping.getByLabel('自定义，第 3 列映射');
  assert.equal(await column.inputValue(), 'blank_pending');
  await action(page, route, 'patch_template_mapping', () => column.selectOption('owner'));
  await action(page, route, 'patch_template_mapping', () => column.selectOption('blank_pending'));
  const fileName = mapping.getByLabel('Word 文件名');
  await fileName.fill('巡检资料参考');
  await action(page, route, 'patch_template_mapping', () => fileName.press('Tab'));
  await screenshot(page, '07-template-mapping', mapping);
  const word = await exportWord(page, route, mapping.getByRole('button', { name: '生成并下载 Word' }), 'template', '巡检资料参考.docx');
  assert.equal(word.filename, '巡检资料参考.docx');
  await page.getByTestId('assistant-word-download-card').filter({ hasText: word.filename }).waitFor();
  await screenshot(page, '08-word-downloads', page.getByTestId('assistant-word-download-card').last());
  await page.reload();
  const persisted = page.getByTestId('assistant-word-download-card').filter({ hasText: word.filename });
  const downloadAgain = page.waitForEvent('download');
  await persisted.getByRole('link', { name: '下载 Word' }).click();
  const repeat = await downloadAgain;
  await repeat.saveAs(path.join(root, 'repeat.docx'));
  assert.deepEqual(await fs.readFile(path.join(root, 'repeat.docx')), await fs.readFile(path.join(root, '巡检资料参考.docx')));
  checkpoint('question suspends durably and resumes, reference table changes, two real Word exports and repeat download');

  const events = await page.request.get(base + route + '/events?once=true');
  assert.equal(events.status(), 200);
  assert.match(events.headers()['content-type'], /text\/event-stream/);
  const stream = await events.text();
  for (const kind of ['assistant_segment', 'tool_start', 'tool_end', 'question', 'card_upsert', 'state_sync', 'turn_end']) {
    assert.ok(stream.includes('event: ' + kind + '\n'), 'Missing SSE event ' + kind);
  }
  const ids = Array.from(stream.matchAll(/^id: (\d+)$/gm), match => Number(match[1]));
  assert.deepEqual(ids, [...new Set(ids)].sort((a, b) => a - b));
  const cursor = ids[ids.length - 2];
  const tail = await page.request.get(base + route + '/events?once=true', { headers: { 'Last-Event-ID': String(cursor) } });
  assert.deepEqual(Array.from((await tail.text()).matchAll(/^id: (\d+)$/gm), match => Number(match[1])), [ids[ids.length - 1]]);
  checkpoint('ordered real SSE events and Last-Event-ID replay without duplicates');

  return { route, word: word.download_url, reference: reference.user_message.attachments[0].download_url };
}

async function intake(page) {
  const route = await newThread(page, '社保证明查重入库');
  const attachments = await fs.readFile(path.join(root, 'inputs', intakeFile));
  const transfer = await page.evaluateHandle(({ bytes, name }) => {
    const data = new DataTransfer();
    data.items.add(new File([new Uint8Array(bytes)], name, { type: 'image/png' }));
    return data;
  }, { bytes: [...attachments], name: intakeFile });
  const stage = page.locator('.assistant-chat-stage');
  await stage.dispatchEvent('dragenter', { dataTransfer: transfer });
  await page.getByText('松开即可添加到本条消息').waitFor();
  await stage.dispatchEvent('drop', { dataTransfer: transfer });
  await transfer.dispose();
  await page.getByRole('button', { name: '移除 ' + intakeFile }).waitFor();
  assert.equal((await detail(page, route)).messages.length, 0);
  const sent = await send(page, route, '请归入人员资料');
  const quote = page.getByTestId('assistant-ocr-quote-card');
  await quote.waitFor();
  await ready(page);
  assert.match(await quote.innerText(), /发现 1 页扫描页，预计 OCR 费用约 ¥0\.01/);
  const intakeHistory = page.getByTestId('assistant-thread-item').filter({ hasText: '社保证明查重入库' });
  await intakeHistory.getByText('待确认 OCR').waitFor();
  await page.getByTestId('assistant-thread-item').filter({ hasText: '巡检档案与参考表' }).click();
  await page.getByTestId('assistant-template-mapping-card').waitFor();
  await page.reload();
  await intakeHistory.getByText('待确认 OCR').waitFor();
  await intakeHistory.click();
  await quote.waitFor();
  const payload = card(await detail(page, route), 'ocr_quote').payload;
  assert.equal(payload.pending_ocr_pages, 1);
  assert.equal(payload.requires_ocr_confirmation, true);
  await screenshot(page, '09-ocr-quote', quote);
  const notConfirmed = await page.request.post(base + route + '/actions', { data: {
    action: 'prepare_draft', payload: { session_id: payload.session_id },
  } });
  assert.match(JSON.stringify(await json(notConfirmed, 409)), /OCR_CONFIRMATION_REQUIRED/);
  await page.reload();
  await intakeHistory.getByText('待确认 OCR').waitFor();
  await page.locator('.assistant-topbar').getByRole('status').filter({ hasText: '待确认 OCR' }).waitFor();
  const oldAnalyze = await page.request.post(base + assistant + '/intake/sessions/' + payload.session_id + '/analyze', { data: { confirm_ocr: true } });
  assert.equal(oldAnalyze.status(), 404);
  const toolbar = quote.getByRole('button', { name: '确认开始识别', exact: true });
  const confirmed = await action(page, route, 'confirm_ocr', () => toolbar.click());
  const draft = card(confirmed.detail, 'intake_draft').payload;
  assert.equal(draft.groups.length, 1);
  assert.equal(draft.ocr_summary.ocr_calls, 0);
  assert.equal(draft.groups[0].items[0].ocr_status, 'simulated');
  report.intake_ocr = { calls: draft.ocr_summary.ocr_calls, page_status: draft.groups[0].items[0].ocr_status };
  checkpoint('drag/drop without automatic send; OCR quota and both confirmation guards; offline OCR');

  const draftCard = page.getByTestId('assistant-intake-draft-card');
  const group = draftCard.getByTestId('archive-intake-group');
  await group.waitFor();
  assert.equal(await group.getByLabel('入库方式').inputValue(), 'create_new');
  assert.equal(await group.getByLabel('资料分类').inputValue(), 'personnel_social_security');
  const item = group.getByTestId('archive-intake-item');
  const image = item.getByRole('img', { name: /原件预览/ });
  await image.waitFor();
  assert.ok(await image.evaluate(img => img.decode().then(() => img.naturalWidth > 0)));
  const imageUrl = await image.getAttribute('src');
  const imageResponse = await page.request.get(base + imageUrl);
  assert.equal(imageResponse.status(), 200);
  assert.equal(imageResponse.headers()['x-content-type-options'], 'nosniff');
  await group.getByLabel('成套资料名称').fill('Edge 测试人员套包');
  await item.getByLabel('资料名称').fill('人工核对社保证明');
  await item.getByLabel('页面角色').selectOption('社保证明');
  await item.getByLabel('人员姓名').fill('张测试');
  await item.getByLabel('生效日期').fill('2026-11-01');
  const include = item.getByLabel('收录本页');
  await include.uncheck();
  assert.ok(await draftCard.getByRole('button', { name: '确认写入档案库' }).isDisabled());
  await include.check();
  await action(page, route, 'patch_draft', () => draftCard.getByRole('button', { name: '保存草稿改动' }).click());
  await page.reload();
  await group.getByLabel('成套资料名称').waitFor();
  assert.equal(await group.getByLabel('成套资料名称').inputValue(), 'Edge 测试人员套包');
  assert.equal(await item.getByLabel('人员姓名').inputValue(), '张测试');
  assert.equal(await draftCard.getByLabel('我已对照原件核验所填事实').isChecked(), false);
  await image.scrollIntoViewIfNeeded();
  assert.equal(await image.getAttribute('src'), imageUrl);
  const dimensions = await image.evaluate(async img => {
    await img.decode();
    return [img.naturalWidth, img.naturalHeight];
  });
  assert.deepEqual(dimensions, [380, 220]);
  await screenshot(page, '10-intake-draft', draftCard);
  await item.getByRole('button', { name: '放大核对' }).click();
  const preview = page.getByTestId('company-material-preview');
  const fullImage = preview.getByRole('img', { name: '人工核对社保证明' });
  await fullImage.waitFor();
  const fullUrl = await fullImage.getAttribute('src');
  assert.equal(fullUrl, imageUrl);
  assert.deepEqual(await fullImage.evaluate(async img => {
    await img.decode();
    return [img.naturalWidth, img.naturalHeight];
  }), dimensions);
  const fullResponse = await page.request.get(base + fullUrl);
  assert.equal(fullResponse.status(), 200);
  const originalBytes = await imageResponse.body();
  assert.deepEqual(await fullResponse.body(), originalBytes);
  report.draft_original = { natural_width: dimensions[0], natural_height: dimensions[1], bytes: originalBytes.length, identical_after_patch_and_reload: true };
  await screenshot(page, '10b-intake-original');
  await page.keyboard.press('Escape');
  await preview.waitFor({ state: 'hidden' });
  const committed = await action(page, route, 'commit_draft', () => draftCard.getByRole('button', { name: '确认写入档案库' }).click());
  const commitPayload = committed.request.payload;
  assert.equal(commitPayload.mark_human_verified, false);
  assert.deepEqual(commitPayload.groups[0].deactivate_material_ids, []);
  assert.equal(commitPayload.groups[0].items[0].structured_facts.person_name, '张测试');
  assert.equal(commitPayload.groups[0].items[0].page_role, '社保证明');
  assert.equal(commitPayload.groups[0].items[0].valid_from, '2026-11-01');
  assert.equal(card(committed.detail, 'intake_receipt').payload.created_count, 1);
  const materials = await json(await page.request.get(base + '/company/materials'));
  assert.ok(materials.some(material => material.name === '人工核对社保证明'));
  await page.getByTestId('archive-intake-receipt').getByText(/新增 1 份/).waitFor();
  await screenshot(page, '11-intake-receipt');
  checkpoint('editable intake, durable changes and member commit without implicit fact verification');

  return { route, image: imageUrl, attachment: sent.user_message.attachments[0].download_url };
}

async function cancelAndDelete(page) {
  const name = '停止与删除';
  const route = await newThread(page, name);
  await send(page, route, '先问我查哪类档案');
  await page.getByTestId('assistant-question-card').getByText('本次希望优先查看哪类档案？').waitFor();
  const cancelling = waitResponse(page, route + '/cancel');
  await page.getByRole('button', { name: '从对话顶栏停止生成' }).click();
  const stopped = await json(await cancelling);
  assert.equal(stopped.messages[stopped.messages.length - 1].turn_status, 'stopped');
  await ready(page);
  await send(page, route, '巡检业绩');
  await page.getByTestId('assistant-search-results-card').waitFor();
  await ready(page);
  const row = page.locator('.assistant-thread-row').filter({ hasText: name });
  await row.getByTestId('assistant-thread-item').hover();
  await row.getByRole('button', { name: '删除对话' }).click();
  const deleted = waitResponse(page, route, 'DELETE');
  await row.getByRole('button', { name: '确认删除' }).click();
  assert.equal((await deleted).status(), 204);
  await page.waitForURL(base + app);
  assert.equal((await page.request.get(base + route)).status(), 404);
  await row.waitFor({ state: 'hidden' });
  checkpoint('cancel suspended turn, continue same thread and remove from personal history');
}

async function verifyPrivate(browser, search, batch) {
  const page = await login(browser, admin, adminPassword);
  await page.getByRole('link', { name: '档案智能助手', exact: true }).first().click();
  await page.waitForURL(base + app);
  assert.deepEqual((await json(await page.request.get(base + threads))).threads, []);
  for (const url of [search.route, search.word, search.reference, batch.route, batch.image, batch.attachment]) {
    assert.equal((await page.request.get(base + url)).status(), 404, 'Cross-account access to ' + url);
  }
  const anonymous = await browser.newContext();
  assert.equal((await anonymous.request.get(base + search.word)).status(), 401);
  checkpoint('both roles can enter; conversations, attachments, OCR originals and Word files are private');
}

(async () => {
  let browser;
  let page;
  try {
    browser = await chromium.launch({ headless: true });
    page = await login(browser, member, memberPassword);
    await entryAndWelcome(page);
    const search = await searchAndExport(page);
    const batch = await intake(page);
    await cancelAndDelete(page);
    await verifyPrivate(browser, search, batch);
    assert.deepEqual(report.page_errors, []);
    assert.deepEqual(report.blocked_requests, []);
    report.result = 'passed';
  } catch (error) {
    report.error = error.stack || String(error);
    console.error(report.error);
    if (page && !page.isClosed()) await screenshot(page, 'failure').catch(() => {});
    process.exitCode = 1;
  } finally {
    if (browser) await browser.close();
    await fs.writeFile(path.join(root, 'archive-assistant-acceptance.json'), JSON.stringify(report, null, 2) + '\n');
    console.log('Archive Assistant Edge: ' + report.checkpoints.length + ' pass, ' + (report.result === 'passed' ? '0' : '1') + ' fail, 0 skip');
  }
})();
