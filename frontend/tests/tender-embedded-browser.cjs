// Run after npm run build. BROWSER_PLAYWRIGHT can point to a separate Playwright install.
// Set BROWSER_ROOT to an existing evidence directory to save the selected-files view.
// Uses built assets and synthetic project responses, with original bytes served over loopback.
const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const fs = require('node:fs/promises');
const { createServer } = require('node:http');
const { once } = require('node:events');
const path = require('node:path');
const { chromium } = require(process.env.BROWSER_PLAYWRIGHT || 'playwright');

const dist = path.resolve(__dirname, '../dist');
const project = '/projects/embedded-test';
const otherProject = '/projects/other-project';
const now = '2026-11-29T12:00:00Z';
const bytes = Buffer.from('Frozen synthetic embedded file\r\n');
const digest = createHash('sha256').update(bytes).digest('hex');
const numberedName = '1932897079475703808.docx';
const numberedBytes = Buffer.from('Synthetic numbered attachment\r\n');
const numberedDigest = createHash('sha256').update(numberedBytes).digest('hex');
const different = 'b'.repeat(64);
const child = 'c'.repeat(64);
const downloadOnly = 'd'.repeat(64);
const unavailable = 'e'.repeat(64);

function input(id, format = 'pdf', sha256 = id.padEnd(64, '0')) {
  return {
    input_id: id, project_id: 'embedded-test', filename: `${id}.${format}`, version: 1,
    sha256, format, size_bytes: 100, purpose: 'tender', created_at: now,
  };
}

function embedded(sha256, filename, options = {}) {
  return {
    sha256, filename, aliases: [], size_bytes: bytes.length, format: 'docx',
    selectable: true, downloadable: true, ...options,
  };
}

