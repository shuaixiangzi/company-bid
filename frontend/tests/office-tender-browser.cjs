// Exercise DOCX/XLSX selection in the built workspace with intercepted requests only.
const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require(process.env.BROWSER_PLAYWRIGHT || 'playwright');

const dist = path.resolve(__dirname, '../dist');
const origin = 'http://127.0.0.1:19386';
const project = '/projects/office';
const date = '2026-12-05T09:10:00Z';
const files = [];
const pdfProbes = [];
const started = [];
const counts = {
  tender_pages_total: 0, tender_pages_read: 0, ocr_total: 0, ocr_done: 0, ocr_cache_hits: 0,
  tender_docx_blocks_previewed: 5, tender_docx_blocks_read: 3, tender_docx_blocks_total: 8, tender_main_docx_blocks_total: 5,
  tender_xlsx_sheets_read: 1,
  tender_xlsx_sheets_total: 2, company_searches: 0, bid_chapters: 0, issues_chapters: 0,
  draft_edits: 0, guardrail_passes: 0, guardrail_blocks: 0, model_calls: 1, tool_calls: 5,
};

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.BROWSER_EXECUTABLE });
  try {
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', async route => {
      const request = route.request();
      const { origin: requested, pathname } = new URL(request.url());
      assert.equal(requested, origin);
      if (pathname.startsWith('/app/')) {
        const file = pathname.startsWith('/app/assets/') ? pathname.slice(5) : 'index.html';
        return route.fulfill({ path: path.join(dist, file) });
      }
      if (pathname === '/auth/me') return route.fulfill({ json: { user_id: 'owner', username: '经办', role: 'member' } });
      if (pathname === project) return route.fulfill({ json: {
        project_id: 'office', name: '招标文件原件测试', owner_user_id: 'owner', revision: 1,
        created_at: date, updated_at: date, last_active_at: date, has_tender_input: files.length > 0,
      } });
      if (pathname === project + '/inputs') {
        if (request.method() === 'GET') return route.fulfill({ json: files });
        assert.equal(request.method(), 'POST');
        const body = request.postData();
        assert.match(body, /name="purpose"\r\n\r\ntender/);
        const [, filename, format] = body.match(/filename="((?:main|annex|folio)\.(docx|xlsx|pdf))"/);
        const item = { input_id: filename.split('.')[0], project_id: 'office', purpose: 'tender',
          version: 1, filename, format, size_bytes: 42, sha256: String(files.length).repeat(64), created_at: date };
        files.push(item);
        return route.fulfill({ json: item, status: 201 });
      }
      if (pathname.endsWith('/page-composition') || pathname.endsWith('/embedded')) {
        pdfProbes.push(pathname);
        assert.match(pathname, /\/inputs\/annex\//);
        if (pathname.endsWith('/embedded')) return route.fulfill({ json: { items: [{
          filename: '内嵌报价表.xlsx', sha256: 'f'.repeat(64), aliases: [], size_bytes: 54,
          format: 'xlsx', selectable: false, downloadable: true,
        }] } });
        return route.fulfill({ json: { total_pages: 4, native_text_pages: 4, image_only_pages_count: 0, cached_ocr_pages_count: 0 } });
      }
      if (pathname === project + '/runs') {
        if (request.method() === 'GET') return route.fulfill({ json: [] });
        assert.equal(request.method(), 'POST');
        started.push(request.postDataJSON());
        return route.fulfill({ json: { run_id: 'office-run' }, status: 201 });
      }
      if (pathname === project + '/runs/office-run') return route.fulfill({ json: {
        project_id: 'office', run_id: 'office-run', status: 'running', pipeline: 'semi_finished_agent', backend: 'deepseek',
        created_at: date, updated_at: date, nodes: [], semi_finished_progress: {
          stage: 1, stage_name: '解析招标要求', detail: '正在核读 DOCX 与 XLSX 招标文件', counts, recent_events: [],
        },
      } });
      return route.fulfill({ status: 404, json: { error: 'no_fixture' } });
    });

    const upload = page.locator('input[name=tender-files]');
    const start = page.getByTestId('start-run-btn');
    const primary = filename => page.getByRole('radio', { name: `将 ${filename} 设为招标主件` });
    const attach = filename => page.getByRole('checkbox', { name: `将 ${filename} 加入招标附件` });
    const uploadFixture = name => upload.setInputFiles({ name, mimeType: 'application/octet-stream', buffer: Buffer.from('Offline fixture') });
    await page.goto(origin + '/app' + project);
    await upload.waitFor({ state: 'attached' });
    assert.equal(await upload.getAttribute('accept'), '.pdf,.docx,.xlsx');
    await uploadFixture('folio.xlsx');
    await page.getByText('请先上传 PDF 或 DOCX 主件。已上传的 XLSX 可勾选为招标附件。').waitFor();
    assert.equal(await primary('folio.xlsx').isDisabled(), true);
    assert.equal(await start.isDisabled(), true);
    await attach('folio.xlsx').check();
    await uploadFixture('main.docx');
    await primary('main.docx').waitFor();
    assert.equal(await primary('main.docx').isChecked(), true);
    assert.equal(await attach('folio.xlsx').isChecked(), true);
    assert.equal(await start.isEnabled(), true);
    await start.click();
    await page.waitForURL('**/runs/office-run');
    assert.deepEqual(started, [{ tender_input_id: 'main', tender_attachment_input_ids: ['folio'],
      supplement_input_ids: [], pipeline: 'semi_finished_agent', backend: 'deepseek' }]);
    await page.locator('.live-pill').filter({ hasText: /DOCX 主件\s*5 块/ }).waitFor();
    await page.locator('.live-pill').filter({ hasText: /DOCX 已预览结构\s*5\/8 块/ }).waitFor();
    await page.locator('.live-pill').filter({ hasText: /DOCX 已全文核读\s*3\/8 块/ }).waitFor();
    await page.locator('.live-pill').filter({ hasText: /XLSX 已核读\s*1\/2 张工作表/ }).waitFor();
    assert.equal(await page.getByText(/PDF 原件\s*0 页/).count(), 0);
    assert.deepEqual(pdfProbes, []);

    await page.goto(origin + '/app' + project);
    await upload.waitFor({ state: 'attached' });
    await uploadFixture('annex.pdf');
    await attach('annex.pdf').check();
    await page.getByText('请下载后上传到招标文件原件区，再将其勾选为官方招标附件。').waitFor();
    assert.equal(await page.getByRole('link', { name: '下载 内嵌报价表.xlsx' }).count(), 1);
    assert.deepEqual(pdfProbes.sort(), [project + '/inputs/annex/embedded', project + '/inputs/annex/page-composition']);
    assert.deepEqual(errors, []);
    console.log('DOCX primary, official XLSX attachment, Office progress and PDF-only probing verified.');
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