async function main() {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  const downloads = new Map([
    [`${project}/inputs/main/embedded/${digest}/download`, { filename: 'fixture.docx', bytes }],
    [`${project}/inputs/main/embedded/${numberedDigest}/download`, { filename: numberedName, bytes: numberedBytes }],
  ]);
  const server = createServer((request, response) => {
    const fixture = downloads.get(request.url);
    if (!fixture) return response.writeHead(404).end();
    return response.writeHead(200, {
      'content-type': 'application/octet-stream',
      'content-disposition': `attachment; filename="${fixture.filename}"`,
      'content-length': fixture.bytes.length,
    }).end(fixture.bytes);
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const base = `http://127.0.0.1:${server.address().port}`;
  const requests = [];
  const runRequests = [];
  const pageErrors = [];
  let releaseClearedParent;
  const clearedParent = new Promise(resolve => { releaseClearedParent = resolve; });
  page.on('pageerror', error => pageErrors.push(error.message));

  await page.route('**/*', async (route) => {
    const url = new URL(route.request().url());
    assert.equal(url.origin, base);
    const pathname = url.pathname;
    if (pathname.startsWith('/app/')) {
      const file = pathname.startsWith('/app/assets/') ? pathname.slice('/app/'.length) : 'index.html';
      return route.fulfill({ path: path.join(dist, file) });
    }
    if (pathname === '/auth/me') return route.fulfill({ json: { user_id: 'owner', username: '成员', role: 'member' } });
    if ([project, otherProject].includes(pathname)) {
      return route.fulfill({ json: {
        project_id: pathname.split('/').pop(), owner_user_id: 'owner', name: pathname === project ? '内嵌附件回归' : '另一个项目',
        status: 'active', revision: 1, created_at: now, updated_at: now,
      } });
    }
    if (pathname === otherProject + '/inputs') return route.fulfill({ json: [] });
    if (pathname === project + '/inputs') {
      return route.fulfill({ json: [
        input('main'), input('appendix'), input('editable', 'docx', digest), input('retry'),
      ] });
    }
    if (pathname.startsWith(project + '/inputs/') && pathname.endsWith('/page-composition')) {
      const id = pathname.split('/').at(-2);
      const [total_pages, native_text_pages, image_only_pages_count, cached_ocr_pages_count] = {
        main: [5, 2, 3, 1], appendix: [2, 0, 2, 2], retry: [1, 1, 0, 0],
      }[id];
      return route.fulfill({ json: {
        total_pages, native_text_pages, image_only_pages_count, cached_ocr_pages_count,
      } });
    }
    if (pathname === project + '/runs' && route.request().method() === 'POST') {
      runRequests.push({ payload: route.request().postDataJSON(), key: route.request().headers()['idempotency-key'] });
      return route.fulfill({ status: 409, json: { detail: 'conflict' } });
    }
    if ([project + '/runs', otherProject + '/runs'].includes(pathname)) return route.fulfill({ json: [] });
    if (downloads.has(pathname)) return route.continue();
    if (pathname.startsWith(project + '/inputs/') && pathname.endsWith('/embedded')) {
      const id = pathname.split('/').at(-2);
      requests.push(id);
      if (id === 'main') {
        return route.fulfill({ json: { items: [
          embedded(digest, '同名表.docx', { aliases: ['.docx', 'internal\\序号别名.docx', '同名表.docx'] }),
          embedded(different, '同名表.docx'),
          embedded(downloadOnly, '采购全文（另附）.docx', { selectable: false }),
          embedded(numberedDigest, numberedName, {
            aliases: ['.DOCX', '17778300282922.docx', 'internal/招标文件', '采购文件原版'],
          }),
          embedded(unavailable, '无法校验.docm', {
            format: 'unknown', selectable: false, downloadable: false, error_code: 'upload_unsupported_format',
          }),
        ] } });
      }
      if (id === 'appendix') {
        if (requests.filter(request => request === id).length === 1) await clearedParent;
        return route.fulfill({ json: { items: [
          embedded(child, '规范回执.docx'), embedded(digest, '重复字节.docx'),
        ] } }).catch(() => {});
      }
      if (id === 'retry') {
        if (requests.filter(request => request === id).length === 1) {
          return route.fulfill({ status: 404, json: { detail: 'not_found' } });
        }
        return route.fulfill({ json: { items: [] } });
      }
    }
    throw new Error(`Unexpected request ${route.request().method()} ${pathname}`);
  });

  const role = (name, id) => page.locator(`input[name="${name}"][value="${id}"]`);
  const primary = id => role('selected-tender', id);
  const attachment = id => role('selected-tender-attachments', id);
  const embeddedChoice = sha => page.getByRole('checkbox', { name: new RegExp(sha.slice(0, 8)) });
  const files = page.getByTestId('tender-embedded-panel');
  const launch = page.getByTestId('start-run-btn');
  async function start() {
    const response = page.waitForResponse(response => response.request().method() === 'POST' && response.url() === base + project + '/runs');
    await launch.click();
    await response;
    await page.locator('[data-testid="start-run-btn"]:enabled').waitFor();
    return runRequests.at(-1);
  }

  try {
    await page.goto(base + '/app' + project);
    await page.getByText('投标文件初稿（推荐）', { exact: true }).waitFor();
    await page.getByText(/AI 正式生成 · 同步输出《投标文件》初稿和《待办与风险清单》/).waitFor();
    assert.equal(await page.getByLabel('执行方式').count(), 0);
    assert.equal(await page.locator('input[name="pipeline"]').count(), 0);
    assert.equal(await page.getByTestId('stop-after-node').count(), 0);
    await primary('main').check();
    const scanNotice = page.getByTestId('tender-scan-notice');
    await scanNotice.getByText('检测到 3/5 页为扫描图').waitFor();
    assert.match(await scanNotice.innerText(), /已缓存 1 页转录/);
    assert.match(await scanNotice.innerText(), /将对 2 页按需调用 DeepSeek 官网 OCR/);
    assert.deepEqual((await start()).payload, {
      tender_input_id: 'main', supplement_input_ids: [], pipeline: 'semi_finished_agent', backend: 'deepseek',
    });
    await page.getByRole('button', { name: '切换制作模式' }).click();
    await page.locator('input[name="pipeline"][value="automatic"]').check();
    await page.getByText('PDF 内嵌附件', { exact: true }).waitFor();
    assert.equal(await page.getByText('同名表.docx', { exact: true }).count(), 2);
    assert.equal(await page.getByRole('checkbox', { name: /采购全文/ }).count(), 0);
    assert.equal(await page.getByText('仅供下载', { exact: true }).count(), 1);
    assert.equal(await page.getByRole('link', { name: /采购全文/ }).count(), 1);
    assert.equal(await page.getByText('文件暂不可用', { exact: true }).count(), 1);
    assert.equal(await page.getByRole('link', { name: /无法校验/ }).count(), 0);
    assert.equal(await embeddedChoice(digest).isChecked(), false);
    assert.equal(await page.getByText('也称 序号别名.docx', { exact: true }).count(), 1);
    const numberedRow = files.locator('li').filter({ has: page.getByText('招标文件', { exact: true }) });
    assert.equal(await numberedRow.locator('.embedded-name').textContent(), '招标文件');
    assert.equal(await numberedRow.getByText(`原文件名 ${numberedName}`, { exact: true }).count(), 1);
    assert.equal(await numberedRow.getByText('也称 17778300282922.docx、采购文件原版', { exact: true }).count(), 1);
    assert.equal(await embeddedChoice(numberedDigest).isChecked(), false);
    assert.equal((await files.innerText()).includes(digest), false);
    assert.equal((await files.innerText()).includes('internal'), false);

    const downloadPromise = page.waitForEvent('download');
    await page.getByRole('link', { name: '下载 同名表.docx', exact: true }).first().click();
    const download = await downloadPromise;
    assert.deepEqual(await fs.readFile(await download.path()), bytes);
    assert.equal(download.suggestedFilename(), 'fixture.docx');
    const numberedLink = numberedRow.getByRole('link', { name: `下载 招标文件（${numberedName}）`, exact: true });
    assert.equal(await numberedLink.getAttribute('download'), numberedName);
    const numberedDownloadPromise = page.waitForEvent('download');
    await numberedLink.click();
    const numberedDownload = await numberedDownloadPromise;
    assert.equal(numberedDownload.suggestedFilename(), numberedName);
    assert.deepEqual(await fs.readFile(await numberedDownload.path()), numberedBytes);

    const pending = page.waitForRequest(base + project + '/inputs/appendix/embedded');
    await attachment('appendix').check();
    await pending;
    await attachment('appendix').uncheck();
    releaseClearedParent();
    await page.getByText('正在查找 PDF 内嵌附件…').waitFor({ state: 'hidden' });
    assert.equal(await page.getByText('规范回执.docx').count(), 0);
    await attachment('appendix').check();
    await scanNotice.getByText('检测到 2/2 页为扫描图').waitFor();
    assert.match(await scanNotice.filter({ hasText: '检测到 2/2 页为扫描图' }).innerText(), /已缓存 2 页转录/);
    await embeddedChoice(child).check();
    await embeddedChoice(different).check();
    await embeddedChoice(digest).first().check();
    await page.getByText('本次已选相同内容', { exact: true }).waitFor();
    assert.equal(await embeddedChoice(digest).count(), 1);
    if (process.env.BROWSER_ROOT) {
      await page.screenshot({ path: path.join(process.env.BROWSER_ROOT, 'selected-files.png'), fullPage: true });
    }

    const first = await start();
    assert.deepEqual(first.payload.tender_attachment_input_ids, ['appendix']);
    assert.deepEqual(first.payload.tender_embedded_files, [
      { parent_input_id: 'main', sha256: digest },
      { parent_input_id: 'main', sha256: different },
      { parent_input_id: 'appendix', sha256: child },
    ]);
    assert.deepEqual(await start(), first);
    await embeddedChoice(different).uncheck();
    await attachment('appendix').uncheck();
    const fewer = await start();
    assert.deepEqual(fewer.payload.tender_embedded_files, [{ parent_input_id: 'main', sha256: digest }]);
    assert.equal(Object.hasOwn(fewer.payload, 'tender_attachment_input_ids'), false);
    assert.notEqual(fewer.key, first.key);

    await attachment('editable').check();
    await page.getByText('本次已选相同内容', { exact: true }).waitFor();
    assert.equal(Object.hasOwn((await start()).payload, 'tender_embedded_files'), false);
    await attachment('editable').uncheck();
    assert.equal(await embeddedChoice(digest).isChecked(), false);
    await embeddedChoice(digest).check();
    await primary('editable').check();
    await files.waitFor({ state: 'hidden' });
    assert.equal(await scanNotice.count(), 0);
    const legacy = await start();
    assert.deepEqual(legacy.payload, {
      tender_input_id: 'editable', supplement_input_ids: [], pause_before_writing: false,
    });

    await attachment('retry').check();
    await page.getByRole('alert').filter({ hasText: '内嵌附件盘点未完成。' }).waitFor();
    assert.equal(await launch.isEnabled(), true);
    await page.getByRole('button', { name: '重试', exact: true }).click();
    await files.waitFor({ state: 'hidden' });
    assert.deepEqual(requests, ['main', 'appendix', 'appendix', 'retry', 'retry']);

    await primary('main').check();
    await embeddedChoice(digest).check();
    await page.evaluate((destination) => document.querySelector('#app').__vue_app__.config.globalProperties.$router.push(destination), otherProject);
    await page.getByRole('heading', { name: '另一个项目' }).waitFor();
    assert.equal(await files.count(), 0);
    assert.equal(await scanNotice.count(), 0);
    assert.equal(await launch.isEnabled(), false);
    assert.deepEqual(pageErrors, []);
    console.log('PASS: member production defaults, PDF scan notice, selected PDF discovery, alias display and original download names/bytes, duplicate selection, order, omission, retry, and project switch');
  } finally {
    releaseClearedParent();
    await browser.close();
    server.close();
  }
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
